"""History holds real changes only; validation counts every issue without loading payloads."""

import uuid
from unittest.mock import patch

import pytest

from app.models.gene import Gene
from app.models.gene_annotation import AnnotationHistory, GeneAnnotation
from app.pipeline.annotation_pipeline import AnnotationPipeline
from app.pipeline.sources.annotations.base import BaseAnnotationSource


class _Source(BaseAnnotationSource):
    source_name = "histtest"
    display_name = "History test"
    version = "1"

    async def fetch_annotation(self, gene):
        return None

    async def fetch_batch(self, genes):
        return {}


def _genes(db_session, count: int) -> list[Gene]:
    tag = uuid.uuid4().hex[:6].upper()
    rows = [Gene(approved_symbol=f"HV{tag}{i}", hgnc_id=f"HGNC:HV{tag}{i}") for i in range(count)]
    db_session.add_all(rows)
    db_session.flush()
    return rows


def test_history_records_changed_payloads_only(db_session):
    (gene,) = _genes(db_session, 1)
    source = _Source(db_session)
    updates = db_session.query(AnnotationHistory).filter_by(gene_id=gene.id, operation="update")
    with patch("app.pipeline.sources.annotations.base.get_cache_service"):
        source.store_annotation(gene, {"v": 1, "last_updated": "2026-01-01"})
        source.store_annotation(gene, {"v": 1, "last_updated": "2026-02-01"})
        assert updates.count() == 0
        source.store_annotation(gene, {"v": 2, "last_updated": "2026-03-01"})

    (change,) = updates
    assert (change.old_data["v"], change.new_data["v"]) == (1, 2)


@pytest.mark.asyncio
async def test_validation_counts_all_issues_and_lists_the_first_100(db_session):
    genes = _genes(db_session, 130)
    for i, gene in enumerate(genes):
        db_session.add_all(
            [
                GeneAnnotation(
                    gene_id=gene.id,
                    source="hgnc",
                    # missing, null, empty and present IDs
                    annotations=[{}, {"ncbi_gene_id": None}, {"ncbi_gene_id": ""}][i % 3]
                    if i < 120
                    else {"ncbi_gene_id": "5310"},
                ),
                GeneAnnotation(gene_id=gene.id, source="gnomad", annotations={"pli": 0}),
            ]
        )
    db_session.flush()
    pipeline = AnnotationPipeline(db_session)

    report = await pipeline.validate_annotations()

    assert report["total_annotations"] == 260
    assert report["issues_found"] == 120
    assert len(report["issues"]) == 100
    assert report["issues"][0] == {
        "gene_id": genes[0].id,
        "source": "hgnc",
        "issue": "Missing NCBI Gene ID",
    }
    assert (await pipeline.validate_annotations("gnomad"))["issues_found"] == 0  # pLI 0 is a value


@pytest.mark.asyncio
async def test_validation_loads_no_payloads(db_session):
    """The payloads of all annotations are ~100 MB; the query must not select them."""
    from sqlalchemy import event

    (gene,) = _genes(db_session, 1)
    db_session.add(GeneAnnotation(gene_id=gene.id, source="gnomad", annotations={}))
    db_session.flush()
    statements: list[str] = []
    bind = db_session.get_bind()
    event.listen(bind, "before_cursor_execute", lambda *a: statements.append(a[2]))

    report = await AnnotationPipeline(db_session).validate_annotations()

    assert report["issues"][0]["issue"] == "Missing pLI score"
    selected = [s.split("FROM")[0] for s in statements]
    assert not any("source_metadata" in columns for columns in selected)
