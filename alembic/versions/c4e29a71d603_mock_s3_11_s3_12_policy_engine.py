"""Mock S3-11/S3-12 rule types and expense evaluation fields.

Revision ID: c4e29a71d603
Revises: b0f3d7e1a942
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "c4e29a71d603"
down_revision = "b0f3d7e1a942"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # S3-11 adds receipt-required and non-reimbursable category rules.
    # PostgreSQL requires new enum labels to be committed before a later
    # migration can use them in constraints or data.
    with op.get_context().autocommit_block():
        op.execute(
            "ALTER TYPE policy_rule_type "
            "ADD VALUE IF NOT EXISTS 'comprovante_obrigatorio'"
        )
        op.execute(
            "ALTER TYPE policy_rule_type "
            "ADD VALUE IF NOT EXISTS 'categoria_nao_reembolsavel'"
        )


def downgrade() -> None:
    # PostgreSQL does not safely remove enum labels while dependent rows/types exist.
    pass
