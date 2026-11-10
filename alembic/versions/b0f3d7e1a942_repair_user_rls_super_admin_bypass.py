"""Repair the explicit super-admin RLS bypass on user.

Revision ID: b0f3d7e1a942
Revises: 8d51ac87f390
"""
from alembic import op


revision = "b0f3d7e1a942"
down_revision = "8d51ac87f390"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Some existing databases applied the original S1-07 policy before the
    # explicit bypass was added to its historical migration. Repair them with
    # a new immutable migration.
    op.execute('DROP POLICY IF EXISTS tenant_isolation_policy ON "user"')
    op.execute('''
        CREATE POLICY tenant_isolation_policy ON "user"
        AS PERMISSIVE FOR ALL
        USING (
            current_setting('app.rls_bypass', true) = 'on'
            OR tenant_id::text = current_setting('app.current_tenant', true)
        )
        WITH CHECK (
            current_setting('app.rls_bypass', true) = 'on'
            OR tenant_id::text = current_setting('app.current_tenant', true)
        )
    ''')


def downgrade() -> None:
    op.execute('DROP POLICY IF EXISTS tenant_isolation_policy ON "user"')
    op.execute('''
        CREATE POLICY tenant_isolation_policy ON "user"
        AS PERMISSIVE FOR ALL
        USING (tenant_id::text = current_setting('app.current_tenant', true))
        WITH CHECK (tenant_id::text = current_setting('app.current_tenant', true))
    ''')
