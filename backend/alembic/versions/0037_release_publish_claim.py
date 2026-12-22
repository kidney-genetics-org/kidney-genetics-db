"""Publish claim and Zenodo deposition of data releases

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-22

A release is "publishing" from publish_started_at on, so that two admins cannot mint two DOIs for
it. The Zenodo deposition is stored before its DOI is minted, so that a repeated attempt finds
the DOI of a failed one. Both are null for existing releases.
Downgrade refuses while an unpublished release has a deposition: publishing it again without this
knowledge could mint a second DOI.
"""

import sqlalchemy as sa

from alembic import op

revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None

T = "data_releases"


def upgrade() -> None:
    op.add_column(T, sa.Column("publish_started_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(T, sa.Column("zenodo_deposition_id", sa.BigInteger(), nullable=True))


def downgrade() -> None:
    blocking = (
        op.get_bind()
        .execute(
            sa.text(
                f"SELECT count(*) FROM {T}"
                " WHERE status <> 'published' AND zenodo_deposition_id IS NOT NULL"
            )
        )
        .scalar_one()
    )
    if blocking:
        raise RuntimeError(
            f"cannot downgrade 0037: {blocking} unpublished releases have a Zenodo deposition"
        )
    # The older code only publishes, edits and deletes drafts
    op.execute(f"UPDATE {T} SET status = 'draft' WHERE status = 'publishing'")
    op.drop_column(T, "zenodo_deposition_id")
    op.drop_column(T, "publish_started_at")
