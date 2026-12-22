"""Store refresh tokens as SHA-256 hashes; drop the unused refresh_tokens table.

Existing values are hashed in place, so signed-in users keep their session. A hash cannot be
turned back into a token: the downgrade clears it, and those users sign in again when their
access token expires.

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-22
"""

import sqlalchemy as sa

from alembic import op

revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "UPDATE users "
        "SET refresh_token = encode(sha256(convert_to(refresh_token, 'UTF8')), 'hex') "
        "WHERE refresh_token IS NOT NULL"
    )
    op.execute("DROP TABLE IF EXISTS refresh_tokens")


def downgrade() -> None:
    op.create_table(
        "refresh_tokens",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("family_id", sa.String(36), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("is_revoked", sa.Boolean(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_refresh_tokens_family_id", "refresh_tokens", ["family_id"])
    op.create_index("ix_refresh_tokens_token_hash", "refresh_tokens", ["token_hash"], unique=True)
    op.execute("UPDATE users SET refresh_token = NULL WHERE refresh_token IS NOT NULL")
