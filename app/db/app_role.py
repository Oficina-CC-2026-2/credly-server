"""Provisiona a senha do papel da aplicação (`api_user`) a partir de `CREDLY_APP_DATABASE_URL`.

Roda com a credencial do DONO do schema, junto da migração (`alembic/env.py`) ou à mão
(`python -m app.db.app_role`). O papel e as grants vêm das migrações; aqui só se garante que o
papel existe, pode logar e tem a senha da URL. É idempotente e a senha vai ao servidor já como
verificador SCRAM-SHA-256, para não aparecer em texto puro no log de statements do PostgreSQL.
"""
import base64
import hashlib
import hmac
import logging
import os
import re
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, make_url

from app.infrastructure.settings import Settings, get_settings

logger = logging.getLogger("credly.db")

APP_ROLE = "api_user"
SCRAM_ITERATIONS = 4096
ROLE_NAME = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")


def scram_sha256_verifier(password: str, *, salt: bytes | None = None,
                          iterations: int = SCRAM_ITERATIONS) -> str:
    """Verificador que o PostgreSQL aceita em `ALTER ROLE ... PASSWORD` (RFC 5802 / 7677)."""
    salt = salt if salt is not None else os.urandom(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    encode = lambda raw: base64.b64encode(raw).decode("ascii")  # noqa: E731
    return f"SCRAM-SHA-256${iterations}:{encode(salt)}${encode(stored_key)}:{encode(server_key)}"


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def provision_app_role(connection: Connection, app_database_url: str) -> str | None:
    """Garante o papel e a senha da URL da aplicação. Devolve o nome do papel, ou None se pulou."""
    url = make_url(app_database_url)
    role, password = url.username, url.password
    if not role or password is None:
        return None
    if not ROLE_NAME.match(role):
        raise ValueError("O usuário de CREDLY_APP_DATABASE_URL precisa ser um nome simples em minúsculas")
    if role == connection.execute(text("SELECT current_user")).scalar_one():
        # Mesma credencial do dono: nada a provisionar (e a aplicação a recusa em production).
        logger.warning("CREDLY_APP_DATABASE_URL usa o usuário dono do schema; papel restrito não provisionado")
        return None

    if role != APP_ROLE:
        connection.execute(text(f"""
            DO $$
            BEGIN
                IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{role}') THEN
                    CREATE ROLE {role} LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION;
                END IF;
            END
            $$
        """))
        # As grants e policies são do `api_user`; o login herda e o `SET ROLE` do checkout funciona.
        connection.execute(text(f"GRANT {APP_ROLE} TO {role}"))
    secret = scram_sha256_verifier(password) if password.isascii() else password
    # exec_driver_sql: o verificador tem ":" e `text()` o leria como parâmetro nomeado.
    connection.exec_driver_sql(
        f"ALTER ROLE {role} WITH LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {_literal(secret)}"
    )
    return role


def main(app_settings: Settings | None = None) -> int:
    current = app_settings or get_settings()
    if not current.uses_app_database_role:
        print("CREDLY_APP_DATABASE_URL não definida: nada a provisionar.", file=sys.stderr)
        return 0
    engine = create_engine(current.sync_database_url)
    try:
        with engine.begin() as connection:
            role = provision_app_role(connection, current.app_database_url.get_secret_value())
    finally:
        engine.dispose()
    print(f"Papel da aplicação provisionado: {role}" if role else "Nada a provisionar.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
