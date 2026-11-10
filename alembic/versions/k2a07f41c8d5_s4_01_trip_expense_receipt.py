"""Create the canonical Sprint 4 trip, expense and receipt data model.

Revision ID: k2a07f41c8d5
Revises: j1f96e52b7a4
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "k2a07f41c8d5"
down_revision = "j1f96e52b7a4"
branch_labels = None
depends_on = None


def _enable_tenant_rls(table: str) -> None:
    op.execute(f'ALTER TABLE "{table}" ENABLE ROW LEVEL SECURITY')
    op.execute(f'ALTER TABLE "{table}" FORCE ROW LEVEL SECURITY')
    op.execute(
        f'''CREATE POLICY {table}_tenant_isolation ON "{table}" FOR ALL
        USING (tenant_id::text = current_setting('app.current_tenant', true))
        WITH CHECK (tenant_id::text = current_setting('app.current_tenant', true))'''
    )


def upgrade() -> None:
    trip_status = postgresql.ENUM("aberta", "encerrada", name="trip_status")
    receipt_ocr_status = postgresql.ENUM(
        "pendente", "processando", "concluido", "falhou", name="receipt_ocr_status"
    )
    op.create_table(
        "trip",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("origin_city", sa.String(150), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column(
            "status",
            trip_status,
            server_default=sa.text("'aberta'::trip_status"),
            nullable=False,
        ),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "end_date IS NULL OR end_date >= start_date",
            name="chk_trip_end_not_before_start",
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenant.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_trip_tenant_user", "trip", ["tenant_id", "user_id"])
    op.create_index("ix_trip_tenant_status", "trip", ["tenant_id", "status"])

    op.add_column(
        "expense",
        sa.Column("status", sa.String(20), server_default="registrada", nullable=False),
    )
    # NOT VALID preserves compatibility with any legacy S3 mock rows while enforcing
    # both foreign keys for every new Sprint 4 expense.
    op.execute(
        'ALTER TABLE expense ADD CONSTRAINT expense_trip_id_fkey '
        'FOREIGN KEY (trip_id) REFERENCES trip(id) ON DELETE CASCADE NOT VALID'
    )
    op.execute(
        'ALTER TABLE expense ADD CONSTRAINT expense_category_id_fkey '
        'FOREIGN KEY (category_id) REFERENCES expense_category(id) ON DELETE RESTRICT NOT VALID'
    )

    op.create_table(
        "receipt",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("expense_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("object_key", sa.String(1024), nullable=False),
        sa.Column(
            "ocr_status",
            receipt_ocr_status,
            server_default=sa.text("'pendente'::receipt_ocr_status"),
            nullable=False,
        ),
        sa.Column("mongo_ref_id", sa.String(255), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenant.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["expense_id"], ["expense.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "expense_id", name="uq_receipt_tenant_expense"),
    )
    op.create_index(
        "ix_receipt_tenant_expense", "receipt", ["tenant_id", "expense_id"]
    )
    op.create_index(
        "ix_receipt_tenant_ocr_status", "receipt", ["tenant_id", "ocr_status"]
    )

    for table in ("trip", "expense", "receipt"):
        if table != "expense":
            op.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON "{table}" TO api_user')
        # Reapplying ENABLE/FORCE is idempotent and documents the S4-01 invariant
        # even though expense first received its policy in S3-12.
        if table == "expense":
            op.execute('ALTER TABLE "expense" ENABLE ROW LEVEL SECURITY')
            op.execute('ALTER TABLE "expense" FORCE ROW LEVEL SECURITY')
            continue
        _enable_tenant_rls(table)


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS receipt_tenant_isolation ON receipt")
    op.drop_table("receipt")
    op.drop_constraint("expense_category_id_fkey", "expense", type_="foreignkey")
    op.drop_constraint("expense_trip_id_fkey", "expense", type_="foreignkey")
    op.drop_column("expense", "status")
    op.execute("DROP POLICY IF EXISTS trip_tenant_isolation ON trip")
    op.drop_table("trip")

    postgresql.ENUM(name="receipt_ocr_status").drop(op.get_bind(), checkfirst=True)
    postgresql.ENUM(name="trip_status").drop(op.get_bind(), checkfirst=True)
