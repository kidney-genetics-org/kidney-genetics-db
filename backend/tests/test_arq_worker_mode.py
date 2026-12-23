"""USE_ARQ_WORKER=true end to end: real Redis, a real in-process ARQ worker, stubbed sources."""

import asyncio
import logging
import os
import subprocess
import sys
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from arq import Retry
from arq.connections import RedisSettings
from arq.constants import in_progress_key_prefix
from arq.worker import Worker, create_worker
from redis.asyncio import Redis
from sqlalchemy import text

from app.core import arq_client, arq_tasks, background_tasks, startup
from app.core.arq_worker import WorkerSettings
from app.core.background_tasks import BackgroundTaskManager
from app.core.cache_service import CacheEntry, get_cache_service
from app.core.config import settings
from app.core.exceptions import ResourceConflictError
from app.core.pipeline_orchestrator import PipelineOrchestrator, PipelineStage
from app.core.task_decorator import is_paused, managed_task
from app.models.progress import DataSourceProgress, SourceStatus


@pytest.fixture
async def arq_mode(monkeypatch, test_engine):
    """ARQ mode on a queue of this test's own; its progress rows are removed afterwards."""
    url = os.environ.get("REDIS_URL", settings.REDIS_URL)
    try:
        probe = Redis.from_url(url, socket_connect_timeout=1)
        await probe.ping()
        await probe.aclose()
    except Exception as e:
        pytest.skip(f"Redis not available: {type(e).__name__}")

    monkeypatch.setattr(settings, "USE_ARQ_WORKER", True)
    monkeypatch.setattr(settings, "REDIS_URL", url)
    monkeypatch.setattr(settings, "ARQ_QUEUE_NAME", f"test_{uuid.uuid4().hex}")
    monkeypatch.setattr(background_tasks, "ARQ_POLL_SECONDS", 0.05)
    monkeypatch.setattr(arq_client, "_arq_pool", None)
    monkeypatch.setattr(arq_client, "_arq_pool_lock", asyncio.Lock())
    table = DataSourceProgress.__table__
    with test_engine.begin() as conn:
        before = [dict(row) for row in conn.execute(table.select()).mappings()]
    yield
    await arq_client.close_arq_pool()
    with test_engine.begin() as conn:
        conn.execute(table.delete())
        if before:
            conn.execute(table.insert(), before)


def make_worker(**overrides) -> Worker:
    return create_worker(
        WorkerSettings,
        **{
            "queue_name": settings.ARQ_QUEUE_NAME,
            "redis_settings": RedisSettings.from_dsn(settings.REDIS_URL),
            "burst": True,
            "poll_delay": 0.02,
            "handle_signals": False,
            "on_startup": None,
            **overrides,
        },
    )


async def run_worker(**overrides) -> None:
    worker = make_worker(**overrides)
    async with asyncio.timeout(20):
        await worker.main()
        await worker.close()


def stub_source(monkeypatch, name: str, run) -> None:
    """Replace the source's work, keeping the progress and error handling around it."""

    @managed_task(name)
    async def task(self, db, tracker, resume=False, mode="smart"):
        tracker.start("Working")
        result = await run(resume=resume, mode=mode)
        tracker.complete("Done")
        return result

    monkeypatch.setattr(arq_tasks._WorkerTasks, f"_run_{name.lower()}", task)


def row(engine, name: str):
    with engine.connect() as conn:
        return (
            conn.execute(
                text("SELECT * FROM data_source_progress WHERE source_name = :n"), {"n": name}
            )
            .mappings()
            .one()
        )


async def until(condition) -> None:
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.02)


async def test_annotation_pipeline_runs_in_the_worker(arq_mode, monkeypatch, test_engine):
    run_update = AsyncMock(return_value={"sources_updated": 2, "genes_processed": 5, "errors": []})
    monkeypatch.setattr(
        "app.pipeline.annotation_pipeline.AnnotationPipeline",
        MagicMock(return_value=MagicMock(run_update=run_update)),
    )
    manager = BackgroundTaskManager()
    assert await manager.run_source("annotation_pipeline", resume=True, mode="full")
    await run_worker()

    run_update.assert_awaited_once()
    assert run_update.await_args.kwargs["resume"] is True
    assert run_update.await_args.kwargs["strategy"].value == "full"
    assert row(test_engine, "annotation_pipeline")["status"] == "completed"
    await manager.shutdown()


