"""Grant expense-category access to the RLS-restricted API role.

Revision ID: i0e85d41a6f3
Revises: h9d74c30f5e2
"""
from alembic import op

revision = "i0e85d41a6f3"
down_revision = "h9d74c30f5e2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON expense_category TO api_user")


def downgrade() -> None:
    op.execute("REVOKE SELECT, INSERT, UPDATE, DELETE ON expense_category FROM api_user")
