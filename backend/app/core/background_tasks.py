"""
Background task manager for concurrent data source updates with unified architecture.

Supports two modes:
1. In-process tasks (asyncio.Task) - default, runs in web server process
2. ARQ worker tasks - runs in separate process, immune to web server restarts

Set USE_ARQ_WORKER=true in environment to use ARQ mode.
"""

import asyncio
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from app.core.config import settings
from app.core.database import get_db, get_db_context
from app.core.events import event_bus
from app.core.exceptions import ResourceConflictError
from app.core.logging import get_database_logger, get_logger
from app.core.progress_tracker import progress_event_type
from app.core.task_decorator import TaskMixin, is_paused, task_method_name
from app.models.progress import DataSourceProgress, SourceStatus

if TYPE_CHECKING:
    from app.core.pipeline_orchestrator import PipelineOrchestrator

logger = get_logger(__name__)

ARQ_POLL_SECONDS = 2.0
# For the whole of shutdown(): with uvicorn's 30 s drain it has to fit the 40 s that
# docker-compose allows before SIGKILL. The last part is kept for writing queued logs.
SHUTDOWN_TIMEOUT_SECONDS = 8.0
LOG_FLUSH_SECONDS = 2.0


def _progress_snapshot(source_name: str) -> dict[str, Any] | None:
    """The source's progress row as sent to WebSocket clients."""
    with get_db_context() as db:
        progress = db.query(DataSourceProgress).filter_by(source_name=source_name).first()
        return progress.to_dict() if progress else None


def _record_job_failure(source_name: str, error: str) -> None:
    """Mark a source failed whose worker job ended without recording that itself."""
    with get_db_context() as db:
        progress = db.query(DataSourceProgress).filter_by(source_name=source_name).first()
        if progress and progress.status != SourceStatus.failed:
            progress.status = SourceStatus.failed
            progress.error_message = error
            progress.current_operation = f"Failed: {error[:100]}"
            progress.completed_at = datetime.now(timezone.utc)
            progress.estimated_completion = None


def _drop_in_process_caches() -> None:
    """Forget cached data that a worker job made stale; the worker cleared only the shared layer."""
    from app.core.cache_service import get_cache_service
    from app.services.network_analysis_service import network_service

    network_service.clear_cache()
    cache = get_cache_service()
    with cache._memory_lock:
        cache.memory_cache.clear()


