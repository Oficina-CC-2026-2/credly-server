"""Add user.token_version to invalidate sessions on security events.

Revision ID: t8e2e5a4c9d1
Revises: s1d06fa3b7e5

`token_version` goes into every access and refresh token (claim `tv`). It is
bumped when the password is reset, the user is deactivated or anonymized and the
role changes; a token carrying an older version is refused by the auth dependency
and by `POST /auth/refresh`. Existing rows start at 0, which matches tokens issued
before this migration (they have no `tv` claim and are read as 0).
"""
from alembic import op
import sqlalchemy as sa


revision = "t8e2e5a4c9d1"
down_revision = "s1d06fa3b7e5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "user",
        sa.Column("token_version", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )


def downgrade() -> None:
    op.drop_column("user", "token_version")
