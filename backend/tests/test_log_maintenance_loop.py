"""One maintenance loop prunes logs and expired cache rows soon after start, then periodically."""

import asyncio
import threading
import uuid
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import JSON, text

from app.core.config import settings
from app.core.logging import maintenance as maintenance_module
from app.core.logging.maintenance import LogMaintenance
from app.models.system_setting import SettingCategory, SettingType, SystemSetting


@pytest.fixture
def steps(monkeypatch):
    """Record the housekeeping steps instead of running them."""
    calls: list[str] = []
    for name in (
        "cleanup_expired_cache",
        "cleanup_old_logs",
        "reclaim_log_space",
        "monitor_log_volume",
    ):

        async def step(_self, name=name):
            calls.append(name)

        monkeypatch.setattr(LogMaintenance, name, step)
    return calls


async def _run_for(maintenance: LogMaintenance, seconds: float) -> None:
    await maintenance.start()
    await asyncio.sleep(seconds)
    await maintenance.stop()


async def test_everything_runs_soon_after_start_and_retention_keeps_its_own_interval(steps):
    await _run_for(LogMaintenance(initial_delay_seconds=0.01, interval_seconds=0.02), 0.3)
    assert steps.count("cleanup_expired_cache") > 2
    assert steps.count("monitor_log_volume") > 2
    assert steps.count("cleanup_old_logs") == 1  # every 24 h
    assert steps.count("reclaim_log_space") == 1  # right after it


async def test_start_does_not_run_anything_yet(steps):
    maintenance = LogMaintenance()
    assert 0 < maintenance.initial_delay_seconds <= 300
    await _run_for(maintenance, 0.05)
    assert steps == []


async def test_a_failing_step_neither_ends_the_loop_nor_skips_the_others(steps, monkeypatch):
    async def fail(_self):
        steps.append("failed")
        raise RuntimeError("database away")

    monkeypatch.setattr(LogMaintenance, "cleanup_old_logs", fail)
    await _run_for(LogMaintenance(initial_delay_seconds=0, interval_seconds=0.02), 0.3)
    assert steps.count("failed") > 2  # retried at the next pass, not a day later
    assert steps.count("monitor_log_volume") > 2


def test_interval_comes_from_the_setting(monkeypatch):
    monkeypatch.setattr(settings, "CACHE_CLEANUP_INTERVAL", 1234)
    assert LogMaintenance().interval_seconds == 1234


async def test_stop_ends_a_running_retention_thread(monkeypatch):
    """The thread outlives a cancelled task, so it has to notice the stop itself."""
    maintenance = LogMaintenance(initial_delay_seconds=0)
    started, ended = threading.Event(), threading.Event()

    def endless_cleanup():
        started.set()
        while not maintenance._stopping.wait(0.01):
            pass
        ended.set()

    async def no_step(_self):
        return None

    monkeypatch.setattr(LogMaintenance, "cleanup_expired_cache", no_step)
    monkeypatch.setattr(maintenance, "_cleanup_old_logs_sync", endless_cleanup)
    await maintenance.start()
    assert await asyncio.to_thread(started.wait, 5)
    await maintenance.stop()
    assert await asyncio.to_thread(ended.wait, 5)


async def test_expired_cache_rows_and_old_logs_are_deleted(test_engine):
    key = f"maintenance-{uuid.uuid4()}"
    with test_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO cache_entries (cache_key, namespace, data, expires_at) VALUES "
                "(:k, 'test', '{}', now() - interval '1 hour'), "
                "(:k || '-live', 'test', '{}', now() + interval '1 hour')"
            ),
            {"k": key},
        )
        conn.execute(
            text(
                "INSERT INTO system_logs (timestamp, level, logger, message) VALUES "
                "(now() - interval '400 days', 'INFO', :k, 'old'), (now(), 'INFO', :k, 'new')"
            ),
            {"k": key},
        )
    try:
        await _run_for(LogMaintenance(initial_delay_seconds=0), 1.0)
        with test_engine.connect() as conn:
            keys = conn.execute(
                text("SELECT cache_key FROM cache_entries WHERE cache_key LIKE :k || '%'"),
                {"k": key},
            ).scalars()
            assert list(keys) == [f"{key}-live"]
            logs = conn.execute(
                text("SELECT message FROM system_logs WHERE logger = :k"), {"k": key}
            ).scalars()
            assert list(logs) == ["new"]
    finally:
        with test_engine.begin() as conn:
            conn.execute(text("DELETE FROM system_logs WHERE logger = :k"), {"k": key})


