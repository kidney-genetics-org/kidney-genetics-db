"""When a source counts as failed, when it stops being due, and what a stale run leaves behind."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.models.gene import Gene
from app.models.gene_annotation import AnnotationSource, GeneAnnotation
from app.models.progress import DataSourceProgress, SourceStatus
from app.pipeline.annotation_pipeline import AnnotationPipeline, UpdateStrategy
from app.pipeline.sources.annotations.base import BaseAnnotationSource
from app.pipeline.sources.annotations.gtex import GTExAnnotationSource

SOURCE = "schedtest"


@pytest.fixture
def genes(db_session):
    tag = uuid.uuid4().hex[:6].upper()
    rows = [Gene(approved_symbol=f"SC{tag}{i}", hgnc_id=f"HGNC:SC{tag}{i}") for i in range(20)]
    db_session.add_all(rows)
    db_session.flush()
    return rows


def _source(bulk: set[int], errors: frozenset[int] = frozenset()):
    """A source that has bulk data for ``bulk``, errors for ``errors``, nothing for the rest."""

    class Partial(BaseAnnotationSource):
        source_name = SOURCE
        display_name = "Schedule test"
        version = "1"

        async def fetch_batch(self, genes):
            return {g.id: {"v": 1} for g in genes if g.id in bulk}

        async def fetch_annotation(self, gene):
            if gene.id in errors:
                raise RuntimeError("upstream down")
            return None

    return Partial


async def _update(db_session, source_class, gene_ids):
    pipeline = AnnotationPipeline(db_session)
    pipeline.sources[SOURCE] = source_class
    with (
        patch("app.pipeline.annotation_pipeline.SessionLocal"),
        patch("app.pipeline.annotation_pipeline.asyncio.sleep", AsyncMock()),
    ):
        return await pipeline._update_source_with_session(SOURCE, gene_ids, True, db_session)


def _record(db_session):
    return db_session.query(AnnotationSource).filter_by(source_name=SOURCE).first()


@pytest.mark.asyncio
async def test_source_with_many_failed_genes_fails_and_stays_due(db_session, genes):
    ids = [g.id for g in genes]
    source = _source(set(ids[:12]), frozenset(ids[12:]))

    with pytest.raises(RuntimeError, match="8/20 genes failed"):
        await _update(db_session, source, ids)

    assert _record(db_session).is_update_due()


@pytest.mark.asyncio
async def test_source_that_lost_many_genes_data_fails(db_session, genes):
    ids = [g.id for g in genes]
    db_session.add_all(
        GeneAnnotation(gene_id=i, source=SOURCE, annotations={"v": 0}) for i in ids[12:]
    )
    db_session.flush()

    with pytest.raises(RuntimeError, match="8/20 genes failed"):
        await _update(db_session, _source(set(ids[:12])), ids)


@pytest.mark.asyncio
async def test_genes_without_data_and_a_single_failure_do_not_fail_the_source(db_session, genes):
    ids = [g.id for g in genes]
    source = _source(set(ids[:12]), frozenset(ids[12:13]))  # 1 error, 7 without data

    assert (await _update(db_session, source, ids))["successful"] == 12

    assert not _record(db_session).is_update_due()


@pytest.mark.asyncio
async def test_failed_gtex_download_is_not_an_empty_result():
    source = GTExAnnotationSource.__new__(GTExAnnotationSource)
    source.ensure_bulk_data_loaded = AsyncMock(side_effect=RuntimeError("404"))
    with pytest.raises(RuntimeError, match="404"):
        await source.fetch_batch([SimpleNamespace(id=1, approved_symbol="PKD1")])


@pytest.mark.asyncio
@pytest.mark.parametrize(("picked", "still_due"), [(slice(0, 3), True), (slice(None), False)])
async def test_only_a_run_over_all_genes_ends_due(db_session, genes, picked, still_due):
    ids = [g.id for g in genes]
    pipeline = AnnotationPipeline(db_session)
    pipeline.sources = {SOURCE: _source(set(ids))}
    with (
        patch("app.pipeline.annotation_pipeline.SessionLocal", return_value=db_session),
        patch("app.pipeline.annotation_pipeline._close_pipeline_session"),
        patch.object(db_session, "close"),
        patch.object(pipeline, "_beat", AsyncMock()),
        patch.object(pipeline, "_refresh_materialized_view", AsyncMock(return_value=True)),
        patch("app.core.progress_tracker.ProgressTracker._commit_and_broadcast"),
        patch("app.core.cache_service.get_cache_service"),
    ):
        summary = await pipeline.run_update(
            strategy=UpdateStrategy.FULL,
            sources=[SOURCE],
            gene_ids=ids[picked] if still_due else None,
        )

    assert summary["errors"] == []
    record = _record(db_session)
    assert record.last_update is not None
    assert record.is_update_due() is still_due


def test_storing_one_gene_leaves_the_source_due(db_session, genes):
    source = _source(set())(db_session)
    with patch("app.pipeline.sources.annotations.base.get_cache_service"):
        source.store_annotation(genes[0], {"v": 1})
    assert _record(db_session).last_update is not None
    assert _record(db_session).is_update_due()


CHECKPOINT = {"sources_remaining": ["gnomad"], "sources_completed": ["hgnc"], "gene_ids": [11]}


@pytest.mark.asyncio
@pytest.mark.parametrize("resume", [True, False])
async def test_stale_run_keeps_its_checkpoint_only_when_resumed(db_session, resume):
    row = db_session.query(DataSourceProgress).filter_by(source_name="annotation_pipeline").first()
    if row is None:
        row = DataSourceProgress(source_name="annotation_pipeline")
        db_session.add(row)
    row.status = SourceStatus.running
    row.last_update_at = datetime.now(timezone.utc) - timedelta(minutes=30)
    row.progress_metadata = dict(CHECKPOINT)
    db_session.flush()

    seen = {}

    async def sources_to_update(requested, force):
        # The resumed run may crash from here on: the row must still hold the checkpoint
        seen.update(requested=requested, stored=dict(row.progress_metadata))
        return []

    pipeline = AnnotationPipeline(db_session)
    with (
        patch.object(pipeline, "_get_sources_to_update", sources_to_update),
        patch.object(pipeline, "_get_genes_to_update", AsyncMock(return_value=[])),
        patch("app.core.progress_tracker.ProgressTracker._commit_and_broadcast"),
    ):
        await pipeline.run_update(strategy=UpdateStrategy.FULL, resume=resume)

    if resume:
        assert seen == {"requested": ["gnomad"], "stored": CHECKPOINT}
    else:
        assert seen == {"requested": None, "stored": {}}


@pytest.mark.asyncio
async def test_annotation_cache_is_cleared_after_the_summary_view_refresh():
    order = []
    cache = MagicMock()
    cache.clear_namespace_sync.side_effect = lambda ns: order.append(ns)
    with (
        patch("app.pipeline.annotation_pipeline.SessionLocal"),
        patch(
            "app.pipeline.annotation_pipeline.refresh_score_views",
            side_effect=lambda *a: order.append("refresh") or True,
        ),
        patch("app.core.cache_service.get_cache_service", return_value=cache),
    ):
        await AnnotationPipeline(MagicMock())._refresh_materialized_view()
    assert order == ["refresh", "annotations"]


@pytest.mark.asyncio
async def test_refresh_view_endpoint_clears_the_annotation_cache():
    from app.api.endpoints.annotation_updates import refresh_materialized_view

    cache = MagicMock(clear_namespace=AsyncMock())
    with patch("app.core.cache_service.get_cache_service", return_value=cache):
        await refresh_materialized_view(db=MagicMock(), current_user=MagicMock())
    cache.clear_namespace.assert_awaited_once_with("annotations")


@pytest.mark.asyncio
async def test_refresh_view_endpoint_reports_a_failed_refresh():
    from app.api.endpoints import annotation_updates

    with (
        patch.object(annotation_updates, "refresh_score_views", return_value=False),
        pytest.raises(HTTPException) as error,
    ):
        await annotation_updates.refresh_materialized_view(db=MagicMock(), current_user=MagicMock())
    assert error.value.status_code == 500
