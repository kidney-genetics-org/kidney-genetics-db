"""#295: a completed checkpoint must not leak into the next fresh update."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core import startup
from app.core.pipeline_orchestrator import PipelineOrchestrator
from app.models.progress import DataSourceProgress, SourceStatus
from app.pipeline.annotation_pipeline import AnnotationPipeline, UpdateStrategy

CHECKPOINT = {
    "sources_remaining": ["gnomad"],
    "sources_completed": ["hgnc"],
    "gene_ids": [11, 12],
    "strategy": "full",
}


def _progress(db_session, status: SourceStatus, metadata: dict) -> DataSourceProgress:
    row = db_session.query(DataSourceProgress).filter_by(source_name="annotation_pipeline").first()
    if row is None:
        row = DataSourceProgress(source_name="annotation_pipeline")
        db_session.add(row)
    row.status = status
    row.progress_metadata = dict(metadata)
    # A stopped run: the pipeline's paused exit and the startup reset both stamp completed_at
    row.completed_at = datetime.now(timezone.utc)
    db_session.flush()
    return row


async def _run(db_session, *, genes: list | None = None, resume: bool = False):
    """Run the pipeline with I/O stubbed; return what it decided to update."""
    pipeline = AnnotationPipeline(db_session)
    sources_spy = AsyncMock(
        side_effect=lambda requested, force: list(requested or ["hgnc", "gnomad", "gtex"])
    )
    genes_spy = AsyncMock(return_value=genes or [])
    with (
        patch.object(pipeline, "_get_sources_to_update", sources_spy),
        patch.object(pipeline, "_get_genes_to_update", genes_spy),
        patch.object(pipeline, "_update_source_with_session", AsyncMock(return_value={})),
        patch.object(pipeline, "_update_sources_parallel", AsyncMock(return_value={})),
        patch.object(pipeline, "_refresh_materialized_view", AsyncMock(return_value=True)),
        patch("app.core.progress_tracker.ProgressTracker._commit_and_broadcast"),
    ):
        await pipeline.run_update(strategy=UpdateStrategy.FULL, resume=resume)
    return sources_spy.await_args.args[0], genes_spy.await_args.args[1]


@pytest.mark.asyncio
async def test_completed_checkpoint_is_ignored_by_fresh_update(db_session):
    _progress(db_session, SourceStatus.completed, CHECKPOINT)

    requested_sources, requested_genes = await _run(db_session)

    assert requested_sources is None  # all sources, including HGNC and newly enabled ones
    assert requested_genes is None


@pytest.mark.asyncio
async def test_paused_checkpoint_still_resumes_remaining_work(db_session):
    _progress(db_session, SourceStatus.paused, CHECKPOINT)

    requested_sources, requested_genes = await _run(db_session, resume=True)

    assert requested_sources == ["gnomad"]
    assert requested_genes == [11, 12]  # saved key "gene_ids" is the one restored


@pytest.mark.asyncio
async def test_successful_run_clears_consumed_checkpoint(db_session):
    row = _progress(db_session, SourceStatus.paused, CHECKPOINT)

    await _run(db_session, genes=[MagicMock(id=11), MagicMock(id=12)], resume=True)

    assert row.status == SourceStatus.completed
    assert not row.progress_metadata


@pytest.mark.asyncio
async def test_interrupted_fresh_update_does_not_resume_an_older_run(db_session):
    """Stopped during its first source, the new run goes on with its own work."""
    row = _progress(db_session, SourceStatus.paused, CHECKPOINT)
    pipeline = AnnotationPipeline(db_session)
    stopped = AsyncMock(side_effect=asyncio.CancelledError)
    with (
        patch.object(pipeline, "_get_sources_to_update", AsyncMock(return_value=["hgnc", "gtex"])),
        patch.object(pipeline, "_get_genes_to_update", AsyncMock(return_value=[MagicMock(id=11)])),
        patch.object(pipeline, "_update_source_with_session", stopped),
        pytest.raises(asyncio.CancelledError),
    ):
        await pipeline.run_update(strategy=UpdateStrategy.FULL)
    _progress(db_session, SourceStatus.paused, row.progress_metadata)  # as a restart leaves it

    # The rerun of an interrupted worker job always asks to resume
    requested_sources, requested_genes = await _run(db_session, resume=True)

    assert requested_sources == ["hgnc", "gtex"]
    assert requested_genes == [11]


@pytest.mark.asyncio
async def test_resume_goes_on_the_way_the_run_was_started(db_session):
    """The resume request itself names no strategy and does not force."""
    checkpoint = {**CHECKPOINT, "strategy": "selective", "force": True}
    _progress(db_session, SourceStatus.paused, checkpoint)
    pipeline = AnnotationPipeline(db_session)
    parallel = AsyncMock(return_value={})
    with (
        patch.object(pipeline, "_get_sources_to_update", AsyncMock(return_value=["gnomad"])) as due,
        patch.object(
            pipeline,
            "_get_genes_to_update",
            AsyncMock(return_value=[SimpleNamespace(id=1, approved_symbol="A")]),
        ),
        patch.object(pipeline, "_update_sources_parallel", parallel),
        patch.object(pipeline, "_save_checkpoint", AsyncMock()) as save,
        patch.object(pipeline, "_refresh_materialized_view", AsyncMock(return_value=True)),
        patch("app.core.progress_tracker.ProgressTracker._commit_and_broadcast"),
    ):
        await pipeline.run_update(strategy=UpdateStrategy.INCREMENTAL, resume=True)
    assert due.await_args.args[1] is True
    saved = [call.args[0] for call in save.await_args_list if "strategy" in call.args[0]]
    assert saved and all((s["strategy"], s["force"]) == ("selective", True) for s in saved)


def test_restart_ends_a_run_that_was_being_paused(db_session, monkeypatch):
    """Else a resume is refused because the run seems to finish its sources still."""
    row = _progress(db_session, SourceStatus.paused, CHECKPOINT)
    row.completed_at = None
    db_session.flush()
    monkeypatch.setattr(startup, "get_db", lambda: iter([db_session]))
    monkeypatch.setattr(db_session, "close", lambda: None)
    startup.reset_stale_running_status()
    assert row.status == SourceStatus.paused
    assert row.completed_at is not None


@pytest.mark.parametrize(
    "operation",
    ["Paused by user", "Interrupted: server restarted", "Paused (server restarted)"],  # last: <=0.36
)
async def test_start_of_the_server_leaves_a_paused_run_alone(db_session, monkeypatch, operation):
    """A new run would wipe the checkpoint that the admin wants to go on from."""
    row = _progress(db_session, SourceStatus.paused, CHECKPOINT)
    row.current_operation = operation
    db_session.flush()
    monkeypatch.setattr("app.core.database.SessionLocal", lambda: db_session)
    monkeypatch.setattr(db_session, "close", lambda: None)
    update = AsyncMock(return_value={})
    monkeypatch.setattr(AnnotationPipeline, "run_update", update)
    orchestrator = PipelineOrchestrator(MagicMock())
    monkeypatch.setattr(orchestrator, "_advance_to_aggregation", AsyncMock())
    await orchestrator._run_annotations()
    assert update.await_count == (operation != "Paused by user")


async def test_run_stopped_during_hgnc_can_be_resumed_as_it_was(db_session):
    row = _progress(db_session, SourceStatus.completed, {})
    pipeline = AnnotationPipeline(db_session)
    seen = {}

    async def hgnc(*_args):
        seen.update(row.progress_metadata)
        raise asyncio.CancelledError

    with (
        patch.object(pipeline, "_get_sources_to_update", AsyncMock(return_value=["hgnc", "gtex"])),
        patch.object(
            pipeline,
            "_get_genes_to_update",
            AsyncMock(return_value=[SimpleNamespace(id=1, approved_symbol="A")]),
        ),
        patch.object(pipeline, "_update_source_with_session", hgnc),
        patch("app.core.progress_tracker.ProgressTracker._commit_and_broadcast"),
        pytest.raises(asyncio.CancelledError),
    ):
        await pipeline.run_update(strategy=UpdateStrategy.FULL, force=True)
    assert (seen["sources_remaining"], seen["gene_ids"]) == (["hgnc", "gtex"], [1])
    assert (seen["strategy"], seen["force"]) == ("full", True)
