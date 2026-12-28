"""Curation aggregation streams the evidence and runs after the scores were refreshed."""

from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import event

from app.models.gene import Gene, GeneCuration, GeneEvidence, PipelineRun
from app.pipeline import run
from app.pipeline.aggregate import update_all_curations


@pytest.fixture
def genes(db_session: Any) -> list[Gene]:
    genes = [Gene(approved_symbol=f"KGTAGG{i}", hgnc_id=f"HGNC:993680{i}") for i in range(2)]
    db_session.add_all(genes)
    db_session.flush()
    for gene in genes:
        # Interleaved per gene, so the rows of one gene are not adjacent in the table
        for source_name, data in (
            ("HPO", {"hpo_terms": [{"id": "HP:0000077", "name": "x"}]}),
            ("PubTator", {"pmids": [f"{gene.id}1", f"{gene.id}2"], "mentions": []}),
        ):
            db_session.add(
                GeneEvidence(gene_id=gene.id, source_name=source_name, evidence_data=data)
            )
    db_session.flush()
    db_session.expunge_all()
    return genes


@pytest.mark.integration
def test_aggregation_does_not_hold_all_evidence_in_memory(db_session, genes):
    loaded: list[Any] = []

    def record(target: Any, context: Any) -> None:
        loaded.append(target)

    event.listen(GeneEvidence, "load", record)
    try:
        stats = update_all_curations(db_session)
    finally:
        event.remove(GeneEvidence, "load", record)

    assert loaded == []
    assert stats["genes_processed"] >= 2
    for gene in genes:
        curation = db_session.query(GeneCuration).filter_by(gene_id=gene.id).one()
        assert (curation.evidence_count, curation.source_count) == (2, 2)
        assert curation.hpo_terms == ["HP:0000077"]
        assert sorted(curation.pubtator_pmids) == [f"{gene.id}1", f"{gene.id}2"]


@pytest.mark.asyncio
@pytest.mark.integration
async def test_cli_update_refreshes_scores_first_and_stores_the_run(db_session):
    order: list[str] = []
    aggregate = run.update_all_curations

    def aggregate_recorded(db: Any) -> dict[str, Any]:
        order.append("aggregate")
        return aggregate(db)

    class Source:
        def __init__(self, db_session: Any) -> None: ...

        async def update_data(self, db: Any, tracker: Any) -> dict[str, Any]:
            return {"genes_found": 1}

    with (
        patch.object(run, "get_db", lambda: iter([db_session])),
        patch.object(db_session, "close"),
        patch.object(run, "ProgressTracker", MagicMock()),
        patch.object(run, "PanelAppUnifiedSource", Source),
        patch.object(run, "update_all_curations", aggregate_recorded),
        patch(
            "app.db.safe_sql.refresh_materialized_view",
            lambda session, view, concurrent=True: order.append(view),
        ),
    ):
        await run.update.callback(source="panelapp")

    assert order[-1] == "aggregate"
    assert "gene_scores" in order
    stored = db_session.query(PipelineRun).order_by(PipelineRun.id.desc()).first()
    assert stored.status == "completed"
    assert stored.stats["sources"][-1]["genes_processed"] >= 0
