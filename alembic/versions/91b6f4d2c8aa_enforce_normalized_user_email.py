"""Enforce case-insensitive e-mail uniqueness per tenant.

Revision ID: 91b6f4d2c8aa
Revises: 7a8c9d0e1f23
"""
from alembic import op


revision = "91b6f4d2c8aa"
down_revision = "7a8c9d0e1f23"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute('''
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM "user"
                GROUP BY tenant_id, lower(btrim(email))
                HAVING count(*) > 1
            ) THEN
                RAISE EXCEPTION
                    'Duplicate normalized user e-mails found. Resolve duplicates before applying migration 91b6f4d2c8aa.';
            END IF;
        END
        $$;
    ''')
    op.execute('UPDATE "user" SET email = lower(btrim(email));')
    op.execute('''
        CREATE UNIQUE INDEX uq_user_tenant_email_normalized
        ON "user" (tenant_id, lower(btrim(email)))
        WHERE tenant_id IS NOT NULL;
    ''')
    op.execute('''
        CREATE UNIQUE INDEX uq_user_global_email_normalized
        ON "user" (lower(btrim(email)))
        WHERE tenant_id IS NULL;
    ''')


def downgrade() -> None:
    op.execute('DROP INDEX IF EXISTS uq_user_global_email_normalized;')
    op.execute('DROP INDEX IF EXISTS uq_user_tenant_email_normalized;')
