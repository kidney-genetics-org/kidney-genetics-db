"""Add query indexes to system_logs

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-03

Supports admin log listing/filtering, log retention cleanup, and request_id lookup
without sequential scans on system_logs.
"""

import sqlalchemy as sa

from alembic import op

revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_system_logs_timestamp_desc",
        "system_logs",
        [sa.text("timestamp DESC")],
    )
    op.create_index(
        "ix_system_logs_level_timestamp_desc",
        "system_logs",
        ["level", sa.text("timestamp DESC")],
    )
    op.create_index(
        "ix_system_logs_request_id",
        "system_logs",
        ["request_id"],
        postgresql_where=sa.text("request_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_system_logs_request_id", table_name="system_logs")
    op.drop_index("ix_system_logs_level_timestamp_desc", table_name="system_logs")
    op.drop_index("ix_system_logs_timestamp_desc", table_name="system_logs")
