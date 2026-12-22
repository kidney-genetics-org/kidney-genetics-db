"""Store full Gene Curator structured evidence rows and score trace on associations.

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-03
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "gene_disease_associations",
        sa.Column("evidence_data", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_check_constraint(
        "ck_gda_evidence_data_object",
        "gene_disease_associations",
        "evidence_data IS NULL OR jsonb_typeof(evidence_data) = 'object'",
    )


def downgrade() -> None:
    blocking = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT count(*) FROM gene_disease_associations WHERE evidence_data IS NOT NULL"
            )
        )
        .scalar_one()
    )
    if blocking:
        raise RuntimeError(f"cannot downgrade 0032: {blocking} records carry structured evidence")
    op.drop_constraint("ck_gda_evidence_data_object", "gene_disease_associations", type_="check")
    op.drop_column("gene_disease_associations", "evidence_data")
