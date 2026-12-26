"""
Backup Service for production-grade PostgreSQL backups

Implements automated database backup and restore with:
- Non-blocking operations using ThreadPoolExecutor
- SHA256 checksum verification
- Flexible options (compression, log and cache data)
- All-or-nothing restore in a single transaction
- Safety backups before restore
- Post-restore ANALYZE for query optimizer
"""

import asyncio
import fcntl
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from alembic.script import ScriptDirectory
from psycopg2.extensions import make_dsn
from sqlalchemy import or_, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.core.cache_service import get_cache_service
from app.core.config import settings
from app.core.constants import BACKUP_TIMEOUT_EXTENDED, BACKUP_TIMEOUT_STANDARD
from app.core.database import SessionLocal, get_thread_pool_executor
from app.core.logging import get_logger
from app.models.backup_job import BackupJob, BackupStatus, BackupTrigger

logger = get_logger(__name__)

# Tables whose rows are left out of a backup by default. Backups made before their definitions
# were always dumped lack the tables altogether, although dumped views select from them.
LOG_TABLE = "system_logs"
CACHE_TABLE = "cache_entries"

BACKUP_FILE_PATTERN = re.compile(r"^backup_\d{8}_\d{6}(_\d{6})?\.dump$")

# Longer than the 30 s idle_in_transaction_session_timeout of the app's own connections
RESTORE_LOCK_TIMEOUT = "60s"

# psql's exit status when a statement failed, so that --single-transaction rolled back. After any
# other failure (killed, timed out, connection lost), the server may have committed.
PSQL_SCRIPT_ERROR = 3

# Holds the SQL of a dump during a restore, which locks it. The lock ends with the process, so an
# unlocked directory was left behind by a killed one.
RESTORE_DIR_PREFIX = ".restore_"

# Replaces the public schema with an empty one of the same owner and comment. Its privileges and
# default privileges are kept, and the latter apply to the restored objects. Privileges granted
# on single objects are not in our dumps (--no-acl) and have to be granted again.
REPLACE_PUBLIC_SCHEMA = """
DO $$
DECLARE
    owner text;
    note text;
    grants text[];
    statement text;
BEGIN
    SELECT nspowner::regrole, obj_description(oid, 'pg_namespace') INTO owner, note
    FROM pg_namespace WHERE nspname = 'public';

    SELECT array_agg(
        format('%s GRANT %s ON %s TO %s%s', prefix, a.privilege_type, target,
               CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END,
               CASE WHEN a.is_grantable THEN ' WITH GRANT OPTION' ELSE '' END))
    INTO grants
    FROM (
        SELECT '' AS prefix, 'SCHEMA public' AS target, nspacl AS acl
        FROM pg_namespace WHERE nspname = 'public'
        UNION ALL
        SELECT format('ALTER DEFAULT PRIVILEGES FOR ROLE %s IN SCHEMA public',
                      defaclrole::regrole),
               CASE defaclobjtype WHEN 'r' THEN 'TABLES' WHEN 'S' THEN 'SEQUENCES'
                                  WHEN 'f' THEN 'FUNCTIONS' ELSE 'TYPES' END,
               defaclacl
        FROM pg_default_acl
        WHERE defaclnamespace = 'public'::regnamespace
          AND pg_has_role(defaclrole, 'USAGE')
    ) acls, aclexplode(acls.acl) a;

    DROP SCHEMA public CASCADE;
    EXECUTE 'CREATE SCHEMA public AUTHORIZATION ' || owner;
    EXECUTE format('COMMENT ON SCHEMA public IS %L', note);
    FOREACH statement IN ARRAY COALESCE(grants, '{}') LOOP
        EXECUTE statement;
    END LOOP;
END $$;
"""


