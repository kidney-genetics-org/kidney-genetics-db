"""Vacuum system_logs early, so that the space of deleted logs is reused

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-28

Log retention deletes many rows a day. With the default thresholds autovacuum came days apart and
the table grew to 1.9 GB for 32 MB of logs (#662). Only storage settings change, no data.
"""

from alembic import op

revision = "0039"
down_revision = "0038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE system_logs SET "
        "(autovacuum_vacuum_scale_factor = 0.02, autovacuum_vacuum_threshold = 1000)"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE system_logs RESET "
        "(autovacuum_vacuum_scale_factor, autovacuum_vacuum_threshold)"
    )
