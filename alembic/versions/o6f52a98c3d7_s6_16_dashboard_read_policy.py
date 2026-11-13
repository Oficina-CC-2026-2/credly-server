"""Allow scoped super-admin aggregate reads on trips and receipts.

Revision ID: o6f52a98c3d7
Revises: n5d41f87b2c6
"""
from alembic import op

revision = "o6f52a98c3d7"
down_revision = "n5d41f87b2c6"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("trip", "receipt"):
        op.execute(
            f"CREATE POLICY {table}_super_admin_read ON {table} FOR SELECT "
            "USING (current_setting('app.rls_bypass', true) = 'on')"
        )


def downgrade():
    for table in ("trip", "receipt"):
        op.execute(f"DROP POLICY {table}_super_admin_read ON {table}")