async def test_completion_starts_annotations_and_drops_web_caches(arq_mode, monkeypatch):
    async def work(resume, mode):
        return {"when": object()}  # not picklable as it is

    manager = BackgroundTaskManager()
    manager.orchestrator = orchestrator = PipelineOrchestrator(manager)
    monkeypatch.setattr(orchestrator, "_seed_and_annotate", annotate := AsyncMock())
    orchestrator._current_stage = PipelineStage.EVIDENCE
    # Only this process's side: the worker, in the same test process, uses its own reference
    monkeypatch.setattr(background_tasks, "event_bus", web_events := AsyncMock())

    for name in orchestrator.EVIDENCE_SOURCES:
        stub_source(monkeypatch, name, work)
        await manager.run_source(name)
    cache = get_cache_service()
    cache.memory_cache["stale"] = CacheEntry("stale", "test", None)
    await run_worker()
    await until(lambda: annotate.await_count)

    assert orchestrator.current_stage == PipelineStage.ANNOTATIONS
    assert orchestrator._completed_sources == set(orchestrator.EVIDENCE_SOURCES)
    assert "stale" not in cache.memory_cache
    published = [(c.args[0], c.args[1]["status"]) for c in web_events.publish.await_args_list]
    assert ("task_completed", "completed") in published
    assert not manager._followed_jobs
    await manager.shutdown()


async def test_timed_out_job_marks_the_source_failed(arq_mode, monkeypatch, test_engine):
    async def hang(resume, mode):
        await asyncio.sleep(60)

    stub_source(monkeypatch, "HPO", hang)
    monkeypatch.setattr(arq_tasks, "SINGLE_SOURCE_TIMEOUT", 0.2)
    manager = BackgroundTaskManager()
    manager.orchestrator = MagicMock(on_source_completed=AsyncMock(), shutdown=AsyncMock())
    await manager.run_source("HPO")
    await run_worker()
    await until(lambda: manager.orchestrator.on_source_completed.await_count)

    assert row(test_engine, "HPO")["status"] == "failed"
    assert "Timed out" in row(test_engine, "HPO")["error_message"]
    manager.orchestrator.on_source_completed.assert_awaited_once_with("HPO", success=False)
    await manager.shutdown()


async def test_transient_error_is_retried_before_it_counts(arq_mode, monkeypatch, test_engine):
    attempts = []

    async def flaky(resume, mode):
        attempts.append(resume)
        if len(attempts) == 1:
            raise RuntimeError("HTTP 429 from upstream")
        return {}

    stub_source(monkeypatch, "HPO", flaky)
    monkeypatch.setattr(arq_tasks, "Retry", lambda defer: Retry(defer=0.1))
    manager = BackgroundTaskManager()
    manager.orchestrator = MagicMock(on_source_completed=AsyncMock(), shutdown=AsyncMock())
    await manager.run_source("HPO")
    await run_worker()
    await until(lambda: manager.orchestrator.on_source_completed.await_count)

    assert attempts == [False, True]  # the retry continues at the checkpoint
    assert row(test_engine, "HPO")["status"] == "completed"
    manager.orchestrator.on_source_completed.assert_awaited_once_with("HPO", success=True)
    await manager.shutdown()


async def test_stopped_worker_leaves_the_job_for_the_next_one(arq_mode, monkeypatch, test_engine):
    started = asyncio.Event()
    runs = []

    async def work(resume, mode):
        runs.append(resume)
        started.set()
        if len(runs) == 1:
            await asyncio.sleep(60)
        return {}

    stub_source(monkeypatch, "HPO", work)
    manager = BackgroundTaskManager()
    job_id = await manager.run_source("HPO")

    worker = make_worker(burst=False)
    main = asyncio.create_task(worker.main())
    await asyncio.wait_for(started.wait(), 10)
    # The mark of a running job expires soon if its worker is killed, not after hours
    async with asyncio.timeout(10):  # a task beside the job sets it
        while True:
            ttl = await worker.pool.ttl(in_progress_key_prefix + job_id)
            if 0 < ttl <= arq_tasks.IN_PROGRESS_TTL_SECONDS:
                break
            await asyncio.sleep(0.02)
    with pytest.raises(ResourceConflictError):
        await manager.run_source("HPO")
    main.cancel()
    await worker.close()
    await asyncio.gather(main, return_exceptions=True)
    assert row(test_engine, "HPO")["status"] == "paused"
    assert row(test_engine, "HPO")["completed_at"] is not None

    await run_worker()
    assert runs == [False, True]
    assert row(test_engine, "HPO")["status"] == "completed"
    await manager.shutdown()


