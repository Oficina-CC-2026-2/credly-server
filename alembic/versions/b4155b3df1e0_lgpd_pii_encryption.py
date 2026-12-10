"""LGPD: cifra em repouso de CPF, telefone e chave PIX e data de desativação do usuário.

Revision ID: b4155b3df1e0
Revises: p9a41d72e6c3

- `user.cpf`, `user.phone` e `user.pix_key` passam a guardar o texto cifrado
  (`enc:v1:<chave>:<carga>`, AES-256-GCM, ver app/infrastructure/field_encryption.py),
  então as colunas viram TEXT (String(11)/(20)/(255) não cabem).
- `user.cpf_blind_index` e `user.pix_key_blind_index`: HMAC-SHA256 do valor normalizado,
  para buscar ou exigir unicidade sem decifrar; índices por (tenant_id, índice).
- `user.deactivated_at`: quando a conta foi desativada, para a retenção contar os dias.
  Os usuários já desativados recebem o instante desta migração (a contagem dos prazos
  começa agora; nenhum vira "vencido" de imediato).

Os dados existentes são cifrados aqui mesmo. A chave vem de CREDLY_PII_ENCRYPTION_KEYS e
CREDLY_PII_BLIND_INDEX_KEY: em production sem elas a migração falha, com mensagem clara,
antes de qualquer alteração. `downgrade` decifra tudo de volta, com as mesmas chaves; se
alguma não estiver no chaveiro, falha e a transação desfaz tudo (nada fica pela metade).

RLS: `user` tem FORCE ROW LEVEL SECURITY; a varredura percorre os tenants com
app.current_tenant (ver app/db/pii_encryption.py), sem exigir superusuário.
"""
import sqlalchemy as sa
from alembic import op

from app.db.pii_encryption import USER_TABLE, decrypt_existing, encrypt_existing, tenant_scopes
from app.infrastructure.field_encryption import get_field_cipher

revision = "b4155b3df1e0"
down_revision = "p9a41d72e6c3"
branch_labels = None
depends_on = None

_PII_COLUMNS = (("cpf", 11), ("phone", 20), ("pix_key", 255))


def upgrade() -> None:
    cipher = get_field_cipher()  # sem chave em production: falha aqui, antes de qualquer DDL
    bind = op.get_bind()

    op.add_column("user", sa.Column("cpf_blind_index", sa.String(64), nullable=True))
    op.add_column("user", sa.Column("pix_key_blind_index", sa.String(64), nullable=True))
    op.add_column("user", sa.Column("deactivated_at", sa.DateTime(timezone=True), nullable=True))
    for column, length in _PII_COLUMNS:
        op.alter_column(
            "user", column, existing_type=sa.String(length), type_=sa.Text(), existing_nullable=True
        )
    op.create_index("ix_user_tenant_cpf_blind_index", "user", ["tenant_id", "cpf_blind_index"])
    op.create_index("ix_user_tenant_pix_key_blind_index", "user", ["tenant_id", "pix_key_blind_index"])

    encrypt_existing(bind, cipher)

    # Quem já estava desativado começa a contar a retenção na data desta migração.
    for scope in tenant_scopes(bind):
        bind.execute(
            sa.update(USER_TABLE)
            .where(scope, USER_TABLE.c.is_active.is_(False), USER_TABLE.c.deactivated_at.is_(None))
            .values(deactivated_at=sa.func.now())
        )


def downgrade() -> None:
    decrypt_existing(op.get_bind(), get_field_cipher())

    op.drop_index("ix_user_tenant_pix_key_blind_index", table_name="user")
    op.drop_index("ix_user_tenant_cpf_blind_index", table_name="user")
    for column, length in reversed(_PII_COLUMNS):
        op.alter_column(
            "user", column, existing_type=sa.Text(), type_=sa.String(length), existing_nullable=True
        )
    op.drop_column("user", "deactivated_at")
    op.drop_column("user", "pix_key_blind_index")
    op.drop_column("user", "cpf_blind_index")
