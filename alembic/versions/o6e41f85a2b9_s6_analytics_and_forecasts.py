"""Add Trip approval metadata and CategorySpendForecast table for Sprint 6 Analytics.

Revision ID: o6e41f85a2b9
Revises: n5d30e74f1a8
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "o6e41f85a2b9"
down_revision = "n5d30e74f1a8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "trip",
        sa.Column("approval_status", sa.String(30), server_default="pendente", nullable=False),
    )
    op.add_column(
        "trip",
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "trip",
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
    )

    op.create_table(
        "category_spend_forecast",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("category_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("category_name", sa.String(100), nullable=False),
        sa.Column("forecast_month", sa.Date(), nullable=False),
        sa.Column("predicted_amount", sa.Numeric(14, 2), nullable=False),
        sa.Column(
            "method",
            sa.String(50),
            server_default="weighted_moving_average",
            nullable=False,
        ),
        sa.Column(
            "window_months",
            sa.Integer(),
            server_default="6",
            nullable=False,
        ),
        sa.Column(
            "calculated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint("predicted_amount >= 0", name="chk_forecast_amount_non_negative"),
        sa.CheckConstraint("window_months > 0", name="chk_forecast_window_positive"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenant.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "category_id"],
            ["expense_category.tenant_id", "expense_category.id"],
            name="fk_forecast_tenant_category",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id",
            "category_id",
            "forecast_month",
            name="uq_forecast_tenant_category_month",
        ),
    )
    op.create_index(
        "ix_forecast_tenant_month",
        "category_spend_forecast",
        ["tenant_id", "forecast_month"],
    )
    op.execute('GRANT SELECT, INSERT, UPDATE, DELETE ON "category_spend_forecast" TO api_user')
    op.execute('ALTER TABLE "category_spend_forecast" ENABLE ROW LEVEL SECURITY')
    op.execute('ALTER TABLE "category_spend_forecast" FORCE ROW LEVEL SECURITY')
    op.execute(
        '''CREATE POLICY category_spend_forecast_tenant_isolation ON "category_spend_forecast" FOR ALL
        USING (tenant_id::text = current_setting('app.current_tenant', true))
        WITH CHECK (tenant_id::text = current_setting('app.current_tenant', true))'''
    )


def downgrade() -> None:
    op.execute(
        "DROP POLICY IF EXISTS category_spend_forecast_tenant_isolation ON category_spend_forecast"
    )
    op.drop_index("ix_forecast_tenant_month", table_name="category_spend_forecast")
    op.drop_table("category_spend_forecast")
    op.drop_column("trip", "approved_at")
    op.drop_column("trip", "closed_at")
    op.drop_column("trip", "approval_status")
