"""Add an explicit, request-scoped RLS bypass for super admins.

Revision ID: 7a8c9d0e1f23
Revises: 4b930920ae10
"""
from alembic import op


revision = "7a8c9d0e1f23"
down_revision = "4b930920ae10"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute('DROP POLICY tenant_isolation_policy ON "user";')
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
        );
    ''')


def downgrade() -> None:
    op.execute('DROP POLICY tenant_isolation_policy ON "user";')
    op.execute('''
        CREATE POLICY tenant_isolation_policy ON "user"
        AS PERMISSIVE FOR ALL
        USING (tenant_id::text = current_setting('app.current_tenant', true))
        WITH CHECK (tenant_id::text = current_setting('app.current_tenant', true));
    ''')
