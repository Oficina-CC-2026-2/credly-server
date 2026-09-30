"""Create tenant invitations and activation status.

Revision ID: e6a41f07c2b9
Revises: d5f30b82e714
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "e6a41f07c2b9"
down_revision = "d5f30b82e714"
branch_labels = None
depends_on = None

invitation_status = postgresql.ENUM(
    "pending", "accepted", "expired", "revoked",
    name="invitation_status", create_type=False,
)


def upgrade() -> None:
    op.add_column("tenant", sa.Column("status", sa.String(20), nullable=False,
                                      server_default="pendente"))
    op.create_check_constraint("chk_tenant_status", "tenant",
                               "status IN ('pendente', 'ativo')")
    invitation_status.create(op.get_bind(), checkfirst=True)
    op.create_table(
        "invitation",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("tenant_id", sa.UUID(), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("status", invitation_status, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenant.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("token_hash", name="uq_invitation_token_hash"),
    )
    op.create_index("ix_invitation_tenant_email", "invitation", ["tenant_id", "email"])
    op.create_index("ix_invitation_tenant_status", "invitation", ["tenant_id", "status"])
    op.execute("GRANT ALL PRIVILEGES ON invitation TO api_user")
    op.execute("ALTER TABLE invitation ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE invitation FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY invitation_tenant_or_token_isolation ON invitation FOR ALL
        USING (
            tenant_id::text = current_setting('app.current_tenant', true)
            OR token_hash = current_setting('app.current_invitation_token', true)
        )
        WITH CHECK (tenant_id::text = current_setting('app.current_tenant', true))
    """)


def downgrade() -> None:
    op.execute("DROP POLICY IF EXISTS invitation_tenant_or_token_isolation ON invitation")
    op.drop_index("ix_invitation_tenant_status", table_name="invitation")
    op.drop_index("ix_invitation_tenant_email", table_name="invitation")
    op.drop_table("invitation")
    invitation_status.drop(op.get_bind(), checkfirst=True)
    op.drop_constraint("chk_tenant_status", "tenant", type_="check")
    op.drop_column("tenant", "status")
