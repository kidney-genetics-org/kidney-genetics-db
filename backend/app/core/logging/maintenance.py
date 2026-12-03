"""
Automated maintenance tasks for the logging system.

Provides scheduled tasks for log cleanup and monitoring.
"""

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text

from app.core.logging import get_logger

logger = get_logger(__name__)


class LogMaintenance:
    """Handles automated log maintenance tasks."""

    def __init__(
        self,
        retention_days: int = 30,
        cleanup_interval_hours: int = 24,
    ):
        """
        Initialize log maintenance configuration.

        Args:
            retention_days: Number of days to retain logs
            cleanup_interval_hours: Hours between cleanup runs
        """
        self.retention_days = retention_days
        self.cleanup_interval_hours = cleanup_interval_hours
        self._cleanup_task: asyncio.Task[None] | None = None
        self._monitor_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start automated maintenance tasks."""
        await logger.info(
            "Starting log maintenance",
            retention_days=self.retention_days,
            cleanup_interval_hours=self.cleanup_interval_hours,
        )

        # Start cleanup task
        self._cleanup_task = asyncio.create_task(self._cleanup_loop())

        # Start monitoring task
        self._monitor_task = asyncio.create_task(self._monitor_loop())

    async def stop(self) -> None:
        """Stop automated maintenance tasks."""
        if self._cleanup_task:
            self._cleanup_task.cancel()

        if self._monitor_task:
            self._monitor_task.cancel()

        await logger.info("Log maintenance stopped")

    async def _cleanup_loop(self) -> None:
        """Background loop for periodic log cleanup."""
        while True:
            try:
                await asyncio.sleep(self.cleanup_interval_hours * 3600)
                await self.cleanup_old_logs()
            except asyncio.CancelledError:
                break
            except Exception as e:
                await logger.error("Cleanup loop error", error=e)

    async def _monitor_loop(self) -> None:
        """Background loop for monitoring log volume."""
        while True:
            try:
                await asyncio.sleep(3600)  # Check every hour
                await self.monitor_log_volume()
            except asyncio.CancelledError:
                break
            except Exception as e:
                await logger.error("Monitor loop error", error=e)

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
                if setting is not None:
                    retention_days = int(setting.value)
                else:
                    retention_days = self.retention_days
            except Exception:
                retention_days = self.retention_days

            cutoff_time = datetime.now(timezone.utc) - timedelta(days=retention_days)

            # Count logs to be deleted
            count_query = "SELECT COUNT(*) FROM system_logs WHERE timestamp < :cutoff"
            count_result = db.execute(text(count_query), {"cutoff": cutoff_time}).scalar() or 0

            total_deleted = 0
            if count_result > 0:
                # Delete old logs in batches to avoid locking
                batch_size = 1000

                while True:
                    delete_query = """
                        DELETE FROM system_logs
                        WHERE id IN (
                            SELECT id FROM system_logs
                            WHERE timestamp < :cutoff
                            LIMIT :batch_size
                        )
                    """

                    result = db.execute(
                        text(delete_query), {"cutoff": cutoff_time, "batch_size": batch_size}
                    )

                    deleted = result.rowcount or 0
                    total_deleted += deleted
                    db.commit()

                    if deleted < batch_size:
                        break

                    time.sleep(0.1)  # Brief pause between batches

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

        if raw["table_size_bytes"] > 1024 * 1024 * 1024:  # 1GB
            await logger.warning("Large log table size", size_mb=stats["table_size_mb"])

        return stats


# Global instance
log_maintenance = LogMaintenance()


async def setup_log_maintenance(retention_days: int = 30, cleanup_interval_hours: int = 24) -> None:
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