async def test_stopped_worker_leaves_a_paused_job_alone(arq_mode, monkeypatch, test_engine):
    """Paused by an admin just before the worker stops: only a resume may go on with it."""
    started = asyncio.Event()
    runs = []

    async def work(resume, mode):
        runs.append(resume)
        started.set()
        if len(runs) == 1:
            await asyncio.sleep(60)
        return {}

    stub_source(monkeypatch, "HPO", work)
    manager = BackgroundTaskManager()
    await manager.run_source("HPO")
    worker = make_worker(burst=False)
    main = asyncio.create_task(worker.main())
    await asyncio.wait_for(started.wait(), 10)
    with test_engine.begin() as conn:
        conn.execute(text("UPDATE data_source_progress SET status = 'paused'"))
    main.cancel()
    await worker.close()
    await asyncio.gather(main, return_exceptions=True)
    assert row(test_engine, "HPO")["completed_at"] is not None  # stopped, so a resume is allowed

    await run_worker()
    assert runs == [False]
    assert row(test_engine, "HPO")["status"] == "paused"
    await manager.run_source("HPO", resume=True)
    await run_worker()
    assert runs == [False, True]
    await manager.shutdown()


async def test_paused_source_is_not_reported_as_completed(arq_mode, monkeypatch, test_engine):
    results = [{"status": "paused"}, {"genes_found": 1}]

    @managed_task("HPO")
    async def task(self, db, tracker, resume=False, mode="smart"):
        tracker.start("Working")
        result = results.pop(0)
        tracker.pause() if is_paused(result) else tracker.complete()
        return result

    monkeypatch.setattr(arq_tasks._WorkerTasks, "_run_hpo", task)
    manager = BackgroundTaskManager()
    manager.orchestrator = MagicMock(on_source_completed=AsyncMock(), shutdown=AsyncMock())
    await manager.run_source("HPO")
    await run_worker()
    await until(lambda: not manager._followed_jobs and not manager._background)
    manager.orchestrator.on_source_completed.assert_not_awaited()
    assert row(test_engine, "HPO")["status"] == "paused"

    await manager.run_source("HPO", resume=True)
    await run_worker()
    await until(lambda: manager.orchestrator.on_source_completed.await_count)
    manager.orchestrator.on_source_completed.assert_awaited_once_with("HPO", success=True)
    assert row(test_engine, "HPO")["status"] == "completed"
    await manager.shutdown()


async def test_web_restart_picks_up_a_running_worker_job(arq_mode, monkeypatch, test_engine):
    old_web = BackgroundTaskManager()
    job_id = await old_web.run_source("HPO")
    await old_web.shutdown()

    new_web = BackgroundTaskManager()
    monkeypatch.setattr(background_tasks, "task_manager", new_web)
    monkeypatch.setattr(startup, "validate_dependencies", MagicMock())
    reset = MagicMock()
    monkeypatch.setattr(startup, "reset_stale_running_status", reset)
    startup.run_startup_tasks()
    reset.assert_called_once_with(running_in_worker={"HPO": job_id})
    assert new_web._followed_jobs == {job_id}

    new_web.orchestrator = MagicMock(on_source_completed=AsyncMock(), shutdown=AsyncMock())

    async def work(resume, mode):
        return {}

    stub_source(monkeypatch, "HPO", work)
    await run_worker()
    await until(lambda: new_web.orchestrator.on_source_completed.await_count)
    await new_web.shutdown()


