"""Stored STRING percentiles always rank the scores that are stored next to them."""

import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import BackgroundTasks

from app.api.endpoints.percentile_management import refresh_global_percentiles
from app.core.exceptions import ValidationError as DomainValidationError
from app.models.gene import Gene
from app.models.gene_annotation import GeneAnnotation
from app.pipeline.annotation_pipeline import AnnotationPipeline
from app.pipeline.sources.annotations.string_ppi import StringPPIAnnotationSource
from app.pipeline.tasks.percentile_updater import update_percentiles_for_source


@pytest.fixture
def genes(db_session):
    tag = uuid.uuid4().hex[:6].upper()
    rows = [Gene(approved_symbol=f"SP{tag}{i}", hgnc_id=f"HGNC:SP{tag}{i}") for i in range(5)]
    db_session.add_all(rows)
    db_session.flush()
    return rows


@pytest.fixture(autouse=True)
def own_session(db_session):
    """The ranking opens its own session; let it see this test's uncommitted rows."""
    with patch(
        "app.pipeline.sources.annotations.string_ppi.SessionLocal",
        side_effect=lambda: nullcontext(db_session),
    ) as session_local:
        yield session_local


def _store(db_session, gene, score, percentile):
    db_session.add(
        GeneAnnotation(
            gene_id=gene.id,
            source="string_ppi",
            annotations={"ppi_score": score, "ppi_percentile": percentile},
        )
    )
    db_session.flush()


def _percentiles(db_session, genes):
    db_session.expire_all()
    rows = db_session.query(GeneAnnotation).filter(GeneAnnotation.source == "string_ppi")
    by_gene = {r.gene_id: r.annotations["ppi_percentile"] for r in rows}
    return [by_gene.get(g.id, "no row") for g in genes]


def _source_with(scores: dict[int, float]):
    """The real source with the STRING files replaced by fixed scores."""

    class FixedScores(StringPPIAnnotationSource):
        async def fetch_batch(self, genes):
            return {
                g.id: {"ppi_score": scores[g.id], "ppi_percentile": None}
                for g in genes
                if g.id in scores
            }

        async def fetch_annotation(self, gene):
            return (await self.fetch_batch([gene])).get(gene.id)

    return FixedScores


async def _run_pipeline(db_session, source_class, gene_ids):
    pipeline = AnnotationPipeline(db_session)
    pipeline.sources["string_ppi"] = source_class
    with patch("app.pipeline.annotation_pipeline.SessionLocal"):
        return await pipeline._update_source_with_session("string_ppi", gene_ids, True, db_session)


@pytest.mark.asyncio
async def test_bulk_run_ranks_the_scores_it_just_wrote(db_session, genes):
    # Stored before: another ranking. The run reverses it; one gene has score 0.
    for gene, score, percentile in zip(genes[:3], (1, 2, 3), (0.0, 0.5, 1.0), strict=True):
        _store(db_session, gene, score, percentile)
    new = dict(zip([g.id for g in genes], (40.0, 30.0, 20.0, 10.0, 0.0), strict=True))

    await _run_pipeline(db_session, _source_with(new), [g.id for g in genes])

    assert _percentiles(db_session, genes) == [1.0, 0.667, 0.333, 0.0, None]


@pytest.mark.asyncio
async def test_incremental_run_re_ranks_the_untouched_genes(db_session, genes):
    _store(db_session, genes[0], 10.0, 0.0)
    _store(db_session, genes[1], 20.0, 1.0)

    await _run_pipeline(db_session, _source_with({genes[2].id: 30.0}), [genes[2].id])

    assert _percentiles(db_session, genes[:3]) == [0.0, 0.5, 1.0]


@pytest.mark.asyncio
async def test_single_gene_update_ranks_the_new_score(db_session, genes):
    _store(db_session, genes[0], 10.0, 0.0)
    _store(db_session, genes[1], 20.0, 0.5)
    _store(db_session, genes[2], 30.0, 1.0)
    source = _source_with({genes[0].id: 40.0})(db_session)

    with patch("app.pipeline.sources.annotations.base.get_cache_service") as cache:
        cache.return_value = AsyncMock(get=AsyncMock(return_value=None))
        assert await source.update_gene(genes[0])

    assert _percentiles(db_session, genes[:3]) == [1.0, 0.0, 0.5]


@pytest.mark.asyncio
async def test_percentile_refresh_updates_the_stored_values(db_session, genes):
    _store(db_session, genes[0], 10.0, 0.9)
    _store(db_session, genes[1], 20.0, 0.1)

    with patch(
        "app.core.percentile_service.PercentileService.calculate_global_percentiles",
        AsyncMock(return_value={genes[0].id: 0.0, genes[1].id: 1.0}),
    ):
        result = await update_percentiles_for_source(db_session, "string_ppi")

    assert result["status"] == "success"
    assert _percentiles(db_session, genes[:2]) == [0.0, 1.0]


@pytest.mark.asyncio
async def test_percentile_refresh_reports_a_failed_update(own_session):
    db = MagicMock()
    db.execute.side_effect = RuntimeError("db down")
    own_session.side_effect = lambda: nullcontext(db)
    assert (await update_percentiles_for_source(db, "string_ppi"))["status"] == "error"


@pytest.mark.asyncio
async def test_ranking_never_uses_the_callers_session(genes):
    """It runs in a thread while the pipeline's heartbeat commits the caller's session."""
    callers = MagicMock()
    with patch("app.core.percentile_service.get_cache_service", return_value=AsyncMock()):
        await update_percentiles_for_source(callers, "string_ppi")
    callers.execute.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["gnomad", "gtex"])
async def test_refresh_rejects_sources_that_store_no_percentiles(source):
    with pytest.raises(DomainValidationError):
        await refresh_global_percentiles(BackgroundTasks(), source, SimpleNamespace(id=1))
