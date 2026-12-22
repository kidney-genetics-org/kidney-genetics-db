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

Downgrade maps 'withdrawn' to 'declined', the older state for a gene returned to the pool.
"""

from alembic import op

revision = "0038"
down_revision = "0033"
branch_labels = None
depends_on = None

T = "review_assignments"
CHECK = "ck_ra_state"


def upgrade() -> None:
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
