"""Antifraude: impressão digital da nota e evidências da leitura (OCR/SEFAZ).

Revision ID: a9f41c7d2e63
Revises: u2a9d4c7e1f5

Colunas novas em ``receipt``:
- restrição única (``tenant_id``, ``content_sha256``) sobre a coluna criada na revisão anterior
  (uploads, ``u2a9d4c7e1f5``): o mesmo arquivo não vira dois comprovantes (nem sob concorrência).
  Linhas antigas ficam NULL (os bytes estão no armazenamento, não no banco) e NULL não conflita
  com NULL.
- ``nfce_access_key``, ``issuer_cnpj``, ``ocr_extracted_*``, ``ocr_confidence``, ``ocr_source``:
  o que a leitura da nota encontrou, para o aprovador comparar com o que foi declarado.
- ``risk_alerts``: sinais de risco (divergências, alertas do OCR, duplicidade).

A coluna ``content_sha256`` é criada uma só vez, em ``u2a9d4c7e1f5``; esta revisão depende dela.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "a9f41c7d2e63"
down_revision = "u2a9d4c7e1f5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("receipt", sa.Column("nfce_access_key", sa.String(44), nullable=True))
    op.add_column("receipt", sa.Column("issuer_cnpj", sa.String(14), nullable=True))
    op.add_column("receipt", sa.Column("ocr_extracted_amount", sa.Numeric(14, 2), nullable=True))
    op.add_column(
        "receipt",
        sa.Column("ocr_extracted_category_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.add_column("receipt", sa.Column("ocr_extracted_date", sa.Date(), nullable=True))
    op.add_column("receipt", sa.Column("ocr_confidence", sa.Numeric(5, 4), nullable=True))
    op.add_column("receipt", sa.Column("ocr_source", sa.String(16), nullable=True))
    op.add_column(
        "receipt",
        sa.Column(
            "risk_alerts",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'[]'::json"),
        ),
    )
    op.create_unique_constraint(
        "uq_receipt_tenant_content_sha256", "receipt", ["tenant_id", "content_sha256"]
    )
    op.create_index(
        "ix_receipt_tenant_nfce_access_key", "receipt", ["tenant_id", "nfce_access_key"]
    )
    op.create_index(
        "ix_receipt_tenant_fiscal_identity",
        "receipt",
        ["tenant_id", "issuer_cnpj", "ocr_extracted_date", "ocr_extracted_amount"],
    )


def downgrade() -> None:
    op.drop_index("ix_receipt_tenant_fiscal_identity", table_name="receipt")
    op.drop_index("ix_receipt_tenant_nfce_access_key", table_name="receipt")
    op.drop_constraint("uq_receipt_tenant_content_sha256", "receipt", type_="unique")
    op.drop_column("receipt", "risk_alerts")
    op.drop_column("receipt", "ocr_source")
    op.drop_column("receipt", "ocr_confidence")
    op.drop_column("receipt", "ocr_extracted_date")
    op.drop_column("receipt", "ocr_extracted_category_id")
    op.drop_column("receipt", "ocr_extracted_amount")
    op.drop_column("receipt", "issuer_cnpj")
    op.drop_column("receipt", "nfce_access_key")
