"""Initial authentication persistence.

Revision ID: c992159ff359
"""
from alembic import op
import sqlalchemy as sa

revision = "c992159ff359"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    role = sa.Enum("super_admin", "admin", "financeiro", "colaborador", name="user_role")
    op.create_table(
        "tenants",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("cnpj", sa.String(14), nullable=False),
        sa.Column("plan", sa.String(50), server_default="free", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("cnpj"),
    )
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("password_hash", sa.String(512), nullable=False),
        sa.Column("role", role, nullable=False),
        sa.Column("cpf", sa.String(11)),
        sa.Column("phone", sa.String(20)),
        sa.Column("department", sa.String(100)),
        sa.Column("manager_id", sa.Uuid()),
        sa.Column("pix_key", sa.String(255)),
        sa.Column("pix_key_type", sa.String(20)),
        sa.Column("is_active", sa.Boolean(), server_default="true", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "(role = 'super_admin' AND tenant_id IS NULL) OR "
            "(role != 'super_admin' AND tenant_id IS NOT NULL)",
            name="ck_users_role_tenant",
        ),
        sa.ForeignKeyConstraint(["manager_id"], ["users.id"]),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_users_tenant_id", "users", ["tenant_id"])
    op.create_index(
        "uq_users_tenant_email", "users",
        ["tenant_id", sa.text("lower(trim(email))")], unique=True,
    )


def downgrade() -> None:
    op.drop_index("uq_users_tenant_email", table_name="users")
    op.drop_index("ix_users_tenant_id", table_name="users")
    op.drop_table("users")
    op.drop_table("tenants")
    sa.Enum(name="user_role").drop(op.get_bind(), checkfirst=True)