def _restore_scripts(backup_id: int, dump_listing: str) -> tuple[str, str]:
    """SQL to run before and after a dump's own script, all in one transaction.

    The public schema is replaced as a whole, because tables added after the backup may
    reference older ones and would block dropping them one by one. Kept across the restore:
    - backup_jobs, which describes the files on disk now, not at backup time;
    - system_logs, unless the backup contains log rows.

    Args:
        backup_id: Backup being restored, marked as restored
        dump_listing: Output of ``pg_restore --list``
    """
    absent = [
        t for t in (LOG_TABLE, CACHE_TABLE) if not re.search(rf" TABLE public {t} ", dump_listing)
    ]
    keep_logs = LOG_TABLE not in absent and not _dump_has_log_rows(dump_listing)

    before = [
        "SET client_min_messages = warning;",  # else errors drown in "drop cascades to ..."
        f"SET lock_timeout = '{RESTORE_LOCK_TIMEOUT}';",
        f"LOCK TABLE public.backup_jobs, public.{LOG_TABLE} IN ACCESS EXCLUSIVE MODE;",
        "CREATE TEMP TABLE kept_backup_jobs AS"
        " SELECT to_jsonb(j) AS kept FROM public.backup_jobs j;",
    ]
    if keep_logs:
        before.append(
            f"CREATE TEMP TABLE kept_logs AS SELECT to_jsonb(l) AS kept FROM public.{LOG_TABLE} l;"
        )
    if absent:
        before.append("CREATE SCHEMA kgdb_restore;")
        before += [f"ALTER TABLE public.{t} SET SCHEMA kgdb_restore;" for t in absent]
    before.append(REPLACE_PUBLIC_SCHEMA)
    for t in absent:
        before += [
            f"ALTER TABLE kgdb_restore.{t} SET SCHEMA public;",
            # Such a dump has the table's sequence all the same
            f"ALTER TABLE public.{t} ALTER id DROP DEFAULT;",
            f"DROP SEQUENCE public.{t}_id_seq;",
        ]
    if absent:
        before.append("DROP SCHEMA kgdb_restore;")
    if CACHE_TABLE in absent:
        before.append(f"TRUNCATE public.{CACHE_TABLE};")

    def reset_sequence(table: str) -> str:
        return (
            f"SELECT setval(pg_get_serial_sequence('public.{table}', 'id'),"
            f" COALESCE(max(id), 1)) FROM public.{table};"
        )

    # Attribution to a user the restored database does not have becomes NULL
    def put_back(table: str, kept: str, user_column: str) -> list[str]:
        return [
            f"DELETE FROM public.{table};",
            f"INSERT INTO public.{table} SELECT row.* FROM {kept} k"
            f" LEFT JOIN public.users u ON u.id = (k.kept ->> '{user_column}')::bigint"
            f" CROSS JOIN LATERAL jsonb_populate_record(NULL::public.{table},"
            f" k.kept || jsonb_build_object('{user_column}', u.id)) row;",
            reset_sequence(table),
        ]

    after = put_back("backup_jobs", "kept_backup_jobs", "created_by_id")
    after.append(f"UPDATE public.backup_jobs SET status = 'restored' WHERE id = {int(backup_id)};")
    if keep_logs:
        after += put_back(LOG_TABLE, "kept_logs", "user_id")
    for t in absent:
        after += [
            f"CREATE SEQUENCE IF NOT EXISTS public.{t}_id_seq;",
            f"ALTER SEQUENCE public.{t}_id_seq OWNED BY public.{t}.id;",
            f"ALTER TABLE public.{t} ALTER id SET DEFAULT nextval('public.{t}_id_seq');",
            reset_sequence(t),
        ]
    if LOG_TABLE in absent:
        after += [
            f"UPDATE public.{LOG_TABLE} l SET user_id = NULL WHERE user_id IS NOT NULL"
            " AND NOT EXISTS (SELECT 1 FROM public.users u WHERE u.id = l.user_id);",
            f"ALTER TABLE public.{LOG_TABLE} ADD CONSTRAINT {LOG_TABLE}_user_id_fkey"
            " FOREIGN KEY (user_id) REFERENCES public.users (id) ON DELETE SET NULL;",
        ]
    return "\n".join(before) + "\n", "\n".join(after) + "\n"