class BackgroundTaskManager(TaskMixin):
    """Manages background tasks for all data sources"""

    def __init__(self) -> None:
        self.running_tasks: dict[str, asyncio.Task[Any]] = {}
        self.executor = ThreadPoolExecutor(max_workers=4)
        self.orchestrator: PipelineOrchestrator | None = None
        self._shutdown = False
        # Helper tasks (auto-start, orchestrator notices, ARQ followers): the loop itself keeps
        # only weak references
        self._background: set[asyncio.Task[Any]] = set()
        self._followed_jobs: set[str] = set()
        self._arq_enqueue_lock = asyncio.Lock()

    def set_broadcast_callback(self, callback: Callable[..., Any]) -> None:
        """Unused: progress reaches WebSocket clients through the event bus."""

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> None:
        """Run a helper coroutine in the background until shutdown."""
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _notify_orchestrator(self, source_name: str, success: bool) -> None:
        """Report a finished source; not during shutdown, which must not start annotations."""
        if self.orchestrator is not None and not self._shutdown:
            self._spawn(self.orchestrator.on_source_completed(source_name, success=success))

    async def start_auto_updates(self) -> None:
        """Start automatic updates for all sources marked with auto_update=true"""
        logger.sync_info("Starting automatic data source updates...")

        db = next(get_db())
        try:
            # Get all sources with auto_update enabled
            all_progress = db.query(DataSourceProgress).all()

            for progress in all_progress:
                metadata = progress.progress_metadata or {}
                if metadata.get("auto_update", False) and progress.status in (
                    SourceStatus.idle,
                    SourceStatus.failed,
                    SourceStatus.paused,
                ):
                    resume = progress.status == SourceStatus.paused
                    # A checkpoint names the mode of the run it belongs to (PubTator)
                    mode = metadata.get("mode") or "smart"
                    logger.sync_info(
                        "Resuming paused update for source"
                        if resume
                        else "Starting auto-update for source",
                        source_name=progress.source_name,
                        mode=mode,
                    )
                    self._spawn(self._auto_start(progress.source_name, resume, mode))
        finally:
            db.close()

    async def _auto_start(self, source_name: str, resume: bool, mode: str) -> None:
        """Start one source; a source that cannot start must not stall the pipeline."""
        try:
            await self.run_source(source_name, resume=resume, mode=mode)
        except ResourceConflictError:
            pass  # already running; that run reports its own completion
        except Exception as e:
            logger.sync_error("Could not start source", source_name=source_name, error=e)
            self._notify_orchestrator(source_name, success=False)

    async def run_source(
        self, source_name: str, resume: bool = False, mode: str = "smart"
    ) -> str | None:
        """
        Run update for a specific data source.

        Uses ARQ worker if USE_ARQ_WORKER is enabled, otherwise runs in-process.

        Args:
            source_name: Name of the data source
            resume: Whether to resume from previous position
            mode: Update mode - "smart" (incremental) or "full" (complete refresh)

        Returns:
            Job ID if using ARQ, None if using in-process task
        """
        logger.sync_info(
            "Task manager run_source() called",
            source_name=source_name,
            resume=resume,
            mode=mode,
            use_arq=settings.USE_ARQ_WORKER,
            running_tasks=list(self.running_tasks.keys()),
        )

        # Use ARQ worker if enabled
        if settings.USE_ARQ_WORKER:
            return await self._run_source_arq(source_name, resume, mode)

        # Otherwise use in-process task
        await self._run_source_in_process(source_name, resume, mode)
        return None

    async def _run_source_arq(
        self, source_name: str, resume: bool = False, mode: str = "smart"
    ) -> str | None:
        """
        Enqueue source update to ARQ worker.

        Args:
            source_name: Name of the data source
            resume: Whether to resume from previous position
            mode: Update mode

        Returns:
            Job ID from ARQ, None if there is no task for the source
        """
        from app.core.arq_client import enqueue_pipeline_job, get_active_jobs

        method_name = task_method_name(source_name)
        if not hasattr(self, method_name):
            logger.sync_error(
                "No task method found for source", source_name=source_name, method_name=method_name
            )
            return None

        # The check and the enqueue belong together, or two triggers enqueue two jobs
        async with self._arq_enqueue_lock:
            active_job_id = (await get_active_jobs()).get(source_name)
            job_id = active_job_id or await enqueue_pipeline_job(source_name, mode, resume)
            self.follow_arq_job(source_name, job_id)

        if active_job_id:
            logger.sync_warning(
                "Source is already queued or running in ARQ",
                source_name=source_name,
                job_id=job_id,
            )
            raise ResourceConflictError("Data source", f"{source_name} is already running")

        if self.orchestrator is not None:
            self.orchestrator.on_source_started(source_name)
        return job_id

    def follow_arq_job(self, source_name: str, job_id: str) -> None:
        """Do in this process what a worker job needs here; a no-op when already followed."""
        if job_id not in self._followed_jobs:
            self._followed_jobs.add(job_id)
            self._spawn(self._follow_arq_job(source_name, job_id))

    async def _follow_arq_job(self, source_name: str, job_id: str) -> None:
        """
        Follow a worker job to its end.

        Forwards its progress to the WebSocket clients. When it has ended (after all
        retries), drops the in-process caches and tells the pipeline orchestrator.
        """
        from app.core.arq_client import get_job_outcome

        sent: dict[str, Any] | None = None
        reachable = True

        async def send_progress() -> None:
            nonlocal sent
            progress = await asyncio.to_thread(_progress_snapshot, source_name)
            if progress and progress != sent:
                sent = progress
                await event_bus.publish(progress_event_type(progress["status"]), progress)

        try:
            sent = await asyncio.to_thread(_progress_snapshot, source_name)
        except Exception as e:
            logger.sync_warning("Cannot read job progress", source_name=source_name, error=str(e))

        while True:
            await asyncio.sleep(ARQ_POLL_SECONDS)
            try:
                # The outcome first: progress read after it is the final one
                outcome = await get_job_outcome(job_id)
                if outcome and not outcome.success:
                    await asyncio.to_thread(
                        _record_job_failure, source_name, outcome.error or "Worker job failed"
                    )
                await send_progress()
                reachable = True
            except Exception as e:  # Redis or database away: the job may well be alive
                if reachable:
                    logger.sync_warning(
                        "Cannot follow worker job, will keep trying",
                        source_name=source_name,
                        job_id=job_id,
                        error=str(e),
                    )
                reachable = False
                continue
            if outcome:
                break

        self._followed_jobs.discard(job_id)
        logger.sync_info(
            "Worker job ended", source_name=source_name, job_id=job_id, **outcome._asdict()
        )
        try:
            await asyncio.to_thread(_drop_in_process_caches)
        finally:
            if not outcome.paused:  # a paused source is neither done nor failed
                self._notify_orchestrator(source_name, success=outcome.success)

    async def _run_source_in_process(
        self, source_name: str, resume: bool = False, mode: str = "smart"
    ) -> None:
        """
        Run source update as in-process asyncio task (legacy mode).

        Args:
            source_name: Name of the data source
            resume: Whether to resume from previous position
            mode: Update mode
        """
        # Check if already running
        if source_name in self.running_tasks and not self.running_tasks[source_name].done():
            logger.sync_warning(
                "Source is already running",
                source_name=source_name,
                task=str(self.running_tasks[source_name]),
            )
            raise ResourceConflictError("Data source", f"{source_name} is already running")

        # Dynamic task dispatch
        method_name = task_method_name(source_name)
        logger.sync_info(
            "Looking for task method",
            method_name=method_name,
            source_name=source_name,
            available_methods=[m for m in dir(self) if m.startswith("_run_")],
        )

        try:
            task_method = getattr(self, method_name, None)
            logger.sync_debug("Task method lookup result", task_method=str(task_method))
        except Exception as e:
            logger.sync_error("Exception in task method lookup", error=e, source_name=source_name)
            return

        if not task_method:
            logger.sync_error(
                "No task method found for source", source_name=source_name, method_name=method_name
            )
            return

        logger.sync_debug(
            "Found task method", task_method=str(task_method), is_callable=callable(task_method)
        )

        try:
            logger.sync_info("Creating asyncio task", source_name=source_name)
            # Pass mode parameter to all sources uniformly
            task = asyncio.create_task(task_method(resume=resume, mode=mode))
            logger.sync_debug("Created task", task=str(task))

            self.running_tasks[source_name] = task
            logger.sync_info(
                "Stored task for source",
                source_name=source_name,
                total_running=len(self.running_tasks),
            )

            # Add task completion callback with orchestrator notification
            def _on_task_done(
                t: asyncio.Task[Any],
                _source: str = source_name,
            ) -> None:
                if t.cancelled():
                    logger.sync_warning(
                        "Task cancelled",
                        source_name=_source,
                    )
                    self._notify_orchestrator(_source, success=False)
                    return

                exc = t.exception()
                if exc is None and is_paused(t.result()):
                    # Neither done nor failed: the pipeline waits until it has been resumed
                    logger.sync_info("Task paused", source_name=_source)
                    return

                success = exc is None
                logger.sync_info(
                    "Task completed",
                    source_name=_source,
                    done=t.done(),
                    success=success,
                    exception=str(exc) if exc else None,
                )
                self._notify_orchestrator(_source, success=success)

            task.add_done_callback(_on_task_done)
            if self.orchestrator is not None:
                self.orchestrator.on_source_started(source_name)

        except Exception as e:
            logger.sync_error("Exception creating/storing task", error=e, source_name=source_name)
            import traceback

            logger.sync_error(
                "Full traceback for task creation failure",
                traceback=traceback.format_exc(),
                source_name=source_name,
            )
            raise

    async def shutdown(self) -> None:
        """Stop all tasks within SHUTDOWN_TIMEOUT_SECONDS, without blocking the event loop"""
        logger.sync_info("Shutting down background tasks...")
        self._shutdown = True
        loop = asyncio.get_running_loop()
        end = loop.time() + SHUTDOWN_TIMEOUT_SECONDS

        def time_left() -> float:
            return max(end - LOG_FLUSH_SECONDS - loop.time(), 0.0)

        # Cancel everything first, so that all of it stops during the same wait
        tasks = {*self.running_tasks.values(), *self._background}
        for task in tasks:
            task.cancel()
        if self.orchestrator is not None:
            await self.orchestrator.shutdown(timeout=time_left())
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=time_left())
            if pending:
                logger.sync_warning("Tasks did not stop in time", count=len(pending))

        # A running aggregation cannot be interrupted; wait for it off the loop, not forever
        # (the interpreter still joins the thread at exit)
        try:
            await asyncio.wait_for(
                asyncio.to_thread(self.executor.shutdown, cancel_futures=True),
                timeout=max(time_left(), 0.1),
            )
        except TimeoutError:
            logger.sync_warning("Executor work still running at shutdown")

        if settings.USE_ARQ_WORKER:
            from app.core.arq_client import close_arq_pool

            await close_arq_pool()

        logger.sync_info("Background tasks shutdown complete")
        # uvicorn re-raises SIGTERM after this, which skips the atexit flush
        await asyncio.to_thread(get_database_logger().flush, max(end - loop.time(), 0.1))


# Global task manager instance
task_manager = BackgroundTaskManager()
