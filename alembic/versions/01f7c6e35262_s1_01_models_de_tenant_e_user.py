"""S1-01: models de tenant e user

Revision ID: 01f7c6e35262
Revises: c992159ff359
Create Date: 2026-09-10 10:30:05.518101

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '01f7c6e35262'
down_revision: Union[str, None] = 'c992159ff359'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_index('uq_users_tenant_email', table_name='users')
    op.drop_index('ix_users_tenant_id', table_name='users')
    op.rename_table('tenants', 'tenant')
    op.rename_table('users', 'user')
    op.alter_column('tenant', 'name', existing_type=sa.String(255), type_=sa.String(200))
    op.alter_column('user', 'name', existing_type=sa.String(255), type_=sa.String(200))
    op.alter_column('user', 'email', existing_type=sa.String(320), type_=sa.String(255))
    op.alter_column('user', 'password_hash', new_column_name='hashed_password',
                    existing_type=sa.String(512), type_=sa.String(255))
    op.execute('ALTER TABLE "user" RENAME CONSTRAINT ck_users_role_tenant TO chk_user_tenant_id_by_role')
    op.create_unique_constraint('uq_user_tenant_email', 'user', ['tenant_id', 'email'])


def downgrade() -> None:
    op.drop_constraint('uq_user_tenant_email', 'user', type_='unique')
    op.execute('ALTER TABLE "user" RENAME CONSTRAINT chk_user_tenant_id_by_role TO ck_users_role_tenant')
    op.alter_column('user', 'hashed_password', new_column_name='password_hash',
                    existing_type=sa.String(255), type_=sa.String(512))
    op.alter_column('user', 'email', existing_type=sa.String(255), type_=sa.String(320))
    op.alter_column('user', 'name', existing_type=sa.String(200), type_=sa.String(255))
    op.alter_column('tenant', 'name', existing_type=sa.String(200), type_=sa.String(255))
    op.rename_table('user', 'users')
    op.rename_table('tenant', 'tenants')
    op.create_index('ix_users_tenant_id', 'users', ['tenant_id'])
    op.create_index(
        'uq_users_tenant_email', 'users',
        ['tenant_id', sa.text('lower(trim(email))')], unique=True,
    )
