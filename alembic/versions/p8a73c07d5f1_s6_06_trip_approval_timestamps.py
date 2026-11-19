"""Record when a trip is submitted and decided (S6-06 approval time).

Revision ID: p8a73c07d5f1
Revises: o6e51f85a2b9

Trips decided before this migration keep both columns NULL and stay out of
the average approval time; there is no backfill from the Mongo audit trail.
"""
from alembic import op
import sqlalchemy as sa


revision = "p8a73c07d5f1"
down_revision = "o6e51f85a2b9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("trip", sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("trip", sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("trip", "decided_at")
    op.drop_column("trip", "submitted_at")
