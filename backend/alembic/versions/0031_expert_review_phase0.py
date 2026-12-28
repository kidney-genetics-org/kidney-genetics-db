"""Expert review system Phase 0: user ORCID/consent/groups, review_state, assignments, reviews.

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-03
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None

# Inlined, not imported from models: later model changes must not alter this historical revision.
CLINICAL_GROUPS_SQL = (
    "'complement', 'cakut', 'glomerulopathy', 'cyst_cilio', "
    "'tubulopathy', 'nephrolithiasis', 'neoplasia'"
)
REVIEW_STATES_SQL = "'in_review', 'changes_requested', 'under_discussion'"
ASSIGNMENT_STATES_SQL = "'assigned', 'completed', 'declined'"
REVIEW_DECISIONS_SQL = "'release', 'release_minor_edits', 'do_not_release', 'outside_expertise'"


def upgrade() -> None:
    # 1. User credit & reviewer pool columns
    op.add_column("users", sa.Column("orcid", sa.String(19), nullable=True))
    op.add_column("users", sa.Column("affiliation", sa.String(300), nullable=True))
    op.add_column(
        "users",
        sa.Column(
            "display_consent",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "users",
        sa.Column("clinical_groups", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_check_constraint(
        "ck_users_clinical_groups",
        "users",
        "clinical_groups IS NULL OR jsonb_typeof(clinical_groups) = 'array'",
    )

    # 2. Public review state on AI-approved associations
    op.add_column(
        "gene_disease_associations",
        sa.Column("review_state", sa.String(24), nullable=True),
    )
    op.create_check_constraint(
        "ck_gda_review_state",
        "gene_disease_associations",
        f"review_state IS NULL OR (approval_kind = 'ai' AND human_reviewed_at IS NULL "
        f"AND review_state IN ({REVIEW_STATES_SQL}))",
    )

    # 3. Review batch assignments (one active reviewer per gene)
    op.create_table(
        "review_assignments",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("batch_number", sa.Integer(), nullable=False),
        sa.Column("clinical_group", sa.String(32), nullable=False),
        sa.Column("reviewer_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("gene_id", sa.BigInteger(), sa.ForeignKey("genes.id"), nullable=False),
        sa.Column("state", sa.String(20), nullable=False, server_default="assigned"),
        sa.Column(
            "assigned_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            f"clinical_group IN ({CLINICAL_GROUPS_SQL})", name="ck_ra_clinical_group"
        ),
        sa.CheckConstraint(f"state IN ({ASSIGNMENT_STATES_SQL})", name="ck_ra_state"),
        sa.CheckConstraint("batch_number >= 1", name="ck_ra_batch_number"),
    )
    op.create_index("ix_review_assignments_reviewer_id", "review_assignments", ["reviewer_id"])
    op.create_index("ix_review_assignments_gene_id", "review_assignments", ["gene_id"])
    op.create_index(
        "ix_review_assignments_reviewer_state",
        "review_assignments",
        ["reviewer_id", "state"],
    )
    op.create_index(
        "uq_review_assignments_active_gene",
        "review_assignments",
        ["gene_id"],
        unique=True,
        postgresql_where=sa.text("state = 'assigned'"),
    )

    # 4. Private per-association expert reviews
    op.create_table(
        "gda_reviews",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "association_id",
            sa.BigInteger(),
            sa.ForeignKey("gene_disease_associations.id"),
            nullable=False,
        ),
        sa.Column(
            "assignment_id",
            sa.BigInteger(),
            sa.ForeignKey("review_assignments.id"),
            nullable=True,
        ),
        sa.Column("reviewer_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("reviewed_version_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reviewed_external_id", sa.String(100), nullable=True),
        sa.Column("checks", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("score", sa.Integer(), nullable=True),
        sa.Column("decision", sa.String(30), nullable=False),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("time_spent_seconds", sa.Integer(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(f"decision IN ({REVIEW_DECISIONS_SQL})", name="ck_gda_review_decision"),
        sa.CheckConstraint("jsonb_typeof(checks) = 'object'", name="ck_gda_review_checks"),
        sa.CheckConstraint(
            "(decision = 'outside_expertise' AND (score IS NULL OR score BETWEEN 0 AND 10)) "
            "OR (decision <> 'outside_expertise' AND score BETWEEN 0 AND 10)",
            name="ck_gda_review_score",
        ),
        sa.CheckConstraint(
            "decision <> 'release' OR score >= 7", name="ck_gda_review_release_score"
        ),
        sa.CheckConstraint(
            "decision = 'release' OR (comment IS NOT NULL AND length(btrim(comment)) > 0)",
            name="ck_gda_review_comment",
        ),
        sa.CheckConstraint(
            "time_spent_seconds IS NULL OR time_spent_seconds >= 0",
            name="ck_gda_review_time_spent",
        ),
    )
    op.create_index("ix_gda_reviews_association_id", "gda_reviews", ["association_id"])
    op.create_index("ix_gda_reviews_assignment_id", "gda_reviews", ["assignment_id"])
    op.create_index("ix_gda_reviews_reviewer_id", "gda_reviews", ["reviewer_id"])


def downgrade() -> None:
    reviews, assignments, states, profiles = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT (SELECT count(*) FROM gda_reviews),"
                " (SELECT count(*) FROM review_assignments),"
                " (SELECT count(*) FROM gene_disease_associations WHERE review_state IS NOT NULL),"
                " (SELECT count(*) FROM users WHERE display_consent"
                " OR num_nonnulls(orcid, affiliation, clinical_groups) > 0)"
            )
        )
        .one()
    )
    if reviews or assignments or states or profiles:
        raise RuntimeError(
            f"cannot downgrade 0031: it would delete {reviews} expert reviews,"
            f" {assignments} review assignments, {states} review states and the ORCID,"
            f" affiliation, consent or clinical groups of {profiles} users"
        )
    op.drop_index("ix_gda_reviews_reviewer_id", table_name="gda_reviews")
    op.drop_index("ix_gda_reviews_assignment_id", table_name="gda_reviews")
    op.drop_index("ix_gda_reviews_association_id", table_name="gda_reviews")
    op.drop_table("gda_reviews")

    op.drop_index("uq_review_assignments_active_gene", table_name="review_assignments")
    op.drop_index("ix_review_assignments_reviewer_state", table_name="review_assignments")
    op.drop_index("ix_review_assignments_gene_id", table_name="review_assignments")
    op.drop_index("ix_review_assignments_reviewer_id", table_name="review_assignments")
    op.drop_table("review_assignments")

    op.drop_constraint("ck_gda_review_state", "gene_disease_associations", type_="check")
    op.drop_column("gene_disease_associations", "review_state")

    op.drop_constraint("ck_users_clinical_groups", "users", type_="check")
    for col in ("clinical_groups", "display_consent", "affiliation", "orcid"):
        op.drop_column("users", col)
