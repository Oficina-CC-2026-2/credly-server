"""Store the imported collaborator name on invitations.

Revision ID: g8c63b29e4d1
Revises: f7b52a18d3c0
"""
from alembic import op
import sqlalchemy as sa

revision = "g8c63b29e4d1"
down_revision = "f7b52a18d3c0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("invitation", sa.Column("name", sa.String(200), nullable=True))


def downgrade() -> None:
    op.drop_column("invitation", "name")
