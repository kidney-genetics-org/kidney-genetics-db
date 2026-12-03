"""
Backup Service for production-grade PostgreSQL backups

Implements automated database backup and restore with:
- Non-blocking operations using ThreadPoolExecutor
- SHA256 checksum verification
- Flexible options (compression, parallel jobs, table exclusions)
- Safety backups before restore
- Post-restore ANALYZE for query optimizer
"""

import asyncio
import hashlib
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.constants import BACKUP_TIMEOUT_EXTENDED, BACKUP_TIMEOUT_STANDARD
from app.core.database import SessionLocal, get_thread_pool_executor
from app.core.logging import get_logger
from app.models.backup_job import BackupJob, BackupStatus, BackupTrigger

logger = get_logger(__name__)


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
                f"PostgreSQL client tool '{tool}' is not installed or not found in PATH"
            )
        return path

    @staticmethod
    def _pg_env() -> dict[str, str]:
        """Subprocess environment carrying PGPASSWORD out of argv."""
        return {**os.environ, "PGPASSWORD": settings.POSTGRES_PASSWORD.get_secret_value()}

    async def create_backup(
        self,
        user_id: int,
        description: str = "",
        include_logs: bool = False,
        include_cache: bool = False,
        compression_level: int | None = None,
        parallel_jobs: int | None = None,
        trigger_source: BackupTrigger = BackupTrigger.MANUAL_API,
    ) -> BackupJob:
        """
        Create a PostgreSQL backup with configurable options.

        Args:
            user_id: ID of user triggering backup
            description: Optional description
            include_logs: Include log tables in backup
            include_cache: Include cache tables in backup
            compression_level: 0-9 (default from settings)
            parallel_jobs: Number of parallel jobs (default from settings)
            trigger_source: How backup was triggered

        Returns:
            BackupJob object with metadata
        """
        self._require_tool("pg_dump")

        compression_level = (
            settings.BACKUP_COMPRESSION_LEVEL if compression_level is None else compression_level
        )
        parallel_jobs = settings.BACKUP_PARALLEL_JOBS if parallel_jobs is None else parallel_jobs

        # Create backup job record
        timestamp = datetime.now(timezone.utc)
        filename = f"backup_{timestamp.strftime('%Y%m%d_%H%M%S')}.dump"
        file_path = self.backup_dir / filename

        backup_job = BackupJob(
            filename=filename,
            file_path=str(file_path),
            compression_level=compression_level,
            include_logs=include_logs,
            include_cache=include_cache,
            parallel_jobs=parallel_jobs,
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
    ) -> subprocess.CompletedProcess:
        """Execute pg_dump command directly against PostgreSQL (sync, runs in thread pool)"""
        pg_dump_bin = self._require_tool("pg_dump")

        cmd = [
            pg_dump_bin,
            f"--host={settings.POSTGRES_HOST}",
            f"--port={settings.POSTGRES_PORT}",
            f"--username={settings.POSTGRES_USER}",
            f"--dbname={settings.POSTGRES_DB}",
            "--format=custom",
            f"--compress={compression_level}",
            f"--file={file_path}",
            "--verbose",
            "--no-owner",
            "--no-acl",
        ]

        # Exclude tables based on options
        if not include_logs:
            cmd.append("--exclude-table=system_logs")
        if not include_cache:
            cmd.append("--exclude-table=cache_entries")

        result = subprocess.run(
            cmd,
            env=self._pg_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=BACKUP_TIMEOUT_STANDARD,
        )

        if result.returncode != 0:
            error_msg = (
                result.stderr.decode(errors="replace")
                if isinstance(result.stderr, bytes)
                else (result.stderr or "")
            )
            raise RuntimeError(f"pg_dump failed: {error_msg}")

        return result

    async def restore_backup(
        self,
        backup_id: int,
        user_id: int,
        create_safety_backup: bool = True,
        drop_existing: bool = True,
        run_analyze: bool = True,
    ) -> dict[str, Any]:
        """
        Restore database from backup.

        BEST PRACTICE: Always creates safety backup before restore.

        Args:
            backup_id: ID of backup to restore
            user_id: ID of user performing restore
            create_safety_backup: Create safety backup before restore (recommended)
            drop_existing: Drop existing objects before restore (--clean --if-exists)
            run_analyze: Run ANALYZE after restore (recommended)

        Returns:
            Dictionary with restore results
        """
        self._require_tool("pg_restore")
        if create_safety_backup:
            self._require_tool("pg_dump")
        if run_analyze:
            self._require_tool("psql")

        backup_job = self.db.get(BackupJob, backup_id)
        if not backup_job:
            raise ValueError(f"Backup {backup_id} not found")

        if backup_job.status != BackupStatus.COMPLETED:
            raise ValueError("Can only restore completed backups")

        file_path_str = str(backup_job.file_path)
        expected_checksum = backup_job.checksum_sha256
        parallel_jobs = backup_job.parallel_jobs

        backup_path = Path(file_path_str)
        if not backup_path.exists():
            raise FileNotFoundError(f"Backup file not found: {backup_path}")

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
            # Create safety backup
            if create_safety_backup:
                await logger.info("Creating safety backup before restore")
                safety_backup_job = await self.create_backup(
                    user_id=user_id,
                    description=f"Safety backup before restoring backup {backup_id}",
                    trigger_source=BackupTrigger.PRE_RESTORE_SAFETY,
                )
                safety_backup_id = safety_backup_job.id

            # Ensure self.db holds no transaction/locks before pg_restore --clean --if-exists
            self.db.close()

            # Execute restore in thread pool (plain primitives only)
            start_time = datetime.now(timezone.utc)

            await loop.run_in_executor(
                self._executor,
                self._execute_pg_restore,
                file_path_str,
                parallel_jobs,
                drop_existing,
            )

            # Run ANALYZE for query optimizer (BEST PRACTICE)
            if run_analyze:
                await logger.info("Running ANALYZE on restored database")
                await loop.run_in_executor(self._executor, self._run_analyze)

            # Mark backup as restored in a fresh session
            with SessionLocal() as db:
                restored_job = db.get(BackupJob, backup_id)
                if restored_job is not None:
                    restored_job.status = BackupStatus.RESTORED
                    db.commit()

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
                "analyzed": run_analyze,
            }

        except Exception as e:
            await logger.error(
                "Database restore failed",
                error=e,
                backup_id=backup_id,
                safety_backup_id=safety_backup_id,
            )
            raise

    def _execute_pg_restore(
        self,
        file_path: str,
        parallel_jobs: int | None,
        drop_existing: bool,
    ) -> subprocess.CompletedProcess:
        """Execute pg_restore command directly against PostgreSQL (sync, runs in thread pool)"""
        pg_restore_bin = self._require_tool("pg_restore")

        cmd = [
            pg_restore_bin,
            f"--host={settings.POSTGRES_HOST}",
            f"--port={settings.POSTGRES_PORT}",
            f"--username={settings.POSTGRES_USER}",
            f"--dbname={settings.POSTGRES_DB}",
            "--verbose",
            "--no-owner",
            "--no-acl",
        ]

        if drop_existing:
            cmd.extend(["--clean", "--if-exists"])

        # Add parallel jobs for faster restore (requires file path positional arg, not stdin)
        if parallel_jobs and parallel_jobs > 1:
            cmd.append(f"--jobs={parallel_jobs}")

        cmd.append(file_path)

        result = subprocess.run(
            cmd,
            env=self._pg_env(),
            capture_output=True,
            text=True,
            timeout=BACKUP_TIMEOUT_EXTENDED,
        )

        if result.returncode != 0:
            raise RuntimeError(f"pg_restore failed: {result.stderr}")

        return result

    def _run_analyze(self) -> None:
        """Run ANALYZE on all tables (BEST PRACTICE after restore)"""
        psql_bin = self._require_tool("psql")

        cmd = [
            psql_bin,
            f"--host={settings.POSTGRES_HOST}",
            f"--port={settings.POSTGRES_PORT}",
            f"--username={settings.POSTGRES_USER}",
            f"--dbname={settings.POSTGRES_DB}",
            "-c",
            "ANALYZE;",
        ]
        subprocess.run(cmd, env=self._pg_env(), check=True, capture_output=True, text=True)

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
            result = db.execute(
                text("SELECT pg_database_size(:dbname)"), {"dbname": settings.POSTGRES_DB}
            )
            return result.scalar() or 0

    def _get_table_count(self) -> int:
        """Get count of tables in database (sync, runs in thread pool)"""
        with SessionLocal() as db:
            result = db.execute(
                text("SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'public'")
            )
            return result.scalar() or 0

    def _cleanup_old_backups_sync(self) -> int:
        """Delete expired backups (sync for thread pool)"""
        now = datetime.now(timezone.utc)

        with SessionLocal() as db:
            old_backups = (
                db.query(BackupJob)
                .filter(BackupJob.status == BackupStatus.COMPLETED, BackupJob.expires_at < now)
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
            return deleted_count

    async def cleanup_old_backups(self) -> int:
        """Delete expired backups (non-blocking)"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._cleanup_old_backups_sync)

    def _list_backups_sync(
        self, limit: int = 50, status: BackupStatus | None = None
    ) -> list[BackupJob]:
        """List backups with optional filtering (sync for thread pool)"""
        with SessionLocal() as db:
            query = db.query(BackupJob).order_by(BackupJob.created_at.desc())

            if status:
                query = query.filter(BackupJob.status == status)

            backups = cast(list[BackupJob], query.limit(limit).all())
            db.expunge_all()
            return backups

    async def list_backups(
        self, limit: int = 50, status: BackupStatus | None = None
    ) -> list[BackupJob]:
        """List backups with optional filtering (non-blocking)"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._list_backups_sync, limit, status)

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
                        "SELECT COALESCE(SUM(file_size), 0) FROM backup_jobs WHERE status = 'completed'"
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
                "latest_backup_date": latest_backup.completed_at if latest_backup else None,
                "retention_days": settings.BACKUP_RETENTION_DAYS,
                "backup_directory": str(self.backup_dir),
            }

    async def get_backup_stats(self) -> dict[str, Any]:
        """Get backup statistics (non-blocking)"""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._get_backup_stats_sync)

    def _delete_backup_sync(self, backup_id: int, filename: str) -> None:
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
            db.delete(backup_job)
            db.commit()

            logger.sync_info("Deleted backup", backup_id=backup_id, filename=filename)

    async def delete_backup(self, backup_id: int) -> bool:
        """Delete a specific backup by ID (non-blocking)"""
        # Get filename before deletion
        backup_job = self.db.get(BackupJob, backup_id)
        if not backup_job:
            raise ValueError(f"Backup {backup_id} not found")

        filename = backup_job.filename

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._executor, self._delete_backup_sync, backup_id, filename)

        return True
