"""Shutdown ends every background task and never blocks the event loop."""

import asyncio
import threading
import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core import background_tasks
from app.core.background_tasks import BackgroundTaskManager
from app.core.pipeline_orchestrator import PipelineOrchestrator, PipelineStage


async def test_busy_executor_does_not_block_the_loop(monkeypatch):
    monkeypatch.setattr(background_tasks, "SHUTDOWN_TIMEOUT_SECONDS", 0.5)
    manager = BackgroundTaskManager()
    release = threading.Event()
    manager.executor.submit(release.wait, 5)

    longest_stall, stop = 0.0, False

    async def heartbeat():
        nonlocal longest_stall
        while not stop:
            start = time.monotonic()
            await asyncio.sleep(0.01)
            longest_stall = max(longest_stall, time.monotonic() - start)

    beat = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.05)
    try:
        await manager.shutdown()
    finally:
        release.set()
    stop = True
    await beat
    assert longest_stall < 0.4


async def test_annotation_stage_is_cancelled_and_not_started_again(monkeypatch):
    manager = BackgroundTaskManager()
    manager.orchestrator = orchestrator = PipelineOrchestrator(manager)
    cancelled = asyncio.Event()

    async def seed_and_annotate():
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(orchestrator, "_seed_and_annotate", seed_and_annotate)
    orchestrator._current_stage = PipelineStage.EVIDENCE
    for name in orchestrator.EVIDENCE_SOURCES:
        await orchestrator.on_source_completed(name)
    await asyncio.sleep(0)

    await manager.shutdown()
    assert cancelled.is_set()


async def test_cancelling_the_last_source_at_shutdown_does_not_start_annotations(monkeypatch):
    manager = BackgroundTaskManager()
    manager.orchestrator = orchestrator = PipelineOrchestrator(manager)
    monkeypatch.setattr(orchestrator, "_seed_and_annotate", annotate := AsyncMock())
    monkeypatch.setattr(
        BackgroundTaskManager, "_run_hpo", lambda self, resume, mode: asyncio.sleep(60)
    )
    orchestrator._current_stage = PipelineStage.EVIDENCE
    await manager.run_source("HPO")
    orchestrator._completed_sources = set(orchestrator.EVIDENCE_SOURCES) - {"HPO"}

    await manager.shutdown()
    await asyncio.sleep(0.05)
    annotate.assert_not_awaited()


@pytest.mark.parametrize("error", [None, RuntimeError("no Redis")])
async def test_auto_start_failure_does_not_stall_the_pipeline(monkeypatch, error):
    manager = BackgroundTaskManager()
    manager.orchestrator = MagicMock(on_source_completed=AsyncMock(), shutdown=AsyncMock())
    monkeypatch.setattr(manager, "run_source", AsyncMock(side_effect=error))
    await manager._auto_start("HPO", resume=False, mode="smart")
    await asyncio.sleep(0)
    assert manager.orchestrator.on_source_completed.await_count == (1 if error else 0)
    await manager.shutdown()


async def test_paused_full_run_resumes_in_full_mode(monkeypatch):
    """A PubTator full run continued in smart mode would lose its run_started_at."""
    from app.models.progress import SourceStatus

    def progress(name, status, **metadata):
        return MagicMock(
            source_name=name, status=status, progress_metadata={"auto_update": True, **metadata}
        )

    rows = [
        progress("PubTator", SourceStatus.paused, mode="full", last_page=7),
        progress("HPO", SourceStatus.failed),
        progress("GenCC", SourceStatus.completed),
    ]
    db = MagicMock()
    db.query.return_value.all.return_value = rows
    monkeypatch.setattr(background_tasks, "get_db", lambda: iter([db]))

    manager = BackgroundTaskManager()
    monkeypatch.setattr(manager, "run_source", run_source := AsyncMock())
    await manager.start_auto_updates()
    await asyncio.sleep(0.01)
    started = {c.args[0]: c.kwargs for c in run_source.await_args_list}
    assert started == {
        "PubTator": {"resume": True, "mode": "full"},
        "HPO": {"resume": False, "mode": "smart"},
    }
    await manager.shutdown()
