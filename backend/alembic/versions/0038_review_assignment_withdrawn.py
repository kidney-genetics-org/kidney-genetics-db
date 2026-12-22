"""Review assignments: a 'withdrawn' state, and release of assignments that got stuck

Revision ID: 0038
Revises: 0033
Create Date: 2026-12-22

Records could leave an expert review (marked human-reviewed by a curator, re-imported, returned to
draft) while the gene's assignment stayed 'assigned': the reviewer could neither submit nor pull a
new batch, and nobody else could get the gene. Each open assignment without a record under review
is closed: 'completed' if its reviewer submitted a review for it, otherwise 'withdrawn'. No review,
comment or sign-off is changed. A left-over 'in_review' label without an open assignment is
cleared, so the record can be assigned again.

Curation events may now have no user and carry a reason: the system, not a person, frees the genes
of a deactivated reviewer.

Downgrade maps 'withdrawn' to 'declined', the older state for a gene returned to the pool. While
system events exist it leaves user_id nullable (the older code works with that) rather than credit
them to a person.
"""

import sqlalchemy as sa

from alembic import op

revision = "0038"
down_revision = "0033"
branch_labels = None
depends_on = None

T = "review_assignments"
CHECK = "ck_ra_state"
EVENTS = "gene_disease_association_events"


def upgrade() -> None:
    op.alter_column(EVENTS, "user_id", existing_type=sa.BigInteger(), nullable=True)
    op.add_column(EVENTS, sa.Column("reason", sa.Text(), nullable=True))
    op.drop_constraint(CHECK, T, type_="check")
    op.create_check_constraint(
        CHECK, T, "state IN ('assigned', 'completed', 'declined', 'withdrawn')"
    )
    op.execute(
        """
        UPDATE review_assignments a
        SET completed_at = now(),
            state = CASE WHEN EXISTS (SELECT 1 FROM gda_reviews r WHERE r.assignment_id = a.id)
                         THEN 'completed' ELSE 'withdrawn' END
        WHERE a.state = 'assigned' AND NOT EXISTS (
            SELECT 1 FROM gene_disease_associations g
            WHERE g.gene_id = a.gene_id AND g.status = 'published' AND g.approval_kind = 'ai'
              AND g.human_reviewed_at IS NULL AND g.review_state = 'in_review')
        """
    )
    op.execute(
        """
        UPDATE gene_disease_associations g SET review_state = NULL
        WHERE g.review_state = 'in_review' AND (g.status <> 'published' OR NOT EXISTS (
            SELECT 1 FROM review_assignments a
            WHERE a.gene_id = g.gene_id AND a.state = 'assigned'))
        """
    )


def downgrade() -> None:
    op.execute("UPDATE review_assignments SET state = 'declined' WHERE state = 'withdrawn'")
    op.drop_constraint(CHECK, T, type_="check")
    op.create_check_constraint(CHECK, T, "state IN ('assigned', 'completed', 'declined')")
    op.drop_column(EVENTS, "reason")
    system = sa.text(f"SELECT 1 FROM {EVENTS} WHERE user_id IS NULL LIMIT 1")
    if op.get_bind().execute(system).first() is None:
        op.alter_column(EVENTS, "user_id", existing_type=sa.BigInteger(), nullable=False)
