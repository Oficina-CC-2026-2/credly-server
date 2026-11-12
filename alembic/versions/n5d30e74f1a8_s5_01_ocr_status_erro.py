"""Add 'erro' value to receipt_ocr_status enum for S5-01 OCR retry exhaustion.

Revision ID: n5d30e74f1a8
Revises: m4c29d63e0f7
"""

from alembic import op

revision = "n5d30e74f1a8"
down_revision = "m4c29d63e0f7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE receipt_ocr_status ADD VALUE IF NOT EXISTS 'erro'")


def downgrade() -> None:
    op.execute(
        "UPDATE receipt SET ocr_status = 'falhou' WHERE ocr_status::text = 'erro'"
    )
