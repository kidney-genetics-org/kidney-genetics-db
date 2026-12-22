"""In-app backup and restore against a scratch database that this module creates and drops.

Nothing here runs pg_restore or psql against the shared test database: the service takes its
target from settings.DATABASE_URL, which the ``scratch`` fixture points at the scratch database.
"""

import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url

from app.core.cache_service import CacheEntry, get_cache_service
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.security import create_access_token
from app.models.backup_job import BackupJob, BackupStatus, BackupTrigger
from app.services import backup_service as bs
from app.services.backup_service import BackupService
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
            conn.execute(text("INSERT INTO alembic_version VALUES ('test')"))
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

    result = await _restore(backup_id)

    assert result["success"] and result["analyzed"]
    assert result["migration_required"]  # the backup predates revision 'later'
    assert not cache.memory_cache
    with scratch.begin() as conn:
        assert _state(conn) == BACKED_UP
        # The audit trail survives; its user is unknown to the restored database
        assert _logs(conn) == [("before backup", 1), ("after backup", None)]
        assert conn.execute(text("SELECT count(*) FROM cache_entries")).scalar_one() == 0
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
    unrecorded, recent, foreign = (
        tmp_path / name
        for name in ("backup_20260102_000000.dump", "backup_20260103_000000.dump", "backup_x.dump")
    )
    for path in (unrecorded, recent, foreign):
        path.write_text("x")
    os.utime(unrecorded, (old, old))
    os.utime(foreign, (old, old))

    with SessionLocal() as db:
        assert await BackupService(db).cleanup_old_backups() == 5
        assert db.query(BackupJob).count() == 3
    assert {p.name for p in tmp_path.iterdir()} == {
        "backup_20260101_000005.dump",
        "backup_20260101_000006.dump",
        "backup_20260101_000007.dump",
        recent.name,
        foreign.name,
    }


@pytest.fixture
def admin_api(async_client, admin_user):
    token = create_access_token(admin_user.username, role="admin")
    async_client.headers["Authorization"] = f"Bearer {token}"
    return async_client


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
