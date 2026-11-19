"""Password reset tokens and trip decision details.

Revision ID: r0c95e29f7b3
Revises: q9b84d18e6a2

- `password_reset_token`: single-use, hashed, 1 h tokens. Same RLS shape as
  `invitation`: a tenant sees its own rows, and the unauthenticated reset flow
  reaches exactly one row through `app.current_password_reset_token`.
- `trip.rejection_reason` and `trip.decided_by_user_id`: exposed by the trip API.
  Trips decided before this migration keep both NULL (no backfill from the Mongo
  audit trail), like `decided_at` in p8a73c07d5f1.
"""
from alembic import op
import sqlalchemy as sa


revision = "r0c95e29f7b3"
down_revision = "q9b84d18e6a2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("trip", sa.Column("rejection_reason", sa.String(500), nullable=True))
    op.add_column("trip", sa.Column("decided_by_user_id", sa.UUID(), nullable=True))

    op.create_table(
        "password_reset_token",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["tenant_id", "user_id"], ["user.tenant_id", "user.id"],
            name="fk_password_reset_tenant_user", ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash", name="uq_password_reset_token_hash"),
    )
    op.create_index("ix_password_reset_tenant_user", "password_reset_token",
                    ["tenant_id", "user_id"])
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON password_reset_token TO api_user")
    op.execute("ALTER TABLE password_reset_token ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE password_reset_token FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY password_reset_token_tenant_or_token_isolation ON password_reset_token FOR ALL
        USING (
            tenant_id::text = current_setting('app.current_tenant', true)
            OR token_hash = current_setting('app.current_password_reset_token', true)
        )
        WITH CHECK (tenant_id::text = current_setting('app.current_tenant', true))
    """)


def downgrade() -> None:
    op.execute(
        "DROP POLICY IF EXISTS password_reset_token_tenant_or_token_isolation "
        "ON password_reset_token"
    )
    op.drop_index("ix_password_reset_tenant_user", table_name="password_reset_token")
    op.drop_table("password_reset_token")
    op.drop_column("trip", "decided_by_user_id")
    op.drop_column("trip", "rejection_reason")
