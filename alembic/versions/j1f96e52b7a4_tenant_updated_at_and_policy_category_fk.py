"""Finalize tenant and policy/category persistence contracts.

Revision ID: j1f96e52b7a4
Revises: i0e85d41a6f3
"""
from alembic import op
import sqlalchemy as sa

revision = "j1f96e52b7a4"
down_revision = "i0e85d41a6f3"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenant",
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    op.execute(
        "DELETE FROM policy_rule WHERE category_id NOT IN (SELECT id FROM expense_category)"
    )
    op.execute(
        "DELETE FROM reimbursement_policy WHERE id NOT IN (SELECT policy_id FROM policy_rule)"
    )
    op.create_foreign_key(
        "policy_rule_category_id_fkey",
        "policy_rule",
        "expense_category",
        ["category_id"],
        ["id"],
        ondelete="RESTRICT",
    )


def downgrade() -> None:
    op.drop_constraint("policy_rule_category_id_fkey", "policy_rule", type_="foreignkey")
    op.drop_column("tenant", "updated_at")
