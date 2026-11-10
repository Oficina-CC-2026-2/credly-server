"""mock S3-09: reimbursement policy and rules

Revision ID: 8d51ac87f390
Revises: 91b6f4d2c8aa
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "8d51ac87f390"
down_revision: Union[str, None] = "91b6f4d2c8aa"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


policy_rule_type = postgresql.ENUM(
    "limite_por_despesa",
    "limite_por_dia",
    "teto_por_viagem",
    name="policy_rule_type",
    create_type=False,
)


def upgrade() -> None:
    policy_rule_type.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "reimbursement_policy",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("nome", sa.String(length=200), nullable=False),
        sa.Column("versao", sa.Integer(), nullable=False),
        sa.Column("vigente_desde", sa.Date(), nullable=False),
        sa.Column("ativa", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "versao > 0", name="chk_reimbursement_policy_version_positive"
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenant.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_reimbursement_policy_tenant_id",
        "reimbursement_policy",
        ["tenant_id", "id"],
    )
    op.create_index(
        "uq_reimbursement_policy_one_active_per_tenant",
        "reimbursement_policy",
        ["tenant_id"],
        unique=True,
        postgresql_where=sa.text("ativa = true"),
    )

    op.create_table(
        "policy_rule",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("policy_id", sa.UUID(), nullable=False),
        # Mock S3-09: a FK será ligada quando a tabela de categorias for integrada.
        sa.Column("category_id", sa.UUID(), nullable=False),
        sa.Column("tipo", policy_rule_type, nullable=False),
        sa.Column("valor", sa.Numeric(precision=14, scale=2), nullable=False),
        sa.Column("unidade", sa.String(length=3), nullable=False),
        sa.CheckConstraint("valor > 0", name="chk_policy_rule_value_positive"),
        sa.CheckConstraint("unidade = 'BRL'", name="chk_policy_rule_unit_brl"),
        sa.ForeignKeyConstraint(
            ["policy_id"], ["reimbursement_policy.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_policy_rule_policy_id", "policy_rule", ["policy_id", "id"]
    )

    op.execute("GRANT ALL PRIVILEGES ON reimbursement_policy, policy_rule TO api_user")
    op.execute("ALTER TABLE reimbursement_policy ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE reimbursement_policy FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE policy_rule ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE policy_rule FORCE ROW LEVEL SECURITY")
    op.execute(
        """
        CREATE POLICY reimbursement_policy_tenant_isolation
        ON reimbursement_policy FOR ALL
        USING (tenant_id::text = current_setting('app.current_tenant', true))
        WITH CHECK (tenant_id::text = current_setting('app.current_tenant', true))
        """
    )
    op.execute(
        """
        CREATE POLICY policy_rule_tenant_isolation
        ON policy_rule FOR ALL
        USING (EXISTS (
            SELECT 1 FROM reimbursement_policy p
            WHERE p.id = policy_rule.policy_id
              AND p.tenant_id::text = current_setting('app.current_tenant', true)
        ))
        WITH CHECK (EXISTS (
            SELECT 1 FROM reimbursement_policy p
            WHERE p.id = policy_rule.policy_id
              AND p.tenant_id::text = current_setting('app.current_tenant', true)
        ))
        """
    )


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS policy_rule_tenant_isolation ON policy_rule")
    op.execute(
        "DROP POLICY IF EXISTS reimbursement_policy_tenant_isolation "
        "ON reimbursement_policy"
    )
    op.drop_index("ix_policy_rule_policy_id", table_name="policy_rule")
    op.drop_table("policy_rule")
    op.drop_index(
        "uq_reimbursement_policy_one_active_per_tenant",
        table_name="reimbursement_policy",
    )
    op.drop_index(
        "ix_reimbursement_policy_tenant_id", table_name="reimbursement_policy"
    )
    op.drop_table("reimbursement_policy")
    policy_rule_type.drop(op.get_bind(), checkfirst=True)
