"""In-app backup and restore against a scratch database that this module creates and drops.

Nothing here runs pg_restore or psql against the shared test database: the service takes its
target from settings.DATABASE_URL, which the ``scratch`` fixture points at the scratch database.
"""

import os
import re
import shutil
import subprocess
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from psycopg2.extensions import parse_dsn
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

from app.core.cache_service import VERSION_NAMESPACE, CacheEntry, get_cache_service
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.security import create_access_token
from app.models.backup_job import BackupJob, BackupStatus, BackupTrigger
from app.services import backup_service as bs
from app.services.backup_service import BackupService
from app.services.network_analysis_service import network_service
from tests.conftest import get_test_database_url

TOOLS = ("pg_dump", "pg_restore", "psql")
pytestmark = pytest.mark.integration


def _tool(name: str, url, *args: str, stdin: str | None = None) -> str:
    return subprocess.run(
        [name, f"--dbname={url.set(drivername='postgresql').render_as_string(False)}", *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _schema(url) -> list[str]:
    """Whole schema as SQL lines, without the random \\restrict keys."""
    sql = _tool("pg_dump", url, "--schema-only")
    return [line for line in sql.splitlines() if not re.match(r"\\(un)?restrict ", line)]


@pytest.fixture(scope="module")
def schema_sql() -> str:
    missing = [t for t in TOOLS if not shutil.which(t)]
    if missing:
        pytest.skip(f"PostgreSQL client tools not installed: {missing}")
    url = make_url(get_test_database_url())
    client = int(re.search(r"\d+", subprocess.check_output(["pg_dump", "-V"], text=True)).group())
    engine = create_engine(url)
    with engine.connect() as conn:
        server = conn.execute(text("SHOW server_version_num")).scalar_one()
    engine.dispose()
    if client < int(server) // 10000:
        pytest.skip(f"pg_dump {client} cannot dump server version {server}")
    return _tool("pg_dump", url, "--schema-only", "--no-owner", "--no-acl")


@pytest.fixture
def scratch(schema_sql, tmp_path, monkeypatch):
    base = make_url(get_test_database_url())
    name = f"{base.database}_restore_{os.getpid()}"
    url = base.set(database=name)
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    old_bind = SessionLocal.kw["bind"]
    engine = create_engine(url)
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        _tool("psql", url, "--quiet", "--set=ON_ERROR_STOP=1", stdin=schema_sql)
        monkeypatch.setattr(settings, "DATABASE_URL", SecretStr(url.render_as_string(False)))
        monkeypatch.setattr(settings, "BACKUP_DIR", str(tmp_path))
        SessionLocal.configure(bind=engine)
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO alembic_version VALUES ('0033')"))
            conn.execute(
                text(
                    "INSERT INTO users (id, email, username, hashed_password, role, is_active,"
                    " is_verified, failed_login_attempts) VALUES"
                    " (1, 'a@example.org', 'restorer', 'x', 'admin', true, true, 0)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO genes (hgnc_id, approved_symbol, aliases)"
                    " VALUES ('HGNC:1', 'BEFORE', '{}')"
                )
            )
            _log(conn, "before backup", 1)
            conn.execute(
                text(
                    "INSERT INTO cache_entries (cache_key, namespace, data)"
                    " VALUES ('k', 'test', '{}')"
                )
            )
        yield engine
    finally:
        SessionLocal.configure(bind=old_bind)
        engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _log(conn, message: str, user_id: int) -> None:
    conn.execute(
        text(
            "INSERT INTO system_logs (level, logger, message, user_id)"
            " VALUES ('INFO', 'roundtrip', :m, :u)"
        ),
        {"m": message, "u": user_id},
    )


def _logs(conn) -> list[tuple[str, int | None]]:
    rows = conn.execute(
        text("SELECT message, user_id FROM system_logs WHERE logger = 'roundtrip' ORDER BY id")
    )
    return [tuple(r) for r in rows]


def _change_after_backup(engine: Engine) -> None:
    """Edits, a new user with a log line, and a table a later migration might add."""
    with engine.begin() as conn:
        conn.execute(text("UPDATE genes SET approved_symbol = 'AFTER'"))
        conn.execute(text("UPDATE users SET email = 'changed@example.org' WHERE id = 1"))
        conn.execute(
            text(
                "INSERT INTO users (id, email, username, hashed_password, role, is_active,"
                " is_verified, failed_login_attempts) VALUES"
                " (2, 'b@example.org', 'late', 'x', 'admin', true, true, 0)"
            )
        )
        _log(conn, "after backup", 2)


def _state(conn) -> tuple[list[str], list[str]]:
    return (
        list(conn.execute(text("SELECT approved_symbol FROM genes")).scalars()),
        list(conn.execute(text("SELECT email FROM users ORDER BY id")).scalars()),
    )


BACKED_UP = (["BEFORE"], ["a@example.org"])
CHANGED = (["AFTER"], ["changed@example.org", "b@example.org"])


def _old_style_dump(self, file_path, compression_level, include_logs, include_cache):
    """What the service ran before it kept the table definitions."""
    url = make_url(settings.DATABASE_URL.get_secret_value())
    args = ["--format=custom", f"--file={file_path}", "--no-owner", "--no-acl"]
    args += [] if include_logs else ["--exclude-table=system_logs"]
    args += [] if include_cache else ["--exclude-table=cache_entries"]
    _tool("pg_dump", url, *args)


async def _backup(**kwargs) -> int:
    with SessionLocal() as db:
        return (await BackupService(db).create_backup(user_id=1, **kwargs)).id


async def _restore(backup_id: int, **kwargs) -> dict:
    with SessionLocal() as db:
        return await BackupService(db).restore_backup(backup_id, user_id=1, **kwargs)


@pytest.mark.parametrize("old_style", [False, True])
async def test_default_restore_brings_back_every_table(scratch, monkeypatch, old_style):
    schema = _schema(scratch.url)
    with monkeypatch.context() as m:
        if old_style:
            m.setattr(BackupService, "_execute_pg_dump", _old_style_dump)
        backup_id = await _backup()
    _change_after_backup(scratch)
    with scratch.begin() as conn:
        conn.execute(text("CREATE TABLE added_later (user_id bigint REFERENCES users (id))"))
        conn.execute(text("UPDATE alembic_version SET version_num = 'later'"))
    cache = get_cache_service()
    cache.memory_cache["stale"] = CacheEntry("stale", "test", None)
    network_service._graph_cache["stale"] = object()

    result = await _restore(backup_id)

    assert result["success"] and result["analyzed"]
    assert result["migration_required"]  # the backup is of revision 0033
    assert not cache.memory_cache
    assert "stale" not in network_service._graph_cache
    with scratch.begin() as conn:
        assert _state(conn) == BACKED_UP
        # The audit trail survives; its user is unknown to the restored database
        assert _logs(conn) == [("before backup", 1), ("after backup", None)]
        # Only the note for the other processes to forget what they cached
        namespaces = conn.execute(text("SELECT namespace FROM cache_entries")).scalars().all()
        assert namespaces == [VERSION_NAMESPACE]
        _log(conn, "sequence still works", 1)
    assert _schema(scratch.url) == schema
    assert not list(Path(settings.BACKUP_DIR).glob(".restore_*"))


async def test_backup_records_survive_and_backup_can_be_restored_again(scratch):
    backup_id = await _backup()
    _change_after_backup(scratch)

    first = await _restore(backup_id)

    with SessionLocal() as db:
        source = db.get(BackupJob, backup_id)
        safety = db.get(BackupJob, first["safety_backup_id"])
        assert source.status == BackupStatus.RESTORED and source.checksum_sha256
        assert safety.status == BackupStatus.COMPLETED
        assert safety.trigger_source == BackupTrigger.PRE_RESTORE_SAFETY
        assert Path(safety.file_path).is_file()
        assert safety.expires_at > datetime.now(timezone.utc)
        assert source.expires_at - source.created_at > timedelta(days=1)

    # Undo the restore with the safety backup, then restore the first backup once more
    second = await _restore(first["safety_backup_id"])
    with scratch.connect() as conn:
        assert _state(conn) == CHANGED
    third = await _restore(backup_id)
    with scratch.connect() as conn:
        assert _state(conn) == BACKED_UP
        ids = set(conn.execute(text("SELECT id FROM backup_jobs")).scalars())
    assert ids == {backup_id, *(r["safety_backup_id"] for r in (first, second, third))}
    assert await _backup() not in ids


async def test_restore_with_log_rows_replaces_logs_and_safety_backup_keeps_them(scratch):
    backup_id = await _backup(include_logs=True)
    _change_after_backup(scratch)

    result = await _restore(backup_id)
    with scratch.connect() as conn:
        assert _logs(conn) == [("before backup", 1)]

    await _restore(result["safety_backup_id"])
    with scratch.connect() as conn:
        assert _logs(conn) == [("before backup", 1), ("after backup", 2)]


async def test_failing_restore_changes_nothing(scratch, monkeypatch):
    backup_id = await _backup()
    _change_after_backup(scratch)
    schema = _schema(scratch.url)
    real = bs._restore_scripts
    monkeypatch.setattr(
        bs, "_restore_scripts", lambda *a: (real(*a)[0], real(*a)[1] + "SELECT 1/0;\n")
    )

    with pytest.raises(RuntimeError, match="rolled back.*division by zero"):
        await _restore(backup_id)

    with scratch.connect() as conn:
        assert _state(conn) == CHANGED
        assert _logs(conn) == [("before backup", 1), ("after backup", 2)]
        assert conn.execute(text("SELECT count(*) FROM backup_jobs")).scalar_one() == 2
    assert _schema(scratch.url) == schema


@pytest.mark.parametrize("committed", [True, False])
async def test_interrupted_restore_does_not_claim_a_rollback(
    scratch, monkeypatch, tmp_path, committed
):
    """psql dies around COMMIT: only the server knows whether it took effect."""
    backup_id = await _backup()
    _change_after_backup(scratch)
    run = "" if not committed else f'"{shutil.which("psql")}" "$@"\n'
    fake = tmp_path / "psql"
    fake.write_text(f"#!/bin/sh\n{run}kill -9 $$\n")
    fake.chmod(0o755)
    real = BackupService._require_tool
    monkeypatch.setattr(
        BackupService,
        "_require_tool",
        staticmethod(lambda tool: str(fake) if tool == "psql" else real(tool)),
    )
    cache = get_cache_service()
    cache.memory_cache["stale"] = CacheEntry("stale", "test", None)

    with pytest.raises(RuntimeError, match="probably rolled back.*please check") as error:
        await _restore(backup_id, create_safety_backup=False)

    assert "database unchanged" not in str(error.value)
    assert not cache.memory_cache
    with scratch.connect() as conn:
        assert _state(conn) == (BACKED_UP if committed else CHANGED)


async def test_restore_gives_up_when_a_table_stays_locked(scratch, monkeypatch):
    backup_id = await _backup()
    _change_after_backup(scratch)
    monkeypatch.setattr(bs, "RESTORE_LOCK_TIMEOUT", "200ms")

    with scratch.begin() as conn:
        conn.execute(text("SELECT count(*) FROM genes"))
        with pytest.raises(RuntimeError, match="lock timeout"):
            await _restore(backup_id, create_safety_backup=False)
        assert _state(conn) == CHANGED


async def test_unreadable_dump_fails_before_touching_the_database(scratch):
    backup_id = await _backup()
    _change_after_backup(scratch)
    with SessionLocal() as db:
        job = db.get(BackupJob, backup_id)
        path = Path(job.file_path)
        path.write_bytes(path.read_bytes()[:-2000])
        job.checksum_sha256 = BackupService(db)._calculate_checksum(path)
        db.commit()

    with pytest.raises(RuntimeError, match="pg_restore failed"):
        await _restore(backup_id, create_safety_backup=False)
    with scratch.connect() as conn:
        assert _state(conn) == CHANGED


async def test_cleanup_removes_expired_and_unrecorded_files_only(scratch, tmp_path):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=settings.BACKUP_RETENTION_DAYS + 1)).timestamp()

    def job(n: int, status: BackupStatus, expired: bool, **kwargs) -> BackupJob:
        path = tmp_path / f"backup_20260101_00000{n}.dump"
        path.write_text("x")
        os.utime(path, (old, old))
        return BackupJob(
            filename=path.name,
            file_path=str(path),
            file_size=1,
            status=status,
            expires_at=now + timedelta(days=-1 if expired else 1),
            **kwargs,
        )

    with SessionLocal() as db:
        db.add_all(
            [
                job(1, BackupStatus.COMPLETED, True),
                job(2, BackupStatus.RESTORED, True),
                job(3, BackupStatus.FAILED, True),
                job(4, BackupStatus.RUNNING, True, created_at=now - timedelta(days=2)),
                job(5, BackupStatus.RUNNING, True),
                job(6, BackupStatus.COMPLETED, False, trigger_source="pre_restore_safety"),
                job(7, BackupStatus.RESTORED, False),
            ]
        )
        db.commit()
    stale, active = (tmp_path / name for name in (".restore_stale", ".restore_active"))
    for path in (stale, active):
        path.mkdir()
        (path / "dump.sql").write_text("users")
    unrecorded, recent, foreign = (
        tmp_path / name
        for name in ("backup_20260102_000000.dump", "backup_20260103_000000.dump", "backup_x.dump")
    )
    for path in (unrecorded, recent, foreign):
        path.write_text("x")
    os.utime(unrecorded, (old, old))
    os.utime(foreign, (old, old))

    with SessionLocal() as db, bs._locked_directory(active):
        assert await BackupService(db).cleanup_old_backups() == 5
        assert db.query(BackupJob).count() == 3
    assert {p.name for p in tmp_path.iterdir()} == {
        "backup_20260101_000005.dump",
        "backup_20260101_000006.dump",
        "backup_20260101_000007.dump",
        recent.name,
        foreign.name,
        active.name,
    }


