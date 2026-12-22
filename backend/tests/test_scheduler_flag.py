"""AUTO_UPDATE_ENABLED=false keeps the annotation cron jobs off (#378)."""

from datetime import datetime, timedelta

import pytest

from app.core.config import settings
from app.core.scheduler import AnnotationScheduler


@pytest.mark.unit
async def test_flag_off_registers_no_cron_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AUTO_UPDATE_ENABLED", False)
    scheduler = AnnotationScheduler()
    scheduler.start()
    assert not scheduler.is_running
    assert scheduler.get_jobs() == []
    assert scheduler.trigger_job("daily_incremental") is False


@pytest.mark.unit
async def test_flag_on_schedules_daily_and_weekly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "AUTO_UPDATE_ENABLED", True)
    scheduler = AnnotationScheduler()
    scheduler.start()
    try:
        assert {j["id"] for j in scheduler.get_jobs()} == {"daily_incremental", "weekly_full"}
    finally:
        scheduler.stop()


@pytest.mark.unit
async def test_weekly_full_update_is_not_blocked_by_the_daily_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An incremental run at 02:00 that lasts over an hour would make the 03:00 full run skip."""
    monkeypatch.setattr(settings, "AUTO_UPDATE_ENABLED", True)
    scheduler = AnnotationScheduler()
    scheduler.start()
    try:
        daily = scheduler.scheduler.get_job("daily_incremental").trigger
        weekly = scheduler.scheduler.get_job("weekly_full").trigger
        start = datetime(2026, 1, 5, tzinfo=daily.timezone)  # a Monday
        runs = []
        now = start
        while (run := daily.get_next_fire_time(None, now)) < start + timedelta(days=7):
            runs.append(run.weekday())
            now = run + timedelta(seconds=1)
        assert runs == [0, 1, 2, 3, 4, 5]
        assert weekly.get_next_fire_time(None, start).weekday() == 6
    finally:
        scheduler.stop()
