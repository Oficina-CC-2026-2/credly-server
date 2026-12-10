"""Add payment batches, trip payment state and accounting issuer data.

Revision ID: p9a41d72e6c3
Revises: u9f4a7c1d2e8

- `trip.payment_status` (enum payment_status, NULL while the trip is not approved) with a
  CHECK that only approved trips carry it; already approved trips start as `pendente`.
- `expense.issuer_cnpj` (14 digits) for the accounting export.
- `payment_batch` and `payment_batch_trip`, both under FORCE ROW LEVEL SECURITY by tenant; a
  partial unique index keeps a trip in a single active batch.

RLS: `trip` has FORCE ROW LEVEL SECURITY, so the backfill sets `app.current_tenant`
(transaction-local) for each tenant and updates through the normal policy; a plain UPDATE would
silently touch zero rows unless the migration role is a superuser or has BYPASSRLS. The setting is
cleared at the end so later migrations in the same transaction do not inherit it.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = "p9a41d72e6c3"
down_revision = "u9f4a7c1d2e8"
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
    op.execute(f'GRANT SELECT, INSERT, UPDATE, DELETE ON "{table}" TO api_user')


def upgrade() -> None:
    payment_status = postgresql.ENUM(
        "pendente", "em_lote", "paga", "falhou", name="payment_status"
    )
    payment_status.create(op.get_bind(), checkfirst=True)
    status_type = postgresql.ENUM(
        "pendente",
        "em_lote",
        "paga",
        "falhou",
        name="payment_status",
        create_type=False,
    )

    op.add_column("trip", sa.Column("payment_status", status_type, nullable=True))
    bind = op.get_bind()
    tenant_ids = [str(t) for t in bind.execute(sa.text("SELECT id FROM tenant")).scalars()]
    for tenant_id in tenant_ids:
        bind.execute(
            sa.text("SELECT set_config('app.current_tenant', :tenant_id, true)"),
            {"tenant_id": tenant_id},
        )
        bind.execute(
            sa.text(
                "UPDATE trip SET payment_status = 'pendente'::payment_status "
                "WHERE tenant_id = CAST(:tenant_id AS uuid) AND status = 'aprovada'"
            ),
            {"tenant_id": tenant_id},
        )
    bind.execute(sa.text("SELECT set_config('app.current_tenant', '', true)"))
    op.create_check_constraint(
        "chk_trip_payment_only_when_approved",
        "trip",
        "payment_status IS NULL OR status = 'aprovada'",
    )
    op.add_column("expense", sa.Column("issuer_cnpj", sa.String(14), nullable=True))
    op.create_check_constraint(
        "chk_expense_issuer_cnpj_length",
        "expense",
        "issuer_cnpj IS NULL OR length(issuer_cnpj) = 14",
    )

    op.create_table(
        "payment_batch",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "status",
            status_type,
            server_default=sa.text("'em_lote'::payment_status"),
            nullable=False,
        ),
        sa.Column("created_by_user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("payment_reference", sa.String(200), nullable=True),
        sa.Column("paid_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failure_reason", sa.String(500), nullable=True),
        sa.CheckConstraint(
            "status IN ('em_lote', 'paga', 'falhou')",
            name="chk_payment_batch_status",
        ),
        sa.CheckConstraint(
            "(status = 'em_lote' AND paid_at IS NULL AND payment_reference IS NULL "
            "AND paid_by_user_id IS NULL AND failed_at IS NULL AND failure_reason IS NULL) OR "
            "(status = 'paga' AND paid_at IS NOT NULL AND payment_reference IS NOT NULL "
            "AND paid_by_user_id IS NOT NULL AND failed_at IS NULL AND failure_reason IS NULL) OR "
            "(status = 'falhou' AND paid_at IS NULL AND payment_reference IS NULL "
            "AND paid_by_user_id IS NULL AND failed_at IS NOT NULL AND failure_reason IS NOT NULL)",
            name="chk_payment_batch_settlement_fields",
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenant.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "created_by_user_id"],
            ["user.tenant_id", "user.id"],
            name="fk_payment_batch_tenant_creator",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "paid_by_user_id"],
            ["user.tenant_id", "user.id"],
            name="fk_payment_batch_tenant_payer",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_payment_batch_tenant_id_id"),
    )
    op.create_index(
        "ix_payment_batch_tenant_created", "payment_batch", ["tenant_id", "created_at"]
    )
    op.create_index(
        "ix_payment_batch_tenant_status", "payment_batch", ["tenant_id", "status"]
    )

    op.create_table(
        "payment_batch_trip",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("batch_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("trip_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "amount >= 0", name="chk_payment_batch_trip_amount_non_negative"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "batch_id"],
            ["payment_batch.tenant_id", "payment_batch.id"],
            name="fk_payment_batch_trip_tenant_batch",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "trip_id"],
            ["trip.tenant_id", "trip.id"],
            name="fk_payment_batch_trip_tenant_trip",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id", "batch_id", "trip_id", name="uq_payment_batch_trip_membership"
        ),
    )
    op.create_index(
        "ix_payment_batch_trip_tenant_batch",
        "payment_batch_trip",
        ["tenant_id", "batch_id"],
    )
    op.create_index(
        "uq_payment_batch_trip_one_active",
        "payment_batch_trip",
        ["tenant_id", "trip_id"],
        unique=True,
        postgresql_where=sa.text("active = true"),
    )
    _enable_tenant_rls("payment_batch")
    _enable_tenant_rls("payment_batch_trip")


def downgrade() -> None:
    for table in ("payment_batch_trip", "payment_batch"):
        op.execute(f"DROP POLICY IF EXISTS {table}_tenant_isolation ON {table}")
    op.drop_table("payment_batch_trip")
    op.drop_table("payment_batch")
    op.drop_constraint("chk_expense_issuer_cnpj_length", "expense", type_="check")
    op.drop_column("expense", "issuer_cnpj")
    op.drop_constraint("chk_trip_payment_only_when_approved", "trip", type_="check")
    op.drop_column("trip", "payment_status")
    postgresql.ENUM(name="payment_status").drop(op.get_bind(), checkfirst=True)