async def test_cleanup_keeps_the_newest_usable_backup_and_files_of_a_rebuilt_database(
    scratch, tmp_path
):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=400)).timestamp()
    paths = [tmp_path / f"backup_20250101_00000{n}.dump" for n in range(4)]
    for path in paths:
        path.write_text("x")
        os.utime(path, (old, old))
    older, newest, lost, unrecorded = paths
    lost.unlink()
    truncated = tmp_path / "backup_20250101_000009.dump"
    truncated.write_text("")
    os.utime(truncated, (old, old))

    async def cleanup() -> set[str]:
        with SessionLocal() as db:
            await BackupService(db).cleanup_old_backups()
        return {p.name for p in tmp_path.iterdir()}

    # No records at all: the files are all there is
    assert await cleanup() == {p.name for p in (older, newest, unrecorded, truncated)}

    with SessionLocal() as db:
        for days, path in ((50, older), (40, newest), (30, lost), (20, truncated)):
            db.add(
                BackupJob(
                    filename=path.name,
                    file_path=str(path),
                    file_size=1,
                    status=BackupStatus.COMPLETED,
                    created_at=now - timedelta(days=days),
                    expires_at=now - timedelta(days=days - 7),
                )
            )
        db.commit()
    assert await cleanup() == {newest.name}
    assert await cleanup() == {newest.name}


