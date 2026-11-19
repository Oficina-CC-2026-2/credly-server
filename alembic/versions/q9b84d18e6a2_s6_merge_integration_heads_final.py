"""Join the three open heads left by the integration of the S5/S6 branches.

Heads merged: o6f52a98c3d7 (S6-16 super-admin dashboard read policy),
p7f62b96c4e0 (S6-02 earlier merge) and p8a73c07d5f1 (S6-06 trip approval
timestamps). No schema change; this only makes `alembic upgrade head` valid.

Revision ID: q9b84d18e6a2
Revises: o6f52a98c3d7, p7f62b96c4e0, p8a73c07d5f1
"""
revision = "q9b84d18e6a2"
down_revision = ("o6f52a98c3d7", "p7f62b96c4e0", "p8a73c07d5f1")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
