"""One maintenance loop prunes logs and expired cache rows soon after start, then periodically."""

import asyncio
import threading
import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from sqlalchemy import JSON, text

from app.core.config import settings
from app.core.logging.maintenance import LogMaintenance
from app.models.system_setting import SettingCategory, SettingType, SystemSetting


@pytest.fixture
def steps(monkeypatch):
    """Record the housekeeping steps instead of running them."""
    calls: list[str] = []
    for name in ("cleanup_expired_cache", "cleanup_old_logs", "monitor_log_volume"):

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