def test_connection_values_with_spaces_and_quotes_reach_the_tools(monkeypatch):
    monkeypatch.setattr(
        settings,
        "DATABASE_URL",
        SecretStr(
            "postgresql+psycopg2://my%20user:secret@db.example.org:5433/my%20db"
            "?application_name=it%27s%20kgdb&options=-c%20geqo%3Doff"
        ),
    )
    argument = BackupService._pg_connection()
    assert "secret" not in argument
    assert parse_dsn(argument.removeprefix("--dbname=")) == {
        "user": "my user",
        "host": "db.example.org",
        "port": "5433",
        "dbname": "my db",
        "application_name": "it's kgdb",
        "options": "-c geqo=off",
    }


async def test_restore_keeps_privileges_on_the_schema(scratch):
    backup_id = await _backup()
    privileges = text(
        "SELECT nspacl::text, (SELECT array_agg(defaclacl::text ORDER BY defaclobjtype)"
        " FROM pg_default_acl WHERE defaclnamespace = n.oid)::text"
        " FROM pg_namespace n WHERE nspname = 'public'"
    )
    with scratch.begin() as conn:
        for kind in ("TABLES", "SEQUENCES", "FUNCTIONS", "TYPES"):
            privilege = {"TABLES": "SELECT", "FUNCTIONS": "EXECUTE"}.get(kind, "USAGE")
            conn.execute(
                text(
                    f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT {privilege} ON {kind}"
                    " TO pg_read_all_data WITH GRANT OPTION"
                )
            )
        conn.execute(text("GRANT CREATE ON SCHEMA public TO PUBLIC"))
        before = tuple(conn.execute(privileges).one())
    assert "pg_read_all_data" in before[1]

    await _restore(backup_id, create_safety_backup=False)

    with scratch.connect() as conn:
        after = tuple(conn.execute(privileges).one())
        granted = conn.execute(text("SELECT relacl::text FROM pg_class WHERE relname = 'genes'"))
        assert "pg_read_all_data=r*" in granted.scalar_one()
    assert after == before