async def test_lost_job_is_recorded_as_failed(arq_mode, monkeypatch, test_engine):
    manager = BackgroundTaskManager()
    manager.orchestrator = MagicMock(on_source_completed=AsyncMock(), shutdown=AsyncMock())
    with test_engine.begin() as conn:
        conn.execute(text("DELETE FROM data_source_progress WHERE source_name = 'HPO'"))
        conn.execute(
            text("INSERT INTO data_source_progress (source_name, status) VALUES ('HPO', 'running')")
        )
    manager.follow_arq_job("HPO", "no-such-job")
    await until(lambda: manager.orchestrator.on_source_completed.await_count)
    assert row(test_engine, "HPO")["status"] == SourceStatus.failed.value
    await manager.shutdown()


def test_startup_fails_fast_without_redis(monkeypatch):
    monkeypatch.setattr(settings, "USE_ARQ_WORKER", True)
    monkeypatch.setattr(settings, "REDIS_URL", "redis://:hunter2@127.0.0.1:1/0")
    monkeypatch.setattr(RedisSettings, "conn_retries", 0)
    with pytest.raises(RuntimeError, match=r"USE_ARQ_WORKER=true needs Redis.*127\.0\.0\.1:1") as e:
        startup.run_startup_tasks()
    assert "hunter2" not in str(e.value)


async def test_redis_password_is_not_logged(monkeypatch, caplog):
    monkeypatch.setattr(settings, "REDIS_URL", "redis://user:hunter2@redis.example:6379/3")
    monkeypatch.setattr(arq_client, "_arq_pool", None)
    monkeypatch.setattr(arq_client, "create_pool", AsyncMock(return_value=AsyncMock()))
    with caplog.at_level(logging.DEBUG):
        await arq_client.get_arq_pool()
        await arq_client.close_arq_pool()
    assert "redis.example" in caplog.text
    assert "hunter2" not in caplog.text


@pytest.mark.parametrize("operation", ["Paused by user", "Interrupted: worker stopped"])
async def test_rerun_after_a_killed_worker_respects_a_pause(
    arq_mode, monkeypatch, test_engine, operation
):
    """A killed worker records nothing; ARQ starts the job again."""
    work = AsyncMock(return_value={})
    stub_source(monkeypatch, "HPO", work)
    with test_engine.begin() as conn:
        conn.execute(text("DELETE FROM data_source_progress WHERE source_name = 'HPO'"))
        conn.execute(
            text(
                "INSERT INTO data_source_progress (source_name, status, current_operation)"
                " VALUES ('HPO', 'paused', :o)"
            ),
            {"o": operation},
        )
    ctx = {"job_id": "job", "job_try": 2, "redis": AsyncMock()}
    result = await arq_tasks.run_pipeline_task(ctx, "HPO")
    if operation == "Paused by user":
        work.assert_not_awaited()
        assert result == {"status": "paused"}
        assert row(test_engine, "HPO")["completed_at"] is not None
    else:
        work.assert_awaited_once_with(resume=True, mode="smart")


async def test_paused_job_that_times_out_stays_paused(arq_mode, monkeypatch, test_engine):
    async def work(resume, mode):
        with test_engine.begin() as conn:
            conn.execute(text("UPDATE data_source_progress SET status = 'paused'"))
        await asyncio.sleep(5)

    stub_source(monkeypatch, "HPO", work)
    monkeypatch.setattr(arq_tasks, "SINGLE_SOURCE_TIMEOUT", 0.3)
    ctx = {"job_id": "job", "job_try": 1, "redis": AsyncMock()}
    assert await arq_tasks.run_pipeline_task(ctx, "HPO") == {"status": "paused"}
    assert row(test_engine, "HPO")["status"] == "paused"


@pytest.mark.parametrize(("limit", "expected"), [("600", "600 600"), ("90000", "7200 90000")])
def test_no_job_may_run_longer_than_the_configured_timeout(limit, expected):
    code = "from app.core import arq_tasks as t; "
    code += "print(t.SINGLE_SOURCE_TIMEOUT, t.FULL_PIPELINE_TIMEOUT)"
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "ARQ_JOB_TIMEOUT": limit},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.splitlines()[-1] == expected
