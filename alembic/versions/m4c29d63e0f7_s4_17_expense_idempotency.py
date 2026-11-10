"""Add tenant-scoped expense idempotency keys.

Revision ID: m4c29d63e0f7
Revises: l3b18c52d9e6
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "m4c29d63e0f7"
down_revision = "l3b18c52d9e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "expense",
        sa.Column("idempotency_key", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_unique_constraint(
        "uq_expense_tenant_idempotency",
        "expense",
        ["tenant_id", "idempotency_key"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_expense_tenant_idempotency", "expense", type_="unique"
    )
    op.drop_column("expense", "idempotency_key")
