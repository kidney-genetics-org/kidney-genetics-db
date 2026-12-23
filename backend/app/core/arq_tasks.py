"""
ARQ task definitions for background pipeline jobs.

These tasks run in a separate worker process, isolated from the web server.
They run the same task methods as the in-process mode (TaskMixin), so progress, scores
and errors are recorded the same way. The web process follows the job through Redis
(BackgroundTaskManager.follow_arq_job).

See: https://arq-docs.helpmanual.io/ for ARQ documentation.
"""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime, timezone
from typing import Any

from arq import Retry
from arq.constants import in_progress_key_prefix

from app.core.config import settings
from app.core.database import get_db_context
from app.core.logging import get_logger
from app.core.task_decorator import TaskMixin, task_method_name
from app.models.progress import INTERRUPTED, DataSourceProgress, SourceStatus

logger = get_logger(__name__)

# Per-job timeouts (in seconds); no job may run longer than ARQ_JOB_TIMEOUT
FULL_PIPELINE_TIMEOUT = settings.ARQ_JOB_TIMEOUT  # the full annotation pipeline
SINGLE_SOURCE_TIMEOUT = min(7200, FULL_PIPELINE_TIMEOUT)  # 2 hours for one source

MAX_TRIES = 3

# ARQ marks a running job for the whole job timeout, so a killed worker would block it for
# hours. Keep that mark short-lived and refresh it instead. It has to outlive the annotation
# pipeline's own stale-lock limit (5 min + 1 min heartbeat), or the rerun meets a live lock.
IN_PROGRESS_TTL_SECONDS = 420
IN_PROGRESS_REFRESH_SECONDS = 60


class _WorkerTasks(TaskMixin):
    """The background task methods, hosted in the worker process."""

    def __init__(self) -> None:
        self.executor = ThreadPoolExecutor(max_workers=2)


_tasks = _WorkerTasks()


async def _keep_in_progress(ctx: dict[str, Any]) -> None:
    """Refresh the job's in-progress mark for as long as this worker is alive."""
    key = in_progress_key_prefix + ctx["job_id"]
    while True:
        try:
            await ctx["redis"].psetex(key, IN_PROGRESS_TTL_SECONDS * 1000, b"1")
        except Exception as e:
            logger.sync_warning("Could not refresh the job's in-progress mark", error=str(e))
        await asyncio.sleep(IN_PROGRESS_REFRESH_SECONDS)


def _stopped_by_admin(source_name: str) -> bool:
    """True if an admin paused the run, which is then recorded as stopped, so it can be resumed."""
    with get_db_context() as db:
        progress = db.query(DataSourceProgress).filter_by(source_name=source_name).first()
        if progress is None or not progress.paused_by_admin:
            return False
        progress.completed_at = progress.completed_at or datetime.now(timezone.utc)
        return True


def _end_run(source_name: str, status: SourceStatus, message: str) -> bool:
    """Record a run that was cut short; its own tracker never got to it.

    True if an admin had paused it: then it stays paused.
    """
    if _stopped_by_admin(source_name):
        return True
    with get_db_context() as db:
        progress = db.query(DataSourceProgress).filter_by(source_name=source_name).first()
        if progress and progress.status == SourceStatus.running:
            progress.status = status
            progress.current_operation = message
            progress.error_message = message if status == SourceStatus.failed else None
            progress.completed_at = datetime.now(timezone.utc)
            progress.estimated_completion = None
    return False


def _is_transient(error: Exception) -> bool:
    """Rate limits and timeouts are worth another try."""
    message = f"{type(error).__name__}: {error}".lower()
    return any(hint in message for hint in ("429", "rate limit", "timeout"))


async def _run(
    ctx: dict[str, Any],
    source_name: str,
    mode: str,
    resume: bool,
    timeout: float,
    retry_delay: float,
) -> Any:
    """Run a task method; every way it can end leaves the progress row truthful."""
    task = getattr(_tasks, task_method_name(source_name), None)
    if task is None:
        raise ValueError(f"No background task for source {source_name!r}")

    if ctx.get("job_try", 1) > 1:
        # A rerun continues the interrupted try instead of repeating it, unless an admin paused
        # that one and its worker was killed
        if _stopped_by_admin(source_name):
            return {"status": "paused"}
        resume = True

    keep_alive = asyncio.create_task(_keep_in_progress(ctx))
    limit = asyncio.timeout(timeout)
    try:
        async with limit:
            result = await task(resume=resume, mode=mode)
        # ARQ pickles the result for the web process; keep it to plain data
        return json.loads(json.dumps(result, default=str))
    except asyncio.CancelledError:
        # The worker is stopping; ARQ keeps the job and runs it again, unless an admin paused it
        if _end_run(
            source_name,
            SourceStatus.paused,
            f"{INTERRUPTED}: worker stopped, the job will run again",
        ):
            return {"status": "paused"}
        raise
    except Exception as e:
        if limit.expired():
            message = f"Timed out after {timeout / 3600:g} h"
            if _end_run(source_name, SourceStatus.failed, message):
                return {"status": "paused"}
            raise RuntimeError(f"{source_name}: {message}") from None
        if _is_transient(e) and ctx.get("job_try", 1) < MAX_TRIES:
            logger.sync_warning(
                "Transient error, the job will be retried", source_name=source_name, error=str(e)
            )
            raise Retry(defer=retry_delay) from None
        # A plain exception: ARQ pickles it, which e.g. httpx errors do not survive
        raise RuntimeError(f"{type(e).__name__}: {e}") from None
    finally:
        keep_alive.cancel()
        with suppress(asyncio.CancelledError):
            await keep_alive


async def run_pipeline_task(
    ctx: dict[str, Any],
    source_name: str,
    mode: str = "smart",
    resume: bool = False,
) -> Any:
    """
    ARQ task that runs a single pipeline source.

    Args:
        ctx: ARQ context (contains worker state)
        source_name: Name of the data source
        mode: Update mode - "smart" or "full"
        resume: Whether to resume from checkpoint

    Returns:
        Result dictionary with update statistics
    """
    return await _run(ctx, source_name, mode, resume, SINGLE_SOURCE_TIMEOUT, retry_delay=60)


async def run_annotation_pipeline_task(
    ctx: dict[str, Any],
    source_name: str = "annotation_pipeline",
    mode: str = "smart",
    resume: bool = False,
) -> Any:
    """
    ARQ task that runs the full annotation pipeline: same as above with a longer timeout.
    """
    return await _run(ctx, source_name, mode, resume, FULL_PIPELINE_TIMEOUT, retry_delay=120)
