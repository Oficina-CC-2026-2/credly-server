"""Record manual OCR corrections in the same transaction as the expense.

Revision ID: n5d41f87b2c6
Revises: m4c29d63e0f7
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "n5d41f87b2c6"
down_revision = "m4c29d63e0f7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "expense_ocr_correction",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("expense_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("corrected_by", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("corrected_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("before_values", sa.JSON(), nullable=False),
        sa.Column("after_values", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "expense_id"],
            ["expense.tenant_id", "expense.id"],
            name="fk_ocr_correction_tenant_expense",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_ocr_correction_tenant_expense", "expense_ocr_correction", ["tenant_id", "expense_id"])
    op.execute("ALTER TABLE expense_ocr_correction ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE expense_ocr_correction FORCE ROW LEVEL SECURITY")
    op.execute(
        """CREATE POLICY expense_ocr_correction_tenant ON expense_ocr_correction
        USING (tenant_id::text = current_setting('app.current_tenant', true))
        WITH CHECK (tenant_id::text = current_setting('app.current_tenant', true))"""
    )
    op.execute("GRANT SELECT, INSERT ON expense_ocr_correction TO api_user")


def downgrade() -> None:
    op.drop_table("expense_ocr_correction")
