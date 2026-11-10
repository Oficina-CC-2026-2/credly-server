"""Add target role to invitations.

Revision ID: f7b52a18d3c0
Revises: e6a41f07c2b9
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f7b52a18d3c0"
down_revision = "e6a41f07c2b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "invitation",
        sa.Column("role", postgresql.ENUM(name="user_role", create_type=False), nullable=False,
                  server_default="admin"),
    )
    op.alter_column("invitation", "role", server_default=None)


def downgrade() -> None:
    op.drop_column("invitation", "role")
