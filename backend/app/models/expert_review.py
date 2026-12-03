"""Expert review assignments and per-association review records (Phase 0)."""

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func, text

from app.models.base import Base
from app.models.gene_disease_association import CLINICAL_GROUPS

ASSIGNMENT_STATES = ("assigned", "completed", "declined")
REVIEW_DECISIONS = ("release", "release_minor_edits", "do_not_release", "outside_expertise")
REVIEW_CHECK_KEYS = ("entity", "evidence", "classification", "kidney_phenotype", "summary")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class ReviewAssignment(Base):
    """One gene assigned to one reviewer within a numbered batch (single reviewer per gene)."""

    __tablename__ = "review_assignments"
    __table_args__ = (
        Index(
            "uq_review_assignments_active_gene",
            "gene_id",
            unique=True,
            postgresql_where=text("state = 'assigned'"),
        ),
        Index("ix_review_assignments_reviewer_state", "reviewer_id", "state"),
        CheckConstraint(_in("clinical_group", CLINICAL_GROUPS), name="ck_ra_clinical_group"),
        CheckConstraint(_in("state", ASSIGNMENT_STATES), name="ck_ra_state"),
        CheckConstraint("batch_number >= 1", name="ck_ra_batch_number"),
    )

    id = Column(BigInteger, primary_key=True)
    batch_number = Column(Integer, nullable=False)
    clinical_group = Column(String(32), nullable=False)
    reviewer_id = Column(BigInteger, ForeignKey("users.id"), nullable=False, index=True)
    gene_id = Column(BigInteger, ForeignKey("genes.id"), nullable=False, index=True)
    state = Column(String(20), nullable=False, server_default="assigned")
    assigned_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    due_at = Column(DateTime(timezone=True), nullable=False)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    reviewer = relationship("User", foreign_keys=[reviewer_id])
    gene = relationship("Gene", foreign_keys=[gene_id])


class GdaReview(Base):
    """One domain expert's private review of a specific AI-curated association version."""

    __tablename__ = "gda_reviews"
    __table_args__ = (
        CheckConstraint(_in("decision", REVIEW_DECISIONS), name="ck_gda_review_decision"),
        CheckConstraint("jsonb_typeof(checks) = 'object'", name="ck_gda_review_checks"),
        CheckConstraint(
            "(decision = 'outside_expertise' AND (score IS NULL OR score BETWEEN 0 AND 10)) "
            "OR (decision <> 'outside_expertise' AND score BETWEEN 0 AND 10)",
            name="ck_gda_review_score",
        ),
        CheckConstraint("decision <> 'release' OR score >= 7", name="ck_gda_review_release_score"),
        CheckConstraint(
            "decision = 'release' OR (comment IS NOT NULL AND length(btrim(comment)) > 0)",
            name="ck_gda_review_comment",
        ),
        CheckConstraint(
            "time_spent_seconds IS NULL OR time_spent_seconds >= 0",
            name="ck_gda_review_time_spent",
        ),
    )

    id = Column(BigInteger, primary_key=True)
    association_id = Column(
        BigInteger, ForeignKey("gene_disease_associations.id"), nullable=False, index=True
    )
    assignment_id = Column(
        BigInteger, ForeignKey("review_assignments.id"), nullable=True, index=True
    )
    reviewer_id = Column(BigInteger, ForeignKey("users.id"), nullable=False, index=True)
    reviewed_version_at = Column(DateTime(timezone=True), nullable=False)
    reviewed_external_id = Column(String(100), nullable=True)
    checks = Column(JSONB, nullable=False)
    score = Column(Integer, nullable=True)
    decision = Column(String(30), nullable=False)
    comment = Column(Text, nullable=True)
    time_spent_seconds = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    association = relationship("GeneDiseaseAssociation", foreign_keys=[association_id])
    assignment = relationship("ReviewAssignment", foreign_keys=[assignment_id])
    reviewer = relationship("User", foreign_keys=[reviewer_id])
