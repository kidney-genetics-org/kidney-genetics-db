"""Add threaded anchored review comments and external user identity links.

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-03
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "gda_review_comments",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "association_id",
            sa.BigInteger(),
            sa.ForeignKey("gene_disease_associations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "parent_id",
            sa.BigInteger(),
            sa.ForeignKey("gda_review_comments.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("anchor_path", sa.String(length=200), nullable=True),
        sa.Column("author_id", sa.BigInteger(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="open",
        ),
        sa.Column("external_comment_id", sa.String(length=100), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "status IN ('open', 'resolved')",
            name="ck_gda_review_comments_status",
        ),
        sa.CheckConstraint(
            "length(btrim(body)) > 0",
            name="ck_gda_review_comments_body",
        ),
    )
    op.create_index(
        "ix_gda_review_comments_assoc_created",
        "gda_review_comments",
        ["association_id", "created_at"],
    )
    op.create_index(
        "ix_gda_review_comments_parent_id",
        "gda_review_comments",
        ["parent_id"],
    )
    op.create_index(
        "ix_gda_review_comments_author_id",
        "gda_review_comments",
        ["author_id"],
    )

    op.create_table(
        "user_identities",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column(
            "user_id",
            sa.BigInteger(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("subject", sa.String(length=255), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=True),
        sa.Column(
            "external_metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=True,
        ),
        sa.Column(
            "linked_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "provider IN ('gene_curator', 'orcid')",
            name="ck_user_identities_provider",
        ),
        sa.UniqueConstraint("provider", "subject", name="uq_user_identities_provider_subject"),
    )
    op.create_index("ix_user_identities_user_id", "user_identities", ["user_id"])


def downgrade() -> None:
    comments, identities = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT (SELECT count(*) FROM gda_review_comments),"
                " (SELECT count(*) FROM user_identities)"
            )
        )
        .one()
    )
    if comments or identities:
        raise RuntimeError(
            f"cannot downgrade 0033: it would delete {comments} review comments and"
            f" {identities} linked accounts"
        )
    op.drop_index("ix_user_identities_user_id", table_name="user_identities")
    op.drop_table("user_identities")

    op.drop_index("ix_gda_review_comments_author_id", table_name="gda_review_comments")
    op.drop_index("ix_gda_review_comments_parent_id", table_name="gda_review_comments")
    op.drop_index("ix_gda_review_comments_assoc_created", table_name="gda_review_comments")
    op.drop_table("gda_review_comments")