@pytest.mark.parametrize("stored", [0, -5, 999999999, "junk", None, 1, 3650])
def test_retention_setting_can_never_delete_every_log(db_session, monkeypatch, stored):
    @contextmanager
    def test_transaction():
        yield db_session

    monkeypatch.setattr("app.core.database.get_db_context", test_transaction)
    monkeypatch.setattr(db_session, "commit", db_session.flush)
    monkeypatch.setattr("app.core.logging.maintenance.logger", log := MagicMock())
    setting = (
        db_session.query(SystemSetting).filter_by(key="logging.log_retention_days").one_or_none()
    )
    if setting is None:
        setting = SystemSetting(
            key="logging.log_retention_days",
            value_type=SettingType.NUMBER,
            category=SettingCategory.LOGGING,
            default_value=30,
        )
        db_session.add(setting)
    setting.value = JSON.NULL if stored is None else stored
    marker = f"retention-{uuid.uuid4()}"
    db_session.execute(
        text(
            "INSERT INTO system_logs (timestamp, level, logger, message) VALUES "
            "(now() - interval '5 minutes', 'INFO', :m, 'recent'), "
            "(now() - interval '20 days', 'INFO', :m, '20 days'), "
            "(now() - interval '8 days', 'DEBUG', :m, 'old debug'), "
            "(now() - interval '5000 days', 'INFO', :m, 'ancient')"
        ),
        {"m": marker},
    )
    db_session.flush()

    LogMaintenance()._cleanup_old_logs_sync()

    left = db_session.execute(
        text("SELECT message FROM system_logs WHERE logger = :m ORDER BY id"), {"m": marker}
    ).scalars()
    assert list(left) == (["recent"] if stored == 1 else ["recent", "20 days"])
    assert log.sync_warning.called == (stored not in (1, 3650))


async def test_the_space_of_deleted_logs_is_given_back(test_engine, monkeypatch):
    marker = f"reclaim-{uuid.uuid4()}"
    size = text("SELECT pg_total_relation_size('system_logs')")
    with test_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO system_logs (level, logger, message) "
                "SELECT 'INFO', :m, repeat('x', 500) FROM generate_series(1, 20000)"
            ),
            {"m": marker},
        )
        conn.execute(
            text(
                "DELETE FROM system_logs WHERE logger = :m AND id NOT IN "
                "(SELECT id FROM system_logs WHERE logger = :m ORDER BY id LIMIT 5)"
            ),
            {"m": marker},
        )
        before = conn.execute(size).scalar_one()
    try:
        await LogMaintenance().reclaim_log_space()  # small table: left alone
        with test_engine.connect() as conn:
            assert conn.execute(size).scalar_one() >= before

        monkeypatch.setattr(maintenance_module, "RECLAIM_MIN_BYTES", 1024 * 1024)
        await LogMaintenance().reclaim_log_space()
        with test_engine.connect() as conn:
            assert conn.execute(size).scalar_one() < before / 4
            kept = text("SELECT count(*) FROM system_logs WHERE logger = :m")
            assert conn.execute(kept, {"m": marker}).scalar_one() == 5
    finally:
        with test_engine.begin() as conn:
            conn.execute(text("DELETE FROM system_logs WHERE logger = :m"), {"m": marker})


async def test_a_large_log_table_is_reported_once_a_day(monkeypatch):
    volume = {"total_logs": 1, "last_hour": 0, "last_day": 0, "errors_last_hour": 0}
    volume |= {"table_size_bytes": 2 * 1024**3, "table_size_mb": 2048.0}
    maintenance = LogMaintenance()
    monkeypatch.setattr(maintenance, "_query_log_volume_sync", lambda: volume)
    monkeypatch.setattr(maintenance_module, "logger", log := AsyncMock())
    await maintenance.monitor_log_volume()
    await maintenance.monitor_log_volume()
    assert log.warning.await_count == 1
