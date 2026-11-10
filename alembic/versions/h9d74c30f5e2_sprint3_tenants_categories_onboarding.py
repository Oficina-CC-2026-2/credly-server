from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
revision = 'h9d74c30f5e2'
down_revision = 'g8c63b29e4d1'
branch_labels = None
depends_on = None

def upgrade():
    op.drop_constraint('chk_tenant_status', 'tenant', type_='check')
    op.create_check_constraint('chk_tenant_status', 'tenant', "status IN ('pendente', 'ativo', 'suspenso')")
    op.add_column('tenant', sa.Column('onboarding_progress', sa.JSON(), nullable=True))
    op.add_column('tenant', sa.Column('onboarding_completed', sa.Boolean(), server_default=sa.text('false'), nullable=False))
    op.create_table('expense_category', sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True), sa.Column('tenant_id', postgresql.UUID(as_uuid=True), sa.ForeignKey('tenant.id', ondelete='CASCADE'), nullable=False), sa.Column('name', sa.String(100), nullable=False), sa.Column('active', sa.Boolean(), server_default=sa.text('true'), nullable=False), sa.UniqueConstraint('tenant_id','name',name='uq_expense_category_tenant_name'))
    op.create_index('ix_expense_category_tenant_id','expense_category',['tenant_id','id'])
    op.execute('ALTER TABLE expense_category ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE expense_category FORCE ROW LEVEL SECURITY')
    op.execute("CREATE POLICY expense_category_tenant_isolation ON expense_category USING (tenant_id::text = current_setting('app.current_tenant', true)) WITH CHECK (tenant_id::text = current_setting('app.current_tenant', true))")

def downgrade():
    op.drop_table('expense_category')
    op.drop_column('tenant','onboarding_completed'); op.drop_column('tenant','onboarding_progress')
    op.drop_constraint('chk_tenant_status','tenant',type_='check'); op.create_check_constraint('chk_tenant_status','tenant',"status IN ('pendente','ativo')")
