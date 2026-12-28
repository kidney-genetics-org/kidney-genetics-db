"""
Periodic housekeeping: log retention, log volume checks and expired cache rows.
"""

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

# First pass shortly after start, so a deployment restarted daily still prunes
INITIAL_DELAY_SECONDS = 60.0
MIN_INTERVAL_SECONDS = 60.0

DEFAULT_RETENTION_DAYS = 30
MAX_RETENTION_DAYS = 3650
DEBUG_RETENTION_DAYS = 7

# Deleting rows leaves the table as large as it was; rewrite it once most of it is empty
RECLAIM_MIN_BYTES = 256 * 1024 * 1024
RECLAIM_FACTOR = 4
SIZE_WARNING_INTERVAL_SECONDS = 24 * 3600.0


class LogMaintenance:
    """
    One background loop for all periodic housekeeping.

    Every ``CACHE_CLEANUP_INTERVAL`` seconds it removes expired cache entries and checks the
    log volume; log retention runs in the same loop every ``cleanup_interval_hours``.
    """

    def __init__(
        self,
        retention_days: int = DEFAULT_RETENTION_DAYS,
        cleanup_interval_hours: int = 24,
        initial_delay_seconds: float = INITIAL_DELAY_SECONDS,
        interval_seconds: float | None = None,
    ):
        """
        Initialize log maintenance configuration.

        Args:
            retention_days: Number of days to retain logs
            cleanup_interval_hours: Hours between log retention runs
            initial_delay_seconds: Wait before the first pass
            interval_seconds: Seconds between passes (default CACHE_CLEANUP_INTERVAL)
        """
        self.retention_days = retention_days
        self.cleanup_interval_hours = cleanup_interval_hours
        self.initial_delay_seconds = initial_delay_seconds
        self.interval_seconds = (
            max(settings.CACHE_CLEANUP_INTERVAL, MIN_INTERVAL_SECONDS)
            if interval_seconds is None
            else interval_seconds
        )
        self._next_size_warning = 0.0
        self._task: asyncio.Task[None] | None = None
        self._stopping = threading.Event()  # seen by the cleanup thread, which outlives a cancel

    async def start(self) -> None:
        """Start the maintenance loop."""
        await logger.info(
            "Starting log maintenance",
            retention_days=self.retention_days,
            cleanup_interval_hours=self.cleanup_interval_hours,
            interval_seconds=self.interval_seconds,
        )
        self._stopping.clear()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """Stop the maintenance loop and wait until it has ended."""
        self._stopping.set()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

        await logger.info("Log maintenance stopped")

    async def _loop(self) -> None:
        """Run the housekeeping steps periodically; a failing step never ends the loop."""
        next_retention = 0.0
        await asyncio.sleep(self.initial_delay_seconds)
        while True:
            await self._step("cache cleanup", self.cleanup_expired_cache)
            if time.monotonic() >= next_retention and await self._step(
                "log retention", self.cleanup_old_logs
            ):
                next_retention = time.monotonic() + self.cleanup_interval_hours * 3600
                await self._step("log space reclaim", self.reclaim_log_space)
            await self._step("log volume check", self.monitor_log_volume)
            await asyncio.sleep(self.interval_seconds)

    async def _step(self, name: str, run: Callable[[], Awaitable[Any]]) -> bool:
        """Run one housekeeping step; True when it did not fail."""
        try:
            await run()
            return True
        except Exception as e:
            await logger.error("Maintenance step failed", error=e, step=name)
            return False

    async def cleanup_expired_cache(self) -> int:
        """Remove expired cache entries from memory and database."""
        from app.core.cache_service import get_cache_service
        from app.core.database import SessionLocal

        with SessionLocal() as db:  # enables the database layer; opens no connection itself
            return await get_cache_service(db).cleanup_expired()

    def _checked_retention_days(self, stored: Any) -> int:
        """The stored retention, or the default for a value that would delete every log."""
        try:
            days = int(stored)
        except (TypeError, ValueError, OverflowError):
            days = 0
        if 1 <= days <= MAX_RETENTION_DAYS:
            return days
        logger.sync_warning(
            "Invalid log retention setting, using the default",
            stored_value=str(stored)[:100],
            allowed=f"1-{MAX_RETENTION_DAYS} days",
            retention_days=self.retention_days,
        )
        return self.retention_days

    def _cleanup_old_logs_sync(self) -> tuple[int, datetime]:
        """Run log retention cleanup synchronously (intended for asyncio.to_thread)."""
        from app.core.database import get_db_context

        with get_db_context() as db:
            # Try to read retention days from system_settings table first
            try:
                from app.models.system_setting import SystemSetting

                setting = (
                    db.query(SystemSetting)
                    .filter(SystemSetting.key == "logging.log_retention_days")
                    .first()
                )
                retention_days = (
                    self.retention_days
                    if setting is None
                    else self._checked_retention_days(setting.value)
                )
            except Exception:
                retention_days = self.retention_days

            now = datetime.now(timezone.utc)
            cutoff_time = now - timedelta(days=retention_days)
            cutoffs = {
                "cutoff": cutoff_time,
                "debug_cutoff": now - timedelta(days=min(retention_days, DEBUG_RETENTION_DAYS)),
            }
            expired = "timestamp < :cutoff OR (level = 'DEBUG' AND timestamp < :debug_cutoff)"

            # Count logs to be deleted
            count_query = f"SELECT COUNT(*) FROM system_logs WHERE {expired}"  # noqa: S608
            count_result = db.execute(text(count_query), cutoffs).scalar() or 0

            total_deleted = 0
            if count_result > 0:
                # Delete old logs in batches to avoid locking
                batch_size = 1000

                while True:
                    delete_query = f"""
                        DELETE FROM system_logs
                        WHERE id IN (
                            SELECT id FROM system_logs
                            WHERE {expired}
                            LIMIT :batch_size
                        )
                    """  # noqa: S608

                    result = db.execute(text(delete_query), {**cutoffs, "batch_size": batch_size})

                    deleted = result.rowcount or 0
                    total_deleted += deleted
                    db.commit()

                    if deleted < batch_size:
                        break

                    if self._stopping.wait(0.1):  # Brief pause between batches
                        break

            return total_deleted, cutoff_time

    async def cleanup_old_logs(self) -> dict[str, Any]:
        """
        Clean up logs older than retention period.

        Returns:
            Statistics about the cleanup operation
        """
        total_deleted, cutoff_time = await asyncio.to_thread(self._cleanup_old_logs_sync)

        if total_deleted > 0:
            await logger.info(
                "Log cleanup completed",
                logs_deleted=total_deleted,
                cutoff_date=cutoff_time.isoformat(),
            )
            return {"logs_deleted": total_deleted, "cutoff_date": cutoff_time.isoformat()}

        await logger.debug("No logs to cleanup", cutoff_date=cutoff_time.isoformat())
        return {"logs_deleted": 0}

    def _reclaim_log_space_sync(self) -> tuple[int, int] | None:
        """Rewrite system_logs if most of it is empty; its size before and after, or None."""
        from app.core.database import SessionLocal

        size_query = text("SELECT pg_total_relation_size('system_logs')")
        with SessionLocal() as db:
            engine = db.get_bind().engine
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            before = conn.execute(size_query).scalar_one()
            if before < RECLAIM_MIN_BYTES:
                return None
            live = conn.execute(
                text("SELECT coalesce(sum(pg_column_size(l.*)), 0) FROM system_logs l")
            ).scalar_one()
            if before < RECLAIM_FACTOR * live:
                return None
            try:
                # Log writes wait meanwhile: give up rather than hold them for long
                conn.execute(text("SET lock_timeout = '5s'"))
                conn.execute(text("SET statement_timeout = '60s'"))
                conn.execute(text("VACUUM (FULL, ANALYZE) system_logs"))
            finally:
                conn.execute(text("RESET lock_timeout"))
                conn.execute(text("RESET statement_timeout"))
            return before, conn.execute(size_query).scalar_one()

    async def reclaim_log_space(self) -> None:
        """Give the space of deleted logs back to the disk."""
        sizes = await asyncio.to_thread(self._reclaim_log_space_sync)
        if sizes:
            before, after = (round(size / 1024 / 1024, 2) for size in sizes)
            await logger.info("Log table space reclaimed", before_mb=before, after_mb=after)

    def _query_log_volume_sync(self) -> dict[str, Any]:
        """Query system_logs volume statistics synchronously (intended for asyncio.to_thread)."""
        from app.core.database import get_db_context

        with get_db_context() as db:
            stats_query = """
                SELECT
                    COUNT(*) as total_logs,
                    COUNT(*) FILTER (WHERE timestamp > NOW() - INTERVAL '1 hour') as last_hour,
                    COUNT(*) FILTER (WHERE timestamp > NOW() - INTERVAL '24 hours') as last_day,
                    COUNT(*) FILTER (WHERE level = 'ERROR' AND timestamp > NOW() - INTERVAL '1 hour') as errors_last_hour,
                    pg_total_relation_size('system_logs') as table_size_bytes
                FROM system_logs
            """

            result = db.execute(text(stats_query)).first()
            return {
                "total_logs": result.total_logs,
                "last_hour": result.last_hour,
                "last_day": result.last_day,
                "errors_last_hour": result.errors_last_hour,
                "table_size_bytes": result.table_size_bytes,
                "table_size_mb": round(result.table_size_bytes / 1024 / 1024, 2),
            }

    async def monitor_log_volume(self) -> dict[str, Any]:
        """
        Monitor log volume and alert if growing too fast.

        Returns:
            Current log volume statistics
        """
        raw = await asyncio.to_thread(self._query_log_volume_sync)
        stats = {
            "total_logs": raw["total_logs"],
            "last_hour": raw["last_hour"],
            "last_day": raw["last_day"],
            "errors_last_hour": raw["errors_last_hour"],
            "table_size_mb": raw["table_size_mb"],
        }

        # Check for anomalies
        if raw["last_hour"] > 10000:
            await logger.warning("High log volume detected", logs_last_hour=raw["last_hour"])

        if raw["errors_last_hour"] > 100:
            await logger.warning(
                "High error rate detected", errors_last_hour=raw["errors_last_hour"]
            )

        if (
            raw["table_size_bytes"] > 1024 * 1024 * 1024  # 1GB
            and time.monotonic() >= self._next_size_warning
        ):
            self._next_size_warning = time.monotonic() + SIZE_WARNING_INTERVAL_SECONDS
            await logger.warning("Large log table size", size_mb=stats["table_size_mb"])

        return stats


# Global instance
log_maintenance = LogMaintenance()


async def setup_log_maintenance(
    retention_days: int = DEFAULT_RETENTION_DAYS, cleanup_interval_hours: int = 24
) -> None:
    """
    Setup and start log maintenance tasks.

    Should be called during application startup.
    """
    global log_maintenance
    log_maintenance = LogMaintenance(
        retention_days=retention_days, cleanup_interval_hours=cleanup_interval_hours
    )
    await log_maintenance.start()


async def shutdown_log_maintenance() -> None:
    """
    Stop log maintenance tasks.

    Should be called during application shutdown.
    """
    if log_maintenance:
        await log_maintenance.stop()
