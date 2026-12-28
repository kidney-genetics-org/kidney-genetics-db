"""Tests for AnnotationPipeline._bulk_upsert_annotations_with_session."""

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.gene import Gene
from app.models.gene_annotation import GeneAnnotation


def _seed_genes(db_session: Session, count: int) -> list[Gene]:
    """Own genes, so the tests also run on an empty database (db_session rolls them back)."""
    genes = [Gene(approved_symbol=f"_TBU{i}", hgnc_id=f"HGNC:_TBU{i}") for i in range(count)]
    db_session.add_all(genes)
    db_session.commit()
    return genes


@pytest.mark.unit
class TestBulkUpsertAnnotations:
    """Test the bulk upsert path in the annotation pipeline."""

    def _make_pipeline(self, db_session: Session):
        """Create a minimal AnnotationPipeline for testing."""
        from app.pipeline.annotation_pipeline import AnnotationPipeline

        return AnnotationPipeline(db_session)

    def test_bulk_upsert_inserts_new_annotations(self, db_session: Session):
        """New gene annotations are inserted via bulk upsert."""
        gene = _seed_genes(db_session, 1)[0]

        db_session.execute(
            text("DELETE FROM gene_annotations WHERE gene_id = :gid AND source = :src"),
            {"gid": gene.id, "src": "_test_bulk"},
        )
        db_session.commit()

        pipeline = self._make_pipeline(db_session)
        batch_data = {gene.id: {"test_field": "test_value", "score": 0.95}}

        count = pipeline._bulk_upsert_annotations_with_session(
            "_test_bulk", "1.0", batch_data, db_session
        )

        assert count == 1
        ann = (
            db_session.query(GeneAnnotation).filter_by(gene_id=gene.id, source="_test_bulk").first()
        )
        assert ann is not None
        assert ann.annotations["test_field"] == "test_value"
        assert ann.annotations["score"] == 0.95

        db_session.delete(ann)
        db_session.commit()

    def test_bulk_upsert_updates_existing_annotations(self, db_session: Session):
        """Existing annotations are updated (not duplicated) by bulk upsert."""
        gene = _seed_genes(db_session, 1)[0]

        pipeline = self._make_pipeline(db_session)
        pipeline._bulk_upsert_annotations_with_session(
            "_test_bulk", "1.0", {gene.id: {"value": "old"}}, db_session
        )

        count = pipeline._bulk_upsert_annotations_with_session(
            "_test_bulk", "1.0", {gene.id: {"value": "new", "extra": 42}}, db_session
        )

        assert count == 1
        ann = (
            db_session.query(GeneAnnotation).filter_by(gene_id=gene.id, source="_test_bulk").first()
        )
        assert ann is not None
        assert ann.annotations["value"] == "new"
        assert ann.annotations["extra"] == 42

        db_session.delete(ann)
        db_session.commit()

    def test_bulk_upsert_handles_multiple_genes(self, db_session: Session):
        """Multiple genes are upserted in a single call."""
        genes = _seed_genes(db_session, 5)

        pipeline = self._make_pipeline(db_session)
        batch_data = {g.id: {"symbol": g.approved_symbol} for g in genes}

        count = pipeline._bulk_upsert_annotations_with_session(
            "_test_bulk", "1.0", batch_data, db_session
        )
        assert count == len(genes)

        for g in genes:
            ann = (
                db_session.query(GeneAnnotation)
                .filter_by(gene_id=g.id, source="_test_bulk")
                .first()
            )
            assert ann is not None
            assert ann.annotations["symbol"] == g.approved_symbol

        db_session.execute(text("DELETE FROM gene_annotations WHERE source = '_test_bulk'"))
        db_session.commit()

    def test_bulk_upsert_empty_dict_returns_zero(self, db_session: Session):
        """Empty batch_data returns 0 without DB interaction."""
        pipeline = self._make_pipeline(db_session)
        count = pipeline._bulk_upsert_annotations_with_session("_test_bulk", "1.0", {}, db_session)
        assert count == 0

    def test_bulk_upsert_handles_large_batch(self, db_session: Session):
        """Batches exceeding chunk_size (1500) are split without losing rows."""
        genes = _seed_genes(db_session, 1501)

        pipeline = self._make_pipeline(db_session)
        batch_data = {g.id: {"idx": i} for i, g in enumerate(genes)}

        count = pipeline._bulk_upsert_annotations_with_session(
            "_test_bulk", "1.0", batch_data, db_session
        )
        assert count == len(genes)
        assert db_session.query(GeneAnnotation).filter_by(source="_test_bulk").count() == 1501

        db_session.execute(text("DELETE FROM gene_annotations WHERE source = '_test_bulk'"))
        db_session.commit()

    def test_bulk_upsert_overwrites_on_version_change(self, db_session: Session):
        """Version bump overwrites existing row instead of creating a duplicate."""
        gene = _seed_genes(db_session, 1)[0]

        # Insert with version 1.0
        pipeline = self._make_pipeline(db_session)
        pipeline._bulk_upsert_annotations_with_session(
            "_test_bulk", "1.0", {gene.id: {"value": "old"}}, db_session
        )

        # Upsert with version 2.0 — should overwrite, NOT create a second row
        pipeline._bulk_upsert_annotations_with_session(
            "_test_bulk", "2.0", {gene.id: {"value": "new"}}, db_session
        )

        rows = (
            db_session.query(GeneAnnotation).filter_by(gene_id=gene.id, source="_test_bulk").all()
        )
        assert len(rows) == 1, f"Expected 1 row, got {len(rows)} (stale version not cleaned)"
        assert rows[0].version == "2.0"
        assert rows[0].annotations["value"] == "new"

        # Cleanup
        db_session.execute(text("DELETE FROM gene_annotations WHERE source = '_test_bulk'"))
        db_session.commit()

    def test_bulk_upsert_updates_version_column(self, db_session: Session):
        """The version column is updated when a new version overwrites an old one."""
        gene = _seed_genes(db_session, 1)[0]

        pipeline = self._make_pipeline(db_session)
        pipeline._bulk_upsert_annotations_with_session(
            "_test_bulk", "1.0", {gene.id: {"score": 0.5}}, db_session
        )

        # Overwrite with new version
        pipeline._bulk_upsert_annotations_with_session(
            "_test_bulk", "2.0", {gene.id: {"score": 0.9}}, db_session
        )

        ann = (
            db_session.query(GeneAnnotation).filter_by(gene_id=gene.id, source="_test_bulk").first()
        )
        assert ann is not None
        assert ann.version == "2.0"
        assert ann.annotations["score"] == 0.9

        db_session.delete(ann)
        db_session.commit()
