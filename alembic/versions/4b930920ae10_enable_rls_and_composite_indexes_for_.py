"""Enable RLS and composite indexes for tenant_id

Revision ID: 4b930920ae10
Revises: 01f7c6e35262
Create Date: 2026-09-10 13:41:14.010302

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '4b930920ae10'
down_revision: Union[str, None] = '01f7c6e35262'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Habilitar RLS e Forçar para o Owner (garantindo que o usuário da API também seja restrito)
    op.execute('ALTER TABLE "user" ENABLE ROW LEVEL SECURITY;')
    op.execute('ALTER TABLE "user" FORCE ROW LEVEL SECURITY;')

    # 1.1 Criar o usuário de API restrito (sem bypassrls) caso não exista
    op.execute('''
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'api_user') THEN
                CREATE ROLE api_user LOGIN;
            END IF;
        END
        $$;
    ''')
    op.execute('GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO api_user;')
    op.execute('GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO api_user;')
    
    # 2. Criar a Policy baseada na variável de sessão do PostgreSQL
    # current_setting(..., true) retorna NULL se a variável não estiver setada, bloqueando o acesso.
    op.execute('''
        CREATE POLICY tenant_isolation_policy ON "user"
        AS PERMISSIVE FOR ALL
        USING (tenant_id::text = current_setting('app.current_tenant', true))
        WITH CHECK (tenant_id::text = current_setting('app.current_tenant', true));
    ''')

    # 3. Criar o índice composto otimizado para Multi-tenant
    # A ordem (tenant_id, email) é crítica, pois o tenant_id será usado em 100% das queries.
    op.create_index('ix_user_tenant_email', 'user', ['tenant_id', 'email'])
    op.create_index('ix_user_tenant_role', 'user', ['tenant_id', 'role'])


def downgrade() -> None:
    op.drop_index('ix_user_tenant_role', table_name='user')
    op.drop_index('ix_user_tenant_email', table_name='user')
    op.execute('DROP POLICY IF EXISTS tenant_isolation_policy ON "user";')
    op.execute('ALTER TABLE "user" NO FORCE ROW LEVEL SECURITY;')
    op.execute('ALTER TABLE "user" DISABLE ROW LEVEL SECURITY;')