@pytest.fixture
def admin_api(async_client, admin_user):
    token = create_access_token(admin_user.username, role="admin")
    async_client.headers["Authorization"] = f"Bearer {token}"
    return async_client


async def test_list_pages_filters_and_searches(scratch, admin_api):
    same_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with SessionLocal() as db:
        for n in range(5):
            db.add(
                BackupJob(
                    filename=f"backup_{n}.dump",
                    file_path="x",
                    status=BackupStatus.FAILED if n == 4 else BackupStatus.COMPLETED,
                    trigger_source=(
                        BackupTrigger.PRE_RESTORE_SAFETY if n % 2 else BackupTrigger.MANUAL_API
                    ),
                    description={0: "Before 100% import", 1: "100 genes"}.get(n),
                    created_at=same_time,
                )
            )
        db.commit()

    async def listed(**params) -> tuple[list[str], int]:
        response = await admin_api.get("/api/admin/backups", params=params)
        assert response.status_code == 200
        body = response.json()
        return [b["filename"][7:-5] for b in body["backups"]], body["total"]

    assert await listed(limit=2) == (["4", "3"], 5)
    assert await listed(limit=2, offset=2) == (["2", "1"], 5)
    assert await listed(limit=2, offset=4) == (["0"], 5)
    assert await listed(trigger_source="pre_restore_safety") == (["3", "1"], 2)
    assert await listed(status="failed", trigger_source="manual_api") == (["4"], 1)
    assert await listed(search="BACKUP_3") == (["3"], 1)
    assert await listed(search="100%") == (["0"], 1)
    assert await listed(search="_", limit=1) == (["4"], 5)
    assert await listed(search="b%p") == ([], 0)
    nul = await admin_api.get("/api/admin/backups?search=%00")
    assert nul.status_code == 422
    for bad in ({"offset": -1}, {"limit": 201}, {"trigger_source": "x"}, {"search": "x" * 201}):
        response = await admin_api.get("/api/admin/backups", params=bad)
        assert response.status_code == 400


