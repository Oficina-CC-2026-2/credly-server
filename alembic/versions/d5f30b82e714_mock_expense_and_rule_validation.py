"""Mock expense fields and validate S3-11 rules.

Revision ID: d5f30b82e714
Revises: c4e29a71d603
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "d5f30b82e714"
down_revision = "c4e29a71d603"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Only non-reimbursable rules omit a monetary threshold.
    op.drop_constraint("chk_policy_rule_value_positive", "policy_rule", type_="check")
    op.alter_column("policy_rule", "valor", existing_type=sa.Numeric(14, 2), nullable=True)
    op.create_check_constraint(
        "chk_policy_rule_value_by_type", "policy_rule",
        "(tipo = 'categoria_nao_reembolsavel' AND valor IS NULL) OR "
        "(tipo != 'categoria_nao_reembolsavel' AND valor > 0)",
    )
    op.create_index(
        "uq_reimbursement_policy_tenant_version", "reimbursement_policy",
        ["tenant_id", "versao"], unique=True,
    )
    op.create_table(
        "expense",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("trip_id", sa.UUID(), nullable=False),
        sa.Column("category_id", sa.UUID(), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("expense_date", sa.Date(), nullable=False),
        sa.Column("has_receipt", sa.Boolean(), nullable=False),
        sa.Column("policy_status", sa.String(20), nullable=True),
        sa.Column("policy_reasons", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.CheckConstraint("amount > 0", name="chk_expense_amount_positive"),
        sa.CheckConstraint(
            "policy_status IS NULL OR policy_status IN ('conforme', 'alerta', 'violacao')",
            name="chk_expense_policy_status",
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenant.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_expense_tenant_date", "expense", ["tenant_id", "expense_date"])
    op.create_index("ix_expense_tenant_trip", "expense", ["tenant_id", "trip_id"])
    op.execute("GRANT ALL PRIVILEGES ON expense TO api_user")
    op.execute("ALTER TABLE expense ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE expense FORCE ROW LEVEL SECURITY")
    op.execute('''
        CREATE POLICY expense_tenant_isolation ON expense FOR ALL
        USING (tenant_id::text = current_setting('app.current_tenant', true))
        WITH CHECK (tenant_id::text = current_setting('app.current_tenant', true))
    ''')


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS expense_tenant_isolation ON expense")
    op.drop_index("ix_expense_tenant_trip", table_name="expense")
    op.drop_index("ix_expense_tenant_date", table_name="expense")
    op.drop_table("expense")
    op.drop_index("uq_reimbursement_policy_tenant_version", table_name="reimbursement_policy")
    op.drop_constraint("chk_policy_rule_value_by_type", "policy_rule", type_="check")
    op.execute("DELETE FROM policy_rule WHERE tipo IN ('comprovante_obrigatorio', 'categoria_nao_reembolsavel')")
    op.alter_column("policy_rule", "valor", existing_type=sa.Numeric(14, 2), nullable=False)
    op.create_check_constraint("chk_policy_rule_value_positive", "policy_rule", "valor > 0")
