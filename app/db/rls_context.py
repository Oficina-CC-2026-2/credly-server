"""Contexto RLS autenticado: a prova que o PostgreSQL confere antes de aceitar o bypass ou o tenant.

O RLS do Credly decide pelo GUC `app.current_tenant` (tenant da requisição) e, nos caminhos de
super admin, por um bypass explícito. Um GUC `app.*` qualquer papel consegue setar, então o papel
da aplicação (`api_user`), rodando SQL arbitrário numa conexão da aplicação (injeção de SQL),
poderia ligar o bypass ou trocar de tenant sozinho. A migração `v3c7e1a9d5b2` fecha isso: as
policies não leem mais os GUCs crus, e sim as funções SECURITY DEFINER `credly_rls_bypass()`,
`credly_rls_tenant()` e `credly_rls_system()`, que só aceitam o valor se vier acompanhado de uma
prova calculada com uma chave que o `api_user` não consegue ler.

A chave (`credly_private.rls_key`, schema sem privilégio para a aplicação) é derivada de
`JWT_SECRET_KEY` por HMAC-SHA256 (derivação de mão única: o banco nunca vê o segredo do JWT) e é
regravada a cada `alembic upgrade` (`alembic/env.py`). A aplicação conhece o mesmo segredo e envia as
provas por GUC:

- `app.rls_pin`, a cada checkout do pool: fixa o contexto da conexão. Escopo `tenant` (requisição
  de um tenant: só aquele tenant), `open` (sem tenant no contexto: login, convite, redefinição de
  senha, super admin; o código define o tenant depois) ou `system` (engine síncrono do Celery).
- `app.rls_bypass_proof`, só durante o statement que o código marcou com `credly_rls_bypass`.

Toda prova é presa ao `pg_backend_pid()` da conexão: uma prova vista num log ou em
`pg_stat_activity` não vale em outra conexão.

A mensagem calculada aqui e a de `credly_private.mac(...)` na migração precisam ser idênticas:
`tests/test_rls_hardening_real.py` confere as duas lado a lado.
"""
from __future__ import annotations

import hashlib
import hmac

from sqlalchemy import text
from sqlalchemy.engine import Connection

from app.infrastructure.settings import Settings, get_settings

KEY_LABEL = b"credly/rls-context/v1"
# Só development e test sem JWT_SECRET_KEY (que em production é obrigatória): chave pública, sem
# valor de segurança, para o ambiente local subir sem configuração.
DEVELOPMENT_SECRET = b"credly-development-only-rls-context-secret"

SCOPE_BYPASS = "bypass"
SCOPE_TENANT = "tenant"
SCOPE_OPEN = "open"
SCOPE_SYSTEM = "system"

PIN_GUC = "app.rls_pin"
BYPASS_GUC = "app.rls_bypass_proof"
TENANT_GUC = "app.current_tenant"


def derive_key(settings: Settings | None = None) -> str:
    """Chave do contexto RLS (64 hex), derivada de `JWT_SECRET_KEY`; é a que a migração grava no banco."""
    current = settings or get_settings()
    if current.jwt_secret is not None:
        secret = current.jwt_secret.get_secret_value().encode()
    elif current.environment == "production":
        raise RuntimeError("JWT_SECRET_KEY é obrigatória em production: dela deriva a chave do contexto RLS")
    else:
        secret = DEVELOPMENT_SECRET
    return hmac.new(secret, KEY_LABEL, hashlib.sha256).hexdigest()


def process_key() -> str:
    """Chave do processo (a de `get_settings()`): o banco guarda uma só, igual para API, workers e migração."""
    return derive_key(get_settings())


def proof(key: str, scope: str, backend_pid: int, value: str = "") -> str:
    """Mesma conta de `credly_private.mac(scope, value)`: hash duplo com a chave, preso ao backend."""
    inner = hashlib.sha256(f"i:{key}:{scope}:{backend_pid}:{value}".encode()).hexdigest()
    return hashlib.sha256(f"o:{key}:{inner}".encode()).hexdigest()


def provision_rls_key(connection: Connection, settings: Settings | None = None) -> bool:
    """Grava (ou regrava) a chave no banco. Devolve False se o banco não tem o schema do RLS endurecido.

    Roda com a credencial do DONO (migração e `alembic upgrade`); a aplicação nunca escreve aqui.
    """
    if connection.dialect.name != "postgresql":
        return False
    if connection.execute(text("SELECT to_regclass('credly_private.rls_key')")).scalar_one() is None:
        return False
    connection.execute(
        text(
            "INSERT INTO credly_private.rls_key (singleton, key) VALUES (true, :key) "
            "ON CONFLICT (singleton) DO UPDATE SET key = EXCLUDED.key, updated_at = now()"
        ),
        {"key": derive_key(settings)},
    )
    return True