async def test_missing_client_tools_give_a_clear_503(admin_api, db_session, monkeypatch):
    monkeypatch.setattr(bs.shutil, "which", lambda _tool: None)
    before = db_session.query(BackupJob).count()

    for path in ("create", "restore/1"):
        response = await admin_api.post(f"/api/admin/backups/{path}", json={})
        assert response.status_code == 503
        assert "postgresql-client" in response.text
    assert db_session.query(BackupJob).count() == before


async def test_impossible_restores_are_client_errors(admin_api, monkeypatch):
    monkeypatch.setattr(bs.shutil, "which", lambda tool: f"/usr/bin/{tool}")
    missing = await admin_api.post("/api/admin/backups/restore/999999999", json={})
    assert missing.status_code == 404
    keep = await admin_api.post("/api/admin/backups/restore/1", json={"drop_existing": False})
    assert keep.status_code == 400


@pytest.mark.parametrize(
    ("restored", "migration_required", "newer_schema"),
    [("head", False, False), ("0033", True, False), ("9999", False, True), (None, True, False)],
)
async def test_restore_compares_the_schema_with_the_one_the_code_needs(
    scratch, restored, migration_required, newer_schema
):
    """The replaced database may have been outdated too, or newer than this version."""
    with scratch.begin() as conn:
        if restored is None:
            conn.execute(text("DROP TABLE alembic_version"))
        else:
            revision = bs._code_revisions()[0] if restored == "head" else restored
            conn.execute(text("UPDATE alembic_version SET version_num = :r"), {"r": revision})
    backup_id = await _backup()
    result = await _restore(backup_id, create_safety_backup=False)
    assert result["success"]
    assert (result["migration_required"], result["newer_schema"]) == (
        migration_required,
        newer_schema,
    )


