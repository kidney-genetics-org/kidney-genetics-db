"""
ARQ client for enqueueing background pipeline jobs and following them from the web process.

This module provides functions to enqueue pipeline tasks to the ARQ worker,
allowing long-running pipelines to run independently of the web server.
"""

import asyncio
from typing import NamedTuple

from arq import ArqRedis, create_pool
from arq.connections import RedisSettings
from arq.constants import health_check_key_suffix
from arq.jobs import Job, JobResult, JobStatus
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.logging import get_logger
from app.core.task_decorator import is_paused

logger = get_logger(__name__)

# Global pool instance (lazy initialized)
_arq_pool: ArqRedis | None = None
_arq_pool_lock = asyncio.Lock()


class JobOutcome(NamedTuple):
    """How a finished job ended."""

    success: bool
    error: str | None = None
    paused: bool = False


async def get_arq_pool() -> ArqRedis:
    """
    Get or create the ARQ Redis connection pool.

    Thread-safe: uses asyncio.Lock to prevent duplicate pool creation.
    """
    global _arq_pool
    if _arq_pool is None:
        async with _arq_pool_lock:
            if _arq_pool is None:
                redis = RedisSettings.from_dsn(settings.REDIS_URL)
                # Never log REDIS_URL itself: it can carry the password
                logger.sync_info(
                    "Creating ARQ Redis connection pool",
                    host=redis.host,
                    port=redis.port,
                    database=redis.database,
                )
                _arq_pool = await create_pool(redis)
    return _arq_pool


async def close_arq_pool() -> None:
    """Close the ARQ connection pool."""
    global _arq_pool
    if _arq_pool is not None:
        pool, _arq_pool = _arq_pool, None
        await pool.aclose()
        logger.sync_info("ARQ Redis connection pool closed")


async def enqueue_pipeline_job(
    source_name: str,
    mode: str = "smart",
    resume: bool = False,
) -> str:
    """
    Enqueue a pipeline job to run in the ARQ worker.

    Args:
        source_name: Name of the data source (e.g., "PubTator") or "annotation_pipeline"
        mode: Update mode - "smart" (incremental) or "full" (complete refresh)
        resume: Whether to resume from previous checkpoint

    Returns:
        Job ID that can be used to track the job status
    """
    pool = await get_arq_pool()

    job = await pool.enqueue_job(
        # Same task, longer timeout
        "run_annotation_pipeline_task"
        if source_name == "annotation_pipeline"
        else "run_pipeline_task",
        source_name=source_name,
        mode=mode,
        resume=resume,
        _queue_name=settings.ARQ_QUEUE_NAME,
    )

    if job is None:
        raise RuntimeError(f"Failed to enqueue job for {source_name}")

    logger.sync_info(
        "Enqueued pipeline job",
        source_name=source_name,
        mode=mode,
        resume=resume,
        job_id=job.job_id,
    )

    return str(job.job_id)


async def get_active_jobs(pool: ArqRedis | None = None) -> dict[str, str]:
    """
    Get the queued, deferred and running jobs.

    Returns:
        Job ID per source name
    """
    pool = pool or await get_arq_pool()
    active: dict[str, str] = {}
    # ARQ keeps a job in the queue until it has finished. Not pool.queued_jobs(): it raises
    # when a job finishes or expires between its two reads.
    for raw_id in await pool.zrange(settings.ARQ_QUEUE_NAME, 0, -1):
        job_id = raw_id.decode()
        info = await Job(job_id, pool, _queue_name=settings.ARQ_QUEUE_NAME).info()
        if info and "source_name" in info.kwargs and not isinstance(info, JobResult):
            active[info.kwargs["source_name"]] = job_id
    return active


async def get_job_outcome(job_id: str) -> JobOutcome | None:
    """
    Get how a job ended.

    Args:
        job_id: The job ID returned from enqueue_pipeline_job

    Returns:
        The outcome, or None while the job is still queued, waiting for a retry or running
    """
    job = Job(job_id, await get_arq_pool(), _queue_name=settings.ARQ_QUEUE_NAME)

    def outcome(result: JobResult) -> JobOutcome:
        if not result.success:
            return JobOutcome(False, str(result.result))
        return JobOutcome(True, paused=is_paused(result.result))

    if result := await job.result_info():
        return outcome(result)
    if await job.status() != JobStatus.not_found:
        return None
    if result := await job.result_info():  # finished between the two reads
        return outcome(result)
    return JobOutcome(False, "The job disappeared from the queue")


async def check_arq_connection() -> dict[str, str]:
    """
    Check at startup that ARQ mode can work; uses its own connection, not the shared pool.

    Returns:
        The active jobs, see get_active_jobs

    Raises:
        RuntimeError: If Redis cannot be reached
    """
    redis = RedisSettings.from_dsn(settings.REDIS_URL)
    try:
        pool = await create_pool(redis)
    except (RedisError, OSError, asyncio.TimeoutError) as e:
        raise RuntimeError(
            f"USE_ARQ_WORKER=true needs Redis, but {redis.host}:{redis.port} (REDIS_URL) cannot be "
            f"used: {type(e).__name__}. Start Redis or set USE_ARQ_WORKER=false."
        ) from None  # the cause's message may quote connection details
    try:
        if not await pool.exists(settings.ARQ_QUEUE_NAME + health_check_key_suffix):
            logger.sync_warning(
                "USE_ARQ_WORKER=true but no ARQ worker is running; "
                "updates wait in the queue until one starts",
                queue_name=settings.ARQ_QUEUE_NAME,
            )
        return await get_active_jobs(pool)
    finally:
        await pool.aclose()
