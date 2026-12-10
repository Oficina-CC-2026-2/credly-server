"""Add receipt.content_sha256 (SHA-256 do arquivo, calculado pelo servidor).

Revision ID: u2a9d4c7e1f5
Revises: t8e2e5a4c9d1

O servidor lê o objeto da nota no armazenamento, confere o conteúdo e grava aqui o SHA-256
dos bytes. Serve à detecção de nota duplicada (mesmo arquivo na mesma empresa). A coluna é
anulável: as linhas existentes ficam NULL até o servidor reler o arquivo, porque o hash não
pode ser calculado dentro da migração (os bytes estão no MinIO, não no banco).

Não cria índice: a revisão seguinte (antifraude, a9f41c7d2e63) cria a restrição única
(tenant_id, content_sha256), que já serve de índice para a busca por hash. Um índice não único
sobre as mesmas colunas seria redundante.
"""
from alembic import op
import sqlalchemy as sa


revision = "u2a9d4c7e1f5"
down_revision = "t8e2e5a4c9d1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("receipt", sa.Column("content_sha256", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("receipt", "content_sha256")