async def test_restore_that_cannot_tell_its_schema_changes_nothing(scratch, monkeypatch):
    backup_id = await _backup()
    _change_after_backup(scratch)
    monkeypatch.setattr(bs, "_code_revisions", MagicMock(side_effect=ValueError("two heads")))
    with pytest.raises(ValueError, match="two heads"):
        await _restore(backup_id)
    with scratch.connect() as conn:
        assert _state(conn) == CHANGED


def test_cleanup_never_sees_a_restore_directory_before_its_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BACKUP_DIR", str(tmp_path))
    made, cleaned = threading.Event(), threading.Event()
    real = bs.tempfile.TemporaryDirectory

    def slow(*args, **kwargs):
        directory = real(*args, **kwargs)
        made.set()
        cleaned.wait(0.3)  # the cleanup has to wait for the lock
        return directory

    def clean():
        made.wait(5)
        bs.remove_stale_restore_dirs()
        cleaned.set()

    monkeypatch.setattr(bs.tempfile, "TemporaryDirectory", slow)
    cleaner = threading.Thread(target=clean)
    cleaner.start()
    with bs._restore_directory(tmp_path) as tmp:
        cleaner.join(5)
        assert cleaned.is_set() and Path(tmp).is_dir()
    assert list(tmp_path.iterdir()) == []


async def test_deleting_a_backup_leaves_no_transaction_open(scratch):
    backup_id = await _backup()
    with SessionLocal() as db:
        await BackupService(db).delete_backup(backup_id)
        assert not db.in_transaction()
        with pytest.raises(ValueError, match="not found"):
            await BackupService(db).delete_backup(backup_id)


def test_total_size_of_small_backups_is_exact(scratch):
    with SessionLocal() as db:
        db.add(
            BackupJob(filename="s", file_path="s", file_size=1234, status=BackupStatus.COMPLETED)
        )
        db.commit()
        assert BackupService(db)._get_backup_stats_sync()["total_size_bytes"] == 1234
