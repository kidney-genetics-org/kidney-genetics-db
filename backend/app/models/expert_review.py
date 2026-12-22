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
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func, text

from app.models.base import Base
from app.models.gene_disease_association import CLINICAL_GROUPS

# withdrawn: closed without the reviewer's decision (freed by an admin, or the gene's records
# left the review another way); unlike declined, the same reviewer may get the gene again
ASSIGNMENT_STATES = ("assigned", "completed", "declined", "withdrawn")
REVIEW_DECISIONS = ("release", "release_minor_edits", "do_not_release", "outside_expertise")
REVIEW_CHECK_KEYS = (
    "entity",
    "lumping_splitting",
    "evidence",
    "classification",
    "kidney_phenotype",
    "summary",
)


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


COMMENT_STATUSES = ("open", "resolved")
IDENTITY_PROVIDERS = ("gene_curator", "orcid")


class GdaReviewComment(Base):
    """Internal threaded review comment anchored to an evidence section or row."""

    __tablename__ = "gda_review_comments"
    __table_args__ = (
        CheckConstraint(_in("status", COMMENT_STATUSES), name="ck_gda_review_comments_status"),
        CheckConstraint("length(btrim(body)) > 0", name="ck_gda_review_comments_body"),
        Index("ix_gda_review_comments_assoc_created", "association_id", "created_at"),
        Index("ix_gda_review_comments_parent_id", "parent_id"),
    )

    id = Column(BigInteger, primary_key=True)
    association_id = Column(
        BigInteger,
        ForeignKey("gene_disease_associations.id", ondelete="CASCADE"),
        nullable=False,
    )
    parent_id = Column(
        BigInteger,
        ForeignKey("gda_review_comments.id", ondelete="CASCADE"),
        nullable=True,
    )
    anchor_path = Column(String(200), nullable=True)
    author_id = Column(BigInteger, ForeignKey("users.id"), nullable=False, index=True)
    body = Column(Text, nullable=False)
    status = Column(String(20), nullable=False, server_default="open")
    external_comment_id = Column(String(100), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    association = relationship("GeneDiseaseAssociation", foreign_keys=[association_id])
    author = relationship("User", foreign_keys=[author_id])
    parent = relationship("GdaReviewComment", remote_side=[id], foreign_keys=[parent_id])


class UserIdentity(Base):
    """External federated identity bound to a local KGDB user (immutable provider + subject)."""

    __tablename__ = "user_identities"
    __table_args__ = (
        CheckConstraint(_in("provider", IDENTITY_PROVIDERS), name="ck_user_identities_provider"),
        UniqueConstraint("provider", "subject", name="uq_user_identities_provider_subject"),
        Index("ix_user_identities_user_id", "user_id"),
    )

    id = Column(BigInteger, primary_key=True)
    user_id = Column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider = Column(String(32), nullable=False)
    subject = Column(String(255), nullable=False)
    email = Column(String(255), nullable=True)
    external_metadata = Column(JSONB, nullable=True)
    linked_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    user = relationship("User", foreign_keys=[user_id])
