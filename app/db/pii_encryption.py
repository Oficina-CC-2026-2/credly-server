"""Cifra, decifra e regrava em lote o CPF, o telefone e a chave PIX de "user".

Usado pela migração que introduziu a cifra e por ``python -m app.db.rotate_pii_keys``.
Trabalha com SQL direto (sem o ORM e sem EncryptedString), então enxerga o texto
exatamente como está no banco, e roda tanto no PostgreSQL quanto no SQLite dos testes.

RLS: ``user`` tem FORCE ROW LEVEL SECURITY por tenant. Como a migração s1d06fa3b7e5, a
rotina percorre os tenants e define ``app.current_tenant`` (local à transação) para cada
um, sem depender de superusuário. As linhas sem tenant (super admin) só entram se a
política aceitar ``app.rls_bypass``; se não aceitar, nenhuma linha delas aparece.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.engine import Connection

from app.infrastructure.field_encryption import FieldCipher, is_encrypted

# (coluna cifrada, contexto da cifra, coluna do índice cego ou None)
PII_COLUMNS: tuple[tuple[str, str, str | None], ...] = (
    ("cpf", "user.cpf", "cpf_blind_index"),
    ("phone", "user.phone", None),
    ("pix_key", "user.pix_key", "pix_key_blind_index"),
)

USER_TABLE = sa.table(
    "user",
    sa.column("id", PGUUID(as_uuid=True)),
    sa.column("tenant_id", PGUUID(as_uuid=True)),
    sa.column("cpf", sa.Text),
    sa.column("phone", sa.Text),
    sa.column("pix_key", sa.Text),
    sa.column("cpf_blind_index", sa.String),
    sa.column("pix_key_blind_index", sa.String),
    sa.column("is_active", sa.Boolean),
    sa.column("deactivated_at", sa.DateTime(timezone=True)),
)
_READ_COLUMNS = ("cpf", "phone", "pix_key", "cpf_blind_index", "pix_key_blind_index")
_TENANT = sa.table("tenant", sa.column("id", PGUUID(as_uuid=True)))


@dataclass
class PiiStats:
    users: int = 0
    encrypted: int = 0   # texto puro -> cifrado
    rotated: int = 0     # cifrado com outra chave -> chave ativa
    decrypted: int = 0   # cifrado -> texto puro (downgrade)
    indexed: int = 0     # índice cego gravado ou corrigido

    def as_dict(self) -> dict[str, int]:
        return {
            "usuarios": self.users, "cifrados": self.encrypted, "recifrados": self.rotated,
            "decifrados": self.decrypted, "indices": self.indexed,
        }


def tenant_scopes(connection: Connection):
    """Gera um filtro por tenant, com o RLS configurado, e por fim o das linhas sem tenant."""
    postgres = connection.dialect.name == "postgresql"
    tenant_ids = list(connection.execute(sa.select(_TENANT.c.id)).scalars())
    for tenant_id in tenant_ids:
        if postgres:
            connection.execute(
                sa.text("SELECT set_config('app.current_tenant', :tenant, true)"),
                {"tenant": str(tenant_id)},
            )
        yield USER_TABLE.c.tenant_id == tenant_id
    if postgres:
        connection.execute(sa.text("SELECT set_config('app.current_tenant', '', true)"))
        connection.execute(sa.text("SELECT set_config('app.rls_bypass', 'on', true)"))
    yield USER_TABLE.c.tenant_id.is_(None)
    if postgres:
        connection.execute(sa.text("SELECT set_config('app.rls_bypass', 'off', true)"))


def _rewrite(
    connection: Connection,
    decide: Callable[[sa.Row, str, str, str | None], tuple[str | None, str | None, str]],
    *,
    dry_run: bool,
) -> PiiStats:
    """Aplica ``decide`` a cada coluna pessoal de cada usuário e grava só o que mudou.

    ``decide(linha, coluna, contexto, coluna_do_índice)`` devolve ``(novo_valor, novo_índice,
    ação)``; ``ação`` é "encrypted", "rotated", "decrypted", "indexed" ou "" (nada a fazer).
    """
    stats = PiiStats()
    has_pii = sa.or_(*(USER_TABLE.c[column].is_not(None) for column, _, _ in PII_COLUMNS))
    for scope in tenant_scopes(connection):
        columns = [USER_TABLE.c.id, *(USER_TABLE.c[name] for name in _READ_COLUMNS)]
        rows = connection.execute(sa.select(*columns).where(scope, has_pii)).all()
        for row in rows:
            stats.users += 1
            changes: dict[str, str | None] = {}
            for column, context, index_column in PII_COLUMNS:
                if getattr(row, column) is None:
                    continue
                new_value, new_index, action = decide(row, column, context, index_column)
                if not action:
                    continue
                if new_value != getattr(row, column):
                    changes[column] = new_value
                if index_column is not None and new_index != getattr(row, index_column):
                    changes[index_column] = new_index
                    if action == "indexed":
                        stats.indexed += 1
                if action == "encrypted":
                    stats.encrypted += 1
                elif action == "rotated":
                    stats.rotated += 1
                elif action == "decrypted":
                    stats.decrypted += 1
            if changes and not dry_run:
                connection.execute(
                    sa.update(USER_TABLE)
                    .where(USER_TABLE.c.id == row.id)
                    .values(**changes)
                )
    return stats


def encrypt_existing(connection: Connection, cipher: FieldCipher, *, dry_run: bool = False) -> PiiStats:
    """Migração: cifra o que ainda está em texto puro e completa os índices cegos que faltam."""

    def decide(row, column, context, index_column):
        value = getattr(row, column)
        if is_encrypted(value):
            new_value, plain, action = value, cipher.decrypt(value, context=context), ""
        else:
            plain = value
            new_value, action = cipher.encrypt(value, context=context), "encrypted"
        new_index = getattr(row, index_column) if index_column else None
        if index_column is not None:
            wanted = cipher.blind_index(plain, context=context)
            if new_index != wanted:
                new_index, action = wanted, action or "indexed"
        return new_value, new_index, action

    return _rewrite(connection, decide, dry_run=dry_run)


def rotate_keys(connection: Connection, cipher: FieldCipher, *, dry_run: bool = False) -> PiiStats:
    """Rotação: regrava tudo com a chave ativa e recalcula os índices com a chave de índice atual."""

    def decide(row, column, context, index_column):
        value = getattr(row, column)
        action = ""
        if is_encrypted(value):
            plain = cipher.decrypt(value, context=context)
            new_value = value
            if cipher.key_id_of(value) != cipher.active_key_id:
                new_value, action = cipher.encrypt(plain, context=context), "rotated"
        else:
            plain = value
            new_value, action = cipher.encrypt(value, context=context), "encrypted"
        new_index = getattr(row, index_column) if index_column else None
        if index_column is not None:
            wanted = cipher.blind_index(plain, context=context)
            if new_index != wanted:
                new_index, action = wanted, action or "indexed"
        return new_value, new_index, action

    return _rewrite(connection, decide, dry_run=dry_run)


def decrypt_existing(connection: Connection, cipher: FieldCipher) -> PiiStats:
    """Downgrade: devolve o texto puro. Falha (sem alterar nada) se alguma chave não estiver no chaveiro."""

    def decide(row, column, context, index_column):
        value = getattr(row, column)
        if not is_encrypted(value):
            return value, getattr(row, index_column) if index_column else None, ""
        return cipher.decrypt(value, context=context), getattr(row, index_column) if index_column else None, "decrypted"

    return _rewrite(connection, decide, dry_run=False)