def _dump_has_log_rows(dump_listing: str) -> bool:
    return f" TABLE DATA public {LOG_TABLE} " in dump_listing


class PgToolError(RuntimeError):
    """A PostgreSQL client tool failed; without a return code, it was stopped after its timeout."""

    def __init__(self, message: str, returncode: int | None = None):
        super().__init__(message)
        self.returncode = returncode


def _is_intact(backup: BackupJob) -> bool:
    """Whether the backup's file is there with the size it was recorded with."""
    try:
        return Path(backup.file_path).stat().st_size == backup.file_size
    except OSError:
        return False


def remove_stale_restore_dirs() -> None:
    """Delete the plaintext SQL that a restore leaves behind when its process is killed."""
    parent = Path(settings.BACKUP_DIR)
    if not parent.is_dir():
        return
    with _locked_directory(parent, wait=True):  # no restore is just creating its directory
        for path in parent.glob(f"{RESTORE_DIR_PREFIX}*"):
            try:
                with _locked_directory(path):
                    shutil.rmtree(path)
                logger.sync_warning("Deleted files of an interrupted restore", directory=path.name)
            except (BlockingIOError, FileNotFoundError):
                pass  # a restore is running, or just ended
            except OSError as e:
                logger.sync_error(
                    "Could not delete restore files", directory=path.name, error=str(e)
                )


@contextmanager
def _restore_directory(parent: Path) -> Iterator[str]:
    """A temporary directory that is locked before remove_stale_restore_dirs can see it."""
    with ExitStack() as stack:
        with _locked_directory(parent, wait=True):
            tmp = stack.enter_context(
                tempfile.TemporaryDirectory(dir=parent, prefix=RESTORE_DIR_PREFIX)
            )
            stack.enter_context(_locked_directory(Path(tmp)))
        yield tmp


