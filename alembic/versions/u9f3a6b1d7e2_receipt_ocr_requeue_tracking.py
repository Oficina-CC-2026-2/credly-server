"""Track OCR requeues on receipts so lost jobs can be swept.

Revision ID: u9f3a6b1d7e2
Revises: a9f41c7d2e63

`receipt.ocr_updated_at` is when the OCR state last changed or the receipt was last
requeued (NULL: nothing since creation). `receipt.ocr_requeue_count` is how many times the
Celery Beat sweep enqueued it again. The sweep reads receipts stuck in `pendente` or
`processando` and, after the attempt limit, sets `falhou`. The partial index keeps that scan
small. No enum change: `falhou` already exists.
"""
from alembic import op
import sqlalchemy as sa


revision = "u9f3a6b1d7e2"
down_revision = "a9f41c7d2e63"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("receipt", sa.Column("ocr_updated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "receipt",
        sa.Column("ocr_requeue_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.create_index(
        "ix_receipt_ocr_unfinished",
        "receipt",
        ["created_at"],
        postgresql_where=sa.text("ocr_status IN ('pendente', 'processando')"),
    )


def downgrade() -> None:
    op.drop_index("ix_receipt_ocr_unfinished", table_name="receipt")
    op.drop_column("receipt", "ocr_requeue_count")
    op.drop_column("receipt", "ocr_updated_at")
