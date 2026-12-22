"""One maintenance loop prunes logs and expired cache rows soon after start, then periodically."""

import asyncio
import threading
import uuid

import pytest
from sqlalchemy import text

from app.core.config import settings
from app.core.logging.maintenance import LogMaintenance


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