@contextmanager
def _locked_directory(path: Path, wait: bool = False) -> Iterator[None]:
    """Hold the lock of a directory; if another thread or process does: wait or BlockingIOError."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield
    finally:
        os.close(fd)


def _code_revisions() -> list[str]:
    """The schema revisions this version of the application knows, the one it needs first."""
    scripts = Path(__file__).resolve().parents[2] / "alembic"
    return [s.revision for s in ScriptDirectory(str(scripts)).walk_revisions()]


class BackupService:
    """Production-grade PostgreSQL backup service"""

    def __init__(self, db_session: Session):
        self.db: Session = db_session
        self.backup_dir = Path(settings.BACKUP_DIR)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        # Use singleton thread pool to prevent resource exhaustion
        self._executor = get_thread_pool_executor()

    @staticmethod
    def _require_tool(tool: str) -> str:
        """Return full path to a required PostgreSQL client binary or raise RuntimeError."""
        path = shutil.which(tool)
        if not path:
            raise RuntimeError(
                f"PostgreSQL client tool '{tool}' is not installed or not found in PATH. "
                "Install the postgresql-client package matching the server's major version "
                "on the API host to use in-app backup and restore."
            )
        return path

    @staticmethod
    def _pg_env() -> dict[str, str]:
        """Subprocess environment carrying PGPASSWORD out of argv."""
        password = (
            make_url(settings.DATABASE_URL.get_secret_value()).password
            or settings.POSTGRES_PASSWORD.get_secret_value()
        )
        return {**os.environ, "PGPASSWORD": str(password)}

    @staticmethod
    def _pg_connection() -> str:
        """--dbname argument for the application's own database, without the password."""
        url = make_url(settings.DATABASE_URL.get_secret_value())
        options = {
            key: value if isinstance(value, str) else ",".join(value)
            for key, value in url.query.items()
        }
        target = {
            "host": url.host,
            "port": url.port,
            "user": url.username,
            "dbname": url.database,
        }
        return f"--dbname={make_dsn(**{**target, **options})}"

    def _run_pg_tool(self, cmd: list[str], timeout: int) -> str:
        """Run a PostgreSQL client tool and return its stdout; raise with its last messages."""
        name = Path(cmd[0]).name
        try:
            result = subprocess.run(
                cmd, env=self._pg_env(), capture_output=True, text=True, timeout=timeout
            )
        except subprocess.TimeoutExpired as e:
            raise PgToolError(f"{name} did not finish within {timeout} s") from e
        if result.returncode != 0:
            reason = result.stderr.strip()[-2000:] or f"exit status {result.returncode}"
            raise PgToolError(f"{name} failed: {reason}", result.returncode)
        return result.stdout

    async def create_backup(
        self,
        user_id: int,
        description: str = "",
        include_logs: bool = False,
        include_cache: bool = False,
        compression_level: int | None = None,
        trigger_source: BackupTrigger = BackupTrigger.MANUAL_API,
    ) -> BackupJob:
        """
        Create a PostgreSQL backup with configurable options.

        Args:
            user_id: ID of user triggering backup
            description: Optional description
            include_logs: Include the rows of the log table (its definition always is)
            include_cache: Include the rows of the cache table (its definition always is)
            compression_level: 0-9 (default from settings)
            trigger_source: How backup was triggered

        Returns:
            BackupJob object with metadata
        """
        self._require_tool("pg_dump")
        remove_stale_restore_dirs()

        compression_level = (
            settings.BACKUP_COMPRESSION_LEVEL if compression_level is None else compression_level
        )

        # Create backup job record
        timestamp = datetime.now(timezone.utc)
        filename = f"backup_{timestamp.strftime('%Y%m%d_%H%M%S_%f')}.dump"
        file_path = self.backup_dir / filename

        backup_job = BackupJob(
            filename=filename,
            file_path=str(file_path),
            compression_level=compression_level,
            include_logs=include_logs,
            include_cache=include_cache,
            parallel_jobs=1,  # a custom-format dump runs on one connection
            status=BackupStatus.PENDING,
            trigger_source=trigger_source,
            created_by_id=user_id,
            description=description,
            expires_at=timestamp + timedelta(days=settings.BACKUP_RETENTION_DAYS),
        )

        self.db.add(backup_job)
        self.db.commit()
        self.db.refresh(backup_job)

        # Copy plain primitives before closing session / entering worker threads
        backup_id = backup_job.id
        file_path_str = str(file_path)
        started_at = datetime.now(timezone.utc)

        try:
            # Update status to running and close session before pg_dump to release locks
            backup_job.status = BackupStatus.RUNNING
            backup_job.started_at = started_at
            self.db.commit()
            self.db.close()

            await logger.info(
                "Starting backup", backup_id=backup_id, filename=filename, user_id=user_id
            )

            # Execute pg_dump in thread pool (blocking operation, plain primitives only)
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                self._executor,
                self._execute_pg_dump,
                file_path_str,
                compression_level,
                include_logs,
                include_cache,
            )

            completed_at = datetime.now(timezone.utc)
            duration_seconds = int((completed_at - started_at).total_seconds())
            file_size = file_path.stat().st_size
            checksum_sha256 = await loop.run_in_executor(
                self._executor, self._calculate_checksum, file_path
            )
            # Run database queries in thread pool (non-blocking)
            database_size_bytes = await loop.run_in_executor(
                self._executor, self._get_database_size
            )
            tables_count = await loop.run_in_executor(self._executor, self._get_table_count)

            # Persist completion in a fresh session and detach refreshed job for caller
            with SessionLocal() as db:
                updated_job = db.get(BackupJob, backup_id)
                if updated_job is None:
                    raise RuntimeError(f"Backup {backup_id} not found after dump")
                updated_job.status = BackupStatus.COMPLETED
                updated_job.completed_at = completed_at
                updated_job.duration_seconds = duration_seconds
                updated_job.file_size = file_size
                updated_job.checksum_sha256 = checksum_sha256
                updated_job.database_size_bytes = database_size_bytes
                updated_job.tables_count = tables_count
                db.commit()
                db.refresh(updated_job)
                db.expunge(updated_job)

            await logger.info(
                "Backup completed successfully",
                backup_id=backup_id,
                file_size_mb=round(file_size / (1024 * 1024), 2),
                duration_seconds=duration_seconds,
            )

            return updated_job

        except Exception as e:
            # Mark as failed in a fresh session (self.db was closed or may be in error state)
            self.db.close()
            file_path.unlink(missing_ok=True)  # a partial dump is of no use
            completed_at = datetime.now(timezone.utc)
            with SessionLocal() as db:
                failed_job = db.get(BackupJob, backup_id)
                if failed_job is not None:
                    failed_job.status = BackupStatus.FAILED
                    failed_job.completed_at = completed_at
                    failed_job.error_message = str(e)
                    failed_job.error_details = {"exception_type": type(e).__name__}
                    db.commit()

            await logger.error(
                "Backup failed",
                error=e,
                backup_id=backup_id,
            )
            raise

    def _execute_pg_dump(
        self,
        file_path: str,
        compression_level: int,
        include_logs: bool,
        include_cache: bool,
    ) -> None:
        """Execute pg_dump command directly against PostgreSQL (sync, runs in thread pool)"""
        cmd = [
            self._require_tool("pg_dump"),
            self._pg_connection(),
            "--format=custom",
            f"--compress={compression_level}",
            f"--file={file_path}",
            "--no-owner",
            "--no-acl",
        ]

        # Leave out rows only: views and foreign keys need the tables themselves
        if not include_logs:
            cmd.append(f"--exclude-table-data=public.{LOG_TABLE}")
        if not include_cache:
            cmd.append(f"--exclude-table-data=public.{CACHE_TABLE}")

        self._run_pg_tool(cmd, BACKUP_TIMEOUT_STANDARD)

    async def restore_backup(
        self,
        backup_id: int,
        user_id: int,
        create_safety_backup: bool = True,
        drop_existing: bool = True,
        run_analyze: bool = True,
    ) -> dict[str, Any]:
        """
        Restore database from backup, completely or not at all.

        The restore runs in one transaction: any failure leaves the database as it was.
        The list of backups and the system logs (unless the backup contains log rows)
        survive it.

        BEST PRACTICE: Always creates safety backup before restore.

        Args:
            backup_id: ID of backup to restore
            user_id: ID of user performing restore
            create_safety_backup: Create safety backup before restore (recommended)
            drop_existing: Must be true; a restore always replaces the existing objects
            run_analyze: Run ANALYZE after restore (recommended)

        Returns:
            Dictionary with restore results

        Raises:
            ValueError: If the backup cannot be restored
            FileNotFoundError: If its file is missing
            RuntimeError: If a client tool is missing or fails
        """
        if not drop_existing:
            raise ValueError("Restoring without replacing the existing objects is not possible")
        self._require_tool("pg_restore")
        self._require_tool("psql")
        if create_safety_backup:
            self._require_tool("pg_dump")
        remove_stale_restore_dirs()

        backup_job = self.db.get(BackupJob, backup_id)
        if not backup_job:
            raise ValueError(f"Backup {backup_id} not found")

        if backup_job.status not in (BackupStatus.COMPLETED, BackupStatus.RESTORED):
            raise ValueError("Can only restore completed backups")

        file_path_str = str(backup_job.file_path)
        expected_checksum = backup_job.checksum_sha256

        backup_path = Path(file_path_str)
        if not backup_path.exists():
            raise FileNotFoundError(f"Backup file not found: {backup_path.name}")

        # Release transaction/locks on self.db before I/O, safety backup, or pg_restore
        self.db.commit()
        self.db.close()

        # Verify checksum
        loop = asyncio.get_running_loop()
        actual_checksum = await loop.run_in_executor(
            self._executor, self._calculate_checksum, backup_path
        )
        if actual_checksum != expected_checksum:
            raise ValueError("Backup file checksum mismatch - file may be corrupted")

        await logger.warning(
            "Starting database restore",
            backup_id=backup_id,
            user_id=user_id,
            create_safety_backup=create_safety_backup,
        )

        safety_backup_id: int | None = None
        try:
            known_revisions = await loop.run_in_executor(self._executor, _code_revisions)
            dump_listing = await loop.run_in_executor(
                self._executor, self._list_dump, file_path_str
            )

            # Create safety backup, with the log rows if the restore replaces them
            if create_safety_backup:
                await logger.info("Creating safety backup before restore")
                safety_backup_job = await self.create_backup(
                    user_id=user_id,
                    description=f"Safety backup before restoring backup {backup_id}",
                    include_logs=_dump_has_log_rows(dump_listing),
                    trigger_source=BackupTrigger.PRE_RESTORE_SAFETY,
                )
                safety_backup_id = safety_backup_job.id

            # Ensure self.db holds no transaction/locks before the restore needs them
            self.db.close()

            # Execute restore in thread pool (plain primitives only)
            start_time = datetime.now(timezone.utc)

            await loop.run_in_executor(
                self._executor,
                self._execute_restore,
                file_path_str,
                backup_id,
                dump_listing,
            )

            # Run ANALYZE for query optimizer (BEST PRACTICE); the restore itself is done
            analyzed = run_analyze
            if run_analyze:
                await logger.info("Running ANALYZE on restored database")
                try:
                    await loop.run_in_executor(self._executor, self._run_analyze)
                except Exception as e:
                    analyzed = False
                    await logger.warning("ANALYZE after restore failed", error=str(e))

            restored_revision: str | None = None
            try:
                restored_revision = await loop.run_in_executor(
                    self._executor, self._schema_revision
                )
            except Exception as e:  # the restore itself is done
                await logger.warning("Schema revision after restore is unknown", error=str(e))
            newer_schema = restored_revision is not None and (
                restored_revision not in known_revisions
            )
            migration_required = not newer_schema and restored_revision != known_revisions[0]
            if newer_schema or migration_required:
                await logger.warning(
                    "Restored database is of another version of the application; deploy that "
                    "version or restore another backup"
                    if newer_schema
                    else "Restored database has an older schema; run 'alembic upgrade head' "
                    "(done on every container start) before using the application",
                    backup_id=backup_id,
                    expected_revision=known_revisions[0],
                    restored_revision=restored_revision,
                )

            duration = (datetime.now(timezone.utc) - start_time).total_seconds()

            await logger.info(
                "Database restore completed",
                backup_id=backup_id,
                duration_seconds=duration,
                safety_backup_id=safety_backup_id,
            )

            return {
                "success": True,
                "backup_id": backup_id,
                "duration_seconds": duration,
                "safety_backup_id": safety_backup_id,
                "analyzed": analyzed,
                "migration_required": migration_required,
                "newer_schema": newer_schema,
            }

        except Exception as e:
            await logger.error(
                "Database restore failed",
                error=e,
                backup_id=backup_id,
                safety_backup_id=safety_backup_id,
            )
            raise

    def _list_dump(self, file_path: str) -> str:
        """Table of contents of a dump (sync, runs in thread pool)"""
        return self._run_pg_tool(
            [self._require_tool("pg_restore"), "--list", file_path], BACKUP_TIMEOUT_EXTENDED
        )

    def _execute_restore(self, file_path: str, backup_id: int, dump_listing: str) -> None:
        """Replace the database contents in one transaction (sync, runs in thread pool).

        pg_restore only writes the dump's SQL to a file, so an unreadable dump fails before
        the database is touched; psql then runs it together with our own statements.
        """
        before, after = _restore_scripts(backup_id, dump_listing)
        with _restore_directory(self.backup_dir) as tmp:
            scripts = [Path(tmp) / name for name in ("before.sql", "dump.sql", "after.sql")]
            scripts[0].write_text(before)
            scripts[2].write_text(after)
            self._run_pg_tool(
                [
                    self._require_tool("pg_restore"),
                    "--no-owner",
                    "--no-acl",
                    f"--file={scripts[1]}",
                    file_path,
                ],
                BACKUP_TIMEOUT_EXTENDED,
            )
            try:
                self._run_pg_tool(
                    [
                        self._require_tool("psql"),
                        self._pg_connection(),
                        "--no-psqlrc",
                        "--quiet",
                        "--output=/dev/null",
                        "--set=ON_ERROR_STOP=1",
                        "--single-transaction",
                        *(f"--file={script}" for script in scripts),
                    ],
                    BACKUP_TIMEOUT_EXTENDED,
                )
            except PgToolError as e:
                if e.returncode == PSQL_SCRIPT_ERROR:
                    raise RuntimeError(f"Restore rolled back, database unchanged: {e}") from e
                raise RuntimeError(
                    "Restore interrupted. It was probably rolled back, but may have been "
                    f"completed: please check the data and restart the backend. {e}"
                ) from e
            finally:
                # Values cached from a replaced database are stale; it may be replaced even
                # after an error
                from app.core.background_tasks import _drop_in_process_caches

                _drop_in_process_caches()
                get_cache_service().announce_clear()

    def _schema_revision(self) -> str | None:
        """Alembic revision of the database (sync, runs in thread pool)"""
        with SessionLocal() as db:
            revision: str | None = db.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalar()
            return revision

    def _run_analyze(self) -> None:
        """Run ANALYZE on all tables (BEST PRACTICE after restore)"""
        self._run_pg_tool(
            [self._require_tool("psql"), self._pg_connection(), "--command=ANALYZE;"],
            BACKUP_TIMEOUT_STANDARD,
        )

    def _calculate_checksum(self, file_path: Path) -> str:
        """Calculate SHA256 checksum of file"""
        sha256 = hashlib.sha256()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                sha256.update(chunk)
        return sha256.hexdigest()

    def _get_database_size(self) -> int:
        """Get current database size in bytes (sync, runs in thread pool)"""
        with SessionLocal() as db:
            result = db.execute(text("SELECT pg_database_size(current_database())"))
            return result.scalar() or 0

    def _get_table_count(self) -> int:
        """Get count of tables in database (sync, runs in thread pool)"""
        with SessionLocal() as db:
            result = db.execute(
                text("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'public'")
            )
            return result.scalar() or 0

    def _cleanup_old_backups_sync(self) -> int:
        """Delete expired backups and unrecorded backup files (sync for thread pool).

        The newest usable backup is kept even when it has expired. Without one, the records may
        be new and empty while the files are not, so unrecorded files are kept as well.
        """
        remove_stale_restore_dirs()
        now = datetime.now(timezone.utc)
        in_progress = BackupJob.status.in_([BackupStatus.PENDING, BackupStatus.RUNNING])

        with SessionLocal() as db:
            usable = (
                db.query(BackupJob)
                .filter(BackupJob.status.in_([BackupStatus.COMPLETED, BackupStatus.RESTORED]))
                .order_by(BackupJob.created_at.desc(), BackupJob.id.desc())
            )
            newest_id = next((b.id for b in usable if _is_intact(b)), None)
            old_backups = (
                db.query(BackupJob)
                .filter(
                    BackupJob.id.is_distinct_from(newest_id),
                    BackupJob.expires_at < now,
                    # After a day, a backup still in progress was cut off by a crash
                    or_(~in_progress, BackupJob.created_at < now - timedelta(days=1)),
                )
                .all()
            )

            deleted_count = 0
            for backup in old_backups:
                try:
                    # Delete file
                    file_path = Path(backup.file_path)
                    if file_path.exists():
                        file_path.unlink()

                    # Delete database record
                    db.delete(backup)
                    deleted_count += 1

                    logger.sync_info(
                        "Deleted expired backup", backup_id=backup.id, filename=backup.filename
                    )
                except Exception as e:
                    logger.sync_error(
                        "Failed to delete backup",
                        error=e,
                        backup_id=backup.id,
                    )

            db.commit()

            # Files no backup refers to, e.g. after a manual restore of an older database
            recorded = {name for (name,) in db.query(BackupJob.filename)}

        if newest_id is None:
            return deleted_count
        cutoff = (now - timedelta(days=settings.BACKUP_RETENTION_DAYS)).timestamp()
        for path in self.backup_dir.glob("backup_*.dump"):
            if path.name in recorded or not BACKUP_FILE_PATTERN.match(path.name):
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    deleted_count += 1
                    logger.sync_info("Deleted unrecorded backup file", filename=path.name)
            except OSError as e:
                logger.sync_error("Failed to delete backup file", error=e, filename=path.name)
        return deleted_count

    async def cleanup_old_backups(self) -> int:
        """Delete expired backups (non-blocking)"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._cleanup_old_backups_sync)

    def _list_backups_sync(
        self,
        limit: int,
        offset: int,
        status: BackupStatus | None,
        trigger_source: BackupTrigger | None,
        search: str | None,
    ) -> tuple[list[BackupJob], int]:
        """List backups with optional filtering (sync for thread pool)"""
        with SessionLocal() as db:
            query = db.query(BackupJob)
            if status:
                query = query.filter(BackupJob.status == status)
            if trigger_source:
                query = query.filter(BackupJob.trigger_source == trigger_source)
            if search:
                query = query.filter(
                    or_(
                        BackupJob.filename.icontains(search, autoescape=True),
                        BackupJob.description.icontains(search, autoescape=True),
                    )
                )

            total = query.count()
            backups = cast(
                list[BackupJob],
                query.order_by(BackupJob.created_at.desc(), BackupJob.id.desc())
                .limit(limit)
                .offset(offset)
                .all(),
            )
            db.expunge_all()
            return backups, total

    async def list_backups(
        self,
        limit: int = 50,
        offset: int = 0,
        status: BackupStatus | None = None,
        trigger_source: BackupTrigger | None = None,
        search: str | None = None,
    ) -> tuple[list[BackupJob], int]:
        """One page of the backups that match all filters, and how many match (non-blocking)"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, self._list_backups_sync, limit, offset, status, trigger_source, search
        )

    def _get_backup_stats_sync(self) -> dict[str, Any]:
        """Get backup statistics (sync method for thread pool)"""
        with SessionLocal() as db:
            total_backups = db.query(BackupJob).count()
            completed_backups = (
                db.query(BackupJob).filter(BackupJob.status == BackupStatus.COMPLETED).count()
            )

            # Total backup storage used
            total_size = (
                db.execute(
                    text(
                        "SELECT COALESCE(SUM(file_size), 0) FROM backup_jobs"
                        " WHERE status IN ('completed', 'restored')"
                    )
                ).scalar()
                or 0
            )

            # Latest successful backup
            latest_backup = (
                db.query(BackupJob)
                .filter(BackupJob.status == BackupStatus.COMPLETED)
                .order_by(BackupJob.completed_at.desc())
                .first()
            )

            return {
                "total_backups": total_backups,
                "completed_backups": completed_backups,
                "total_size_gb": round(total_size / (1024**3), 2),
                "total_size_bytes": int(total_size),
                "latest_backup_date": latest_backup.completed_at if latest_backup else None,
                "retention_days": settings.BACKUP_RETENTION_DAYS,
                "backup_directory": str(self.backup_dir),
            }

    async def get_backup_stats(self) -> dict[str, Any]:
        """Get backup statistics (non-blocking)"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._get_backup_stats_sync)

    def _delete_backup_sync(self, backup_id: int) -> None:
        """Delete backup file and record (sync for thread pool)"""
        with SessionLocal() as db:
            backup_job = db.get(BackupJob, backup_id)
            if not backup_job:
                raise ValueError(f"Backup {backup_id} not found")

            # Delete file
            file_path = Path(backup_job.file_path)
            if file_path.exists():
                file_path.unlink()

            # Delete record
            filename = backup_job.filename
            db.delete(backup_job)
            db.commit()

            logger.sync_info("Deleted backup", backup_id=backup_id, filename=filename)

    async def delete_backup(self, backup_id: int) -> bool:
        """Delete a specific backup by ID (non-blocking)"""
        # self.db stays unused: with a transaction open there, a restore and this deletion would
        # wait for each other
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, self._delete_backup_sync, backup_id)

        return True
