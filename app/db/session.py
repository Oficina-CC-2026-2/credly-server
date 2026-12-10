"""Engines e sessões da aplicação: todas passam pelo RLS do PostgreSQL.

Este é o único lugar que cria engines da API, do worker e do beat (o teste
`tests/test_rls_all_sessions.py` garante isso). Quem precisa do banco sem RLS são
só a migração (`alembic/env.py`) e o seed (`app/db/seed*.py`), que usam a
credencial do dono do schema (`CREDLY_DATABASE_URL`).

A aplicação conecta com `CREDLY_APP_DATABASE_URL`, o papel `api_user`: sem
superusuário e sem BYPASSRLS, então as policies valem de fato. A cada checkout
do pool o hook abaixo fixa o papel e o tenant do contexto da requisição. Sem
`CREDLY_APP_DATABASE_URL` (só development) a conexão é do dono e o hook rebaixa
o papel com `SET ROLE api_user`; em production isso é recusado.

O tenant e o bypass de super admin não valem só porque um GUC foi setado: o `api_user` consegue
setar qualquer GUC `app.*`. As policies conferem uma prova que o papel da aplicação não sabe calcular
(ver `app/db/rls_context.py` e a migração `v3c7e1a9d5b2`). Aqui o hook de checkout envia a prova de
contexto da conexão (`app.rls_pin`) e o hook de statement envia a prova de bypass
(`app.rls_bypass_proof`), esta só durante o statement marcado com `credly_rls_bypass` e só com
`super_admin_context` ligado.
"""
import logging

from sqlalchemy import Table, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.infrastructure.settings import Settings, get_settings
from app.core.middleware.tenant_context import super_admin_context, tenant_context
from app.db.rls_context import (
    BYPASS_GUC, PIN_GUC, SCOPE_BYPASS, SCOPE_OPEN, SCOPE_SYSTEM, SCOPE_TENANT, TENANT_GUC,
    process_key, proof,
)

logger = logging.getLogger("credly.security")

# Papel sem privilégios especiais sobre o qual todas as grants e policies do schema foram escritas.
APP_ROLE = "api_user"

settings = get_settings()


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _rls_key_mismatch(cursor, backend_pid) -> bool:
    """True se o banco tem o RLS endurecido (migração v3c7e1a9d5b2) e a chave dele não é a deste processo.

    O teste é o próprio mecanismo: com a prova do escopo `open` e um tenant qualquer, `credly_rls_tenant()`
    só devolve o tenant se a chave confere. Tudo com `set_config(..., true)`, desfeito pelo rollback.
    """
    cursor.execute("SELECT to_regprocedure('public.credly_rls_tenant()') IS NOT NULL")
    if not cursor.fetchone()[0]:
        return False  # banco anterior à migração: as policies ainda leem os GUCs crus
    pin = proof(process_key(), SCOPE_OPEN, backend_pid)
    cursor.execute(
        f"SELECT set_config('{PIN_GUC}', {_literal(pin)}, true), set_config('{TENANT_GUC}', 'probe', true)"
    )
    cursor.execute("SELECT public.credly_rls_tenant()")
    return cursor.fetchone()[0] != "probe"


def receive_connect(dbapi_connection, connection_record):
    """Primeira conexão física: a aplicação não pode rodar com um papel que ignora o RLS.

    `session_user` é o papel do login (antes do `SET ROLE` do checkout). Superusuário e
    BYPASSRLS ignoram toda policy, mesmo com FORCE ROW LEVEL SECURITY. Guarda também o
    `pg_backend_pid()`, a que toda prova de RLS fica presa.
    """
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(
            "SELECT rolsuper OR rolbypassrls, session_user, pg_backend_pid() "
            "FROM pg_roles WHERE rolname = session_user"
        )
        privileged, login_role, backend_pid = cursor.fetchone()
        key_mismatch = _rls_key_mismatch(cursor, backend_pid)
    finally:
        cursor.close()
    dbapi_connection.rollback()
    connection_record.info["credly_login_role"] = login_role
    connection_record.info["credly_backend_pid"] = backend_pid
    if key_mismatch:
        message = (
            "A chave do contexto RLS deste processo (derivada de JWT_SECRET_KEY) não confere com a "
            "gravada no banco: o RLS esconderia todas as linhas. Rode `alembic upgrade head` (serviço "
            "migrate) com o mesmo JWT_SECRET_KEY da API, do worker e do beat."
        )
        if get_settings().environment == "production":
            raise RuntimeError(message)
        logger.error(message)
    if not privileged:
        return
    if get_settings().environment == "production":
        raise RuntimeError(
            f"A aplicação conectou ao PostgreSQL como '{login_role}', que é superusuário ou tem "
            "BYPASSRLS e ignora o RLS. Configure CREDLY_APP_DATABASE_URL com o papel "
            f"'{APP_ROLE}' (a credencial do dono do schema é só para migração e seed)."
        )
    logger.warning(
        "Conectado ao PostgreSQL como '%s' (superusuário ou BYPASSRLS): o RLS só vale pelo "
        "SET ROLE do checkout. Em production isso é recusado; configure CREDLY_APP_DATABASE_URL.",
        login_role,
    )


def mark_system_scope(dbapi_connection, connection_record):
    """Conexões do engine síncrono (Celery) são de escopo `system`: os jobs listam e trocam de tenant."""
    connection_record.info["credly_rls_system"] = True


def _backend_pid(cursor, info) -> int:
    pid = info.get("credly_backend_pid")
    if pid is None:
        cursor.execute("SELECT pg_backend_pid()")
        pid = info["credly_backend_pid"] = cursor.fetchone()[0]
    return pid


def receive_checkout(dbapi_connection, connection_record, connection_proxy):
    """
    Hook executado sempre que o SQLAlchemy pega uma conexão do Pool.
    Injeta a variável de sessão RLS do PostgreSQL baseado no contexto da requisição.

    Também fixa o contexto da conexão com a prova `app.rls_pin` (ver `app/db/rls_context.py`):
    com tenant no contexto, a conexão só enxerga aquele tenant, e nenhum `SET app.current_tenant`
    posterior (injeção de SQL) a leva para outro; sem tenant (login, convite, redefinição de
    senha, super admin) o próprio código escolhe o tenant; no engine síncrono do Celery, idem.
    """
    tenant_id = tenant_context.get()

    cursor = dbapi_connection.cursor()
    try:
        # Garante o papel restrito. Com a credencial da aplicação (`api_user`) é um
        # no-op; com a credencial do dono (development) é o que faz o RLS valer.
        cursor.execute(f"SET ROLE {APP_ROLE};")

        if tenant_id:
            scope, value = SCOPE_TENANT, str(tenant_id)
        elif connection_record.info.get("credly_rls_system"):
            scope, value = SCOPE_SYSTEM, ""
        else:
            scope, value = SCOPE_OPEN, ""
        pin = proof(process_key(), scope, _backend_pid(cursor, connection_record.info), value)
        # Uma só ida ao banco: prova do contexto, bypass desligado e tenant (vazio = nenhum).
        # As GUCs ficam na sessão e persistem até o checkin.
        cursor.execute(
            f"SELECT set_config('{PIN_GUC}', {_literal(pin)}, false), "
            f"set_config('{BYPASS_GUC}', '', false), "
            f"set_config('{TENANT_GUC}', {_literal(value)}, false)"
        )
    except Exception as e:
        logging.error(f"Erro ao setar RLS no checkout: {e}")
        # Importante dar rollback em caso de falha de injeção
        dbapi_connection.rollback()
        raise
    finally:
        cursor.close()


_TENANT_TABLE = "tenant"


def _statement_touches_only_tenant_table(context) -> bool:
    """INSERT/UPDATE/DELETE/SELECT que o ORM emite só sobre a tabela `tenant` (flush, refresh, get).

    O ORM não leva `execution_options` para o UPDATE do flush nem para o `refresh`, então o super
    admin que consulta o tenant com `credly_rls_bypass` não conseguiria gravar nem reler a linha.
    """
    compiled = getattr(context, "compiled", None)
    statement = getattr(compiled, "statement", None)
    if statement is None:
        return False
    try:
        if getattr(compiled, "isinsert", False) or getattr(compiled, "isupdate", False) or getattr(
            compiled, "isdelete", False
        ):
            return getattr(statement.table, "name", None) == _TENANT_TABLE
        froms = list(statement.get_final_froms())
    except Exception:
        return False
    return bool(froms) and all(isinstance(f, Table) and f.name == _TENANT_TABLE for f in froms)


def _rls_bypass_requested(context) -> bool:
    """Bypass explícito: statement marcado com `credly_rls_bypass`, ou o ORM sobre `tenant` num fluxo de super admin."""
    if context.execution_options.get("credly_rls_bypass"):
        return True
    return super_admin_context.get() and _statement_touches_only_tenant_table(context)


def enable_explicit_rls_bypass(conn, cursor, statement, parameters, context, executemany):
    if not _rls_bypass_requested(context):
        return
    if not super_admin_context.get():
        raise PermissionError("RLS bypass requires an authenticated super admin")
    info = conn.connection.info
    # `set_config(..., true)` = SET LOCAL: vale só até o fim da transação, e o hook de depois do
    # statement já o apaga.
    cursor.execute(
        f"SELECT set_config('{BYPASS_GUC}', "
        f"{_literal(proof(process_key(), SCOPE_BYPASS, _backend_pid(cursor, info)))}, true)"
    )


def disable_explicit_rls_bypass(conn, cursor, statement, parameters, context, executemany):
    if _rls_bypass_requested(context):
        reset_cursor = conn.connection.cursor()
        try:
            reset_cursor.execute(f"SELECT set_config('{BYPASS_GUC}', '', true)")
        finally:
            reset_cursor.close()


def receive_checkin(dbapi_connection, connection_record):
    """
    Hook executado sempre que a conexão é devolvida ao Pool.
    CRÍTICO: Limpa a variável para evitar vazamento (Leak) de tenant para o próximo request.
    """
    if dbapi_connection is None:
        return

    cursor = dbapi_connection.cursor()
    try:
        cursor.execute(
            f"SELECT set_config('{TENANT_GUC}', '', false), set_config('{PIN_GUC}', '', false), "
            f"set_config('{BYPASS_GUC}', '', false)"
        )
        cursor.execute("RESET ROLE;")
        # Fecha a transação que o próprio hook abriu: o pool já fez o rollback ANTES do checkin, e uma conexão
        # devolvida "em transação" quebra o pre-ping do psycopg2 no checkout seguinte
        # ("set_session cannot be used inside a transaction"). Os `set_config(..., false)` são de sessão.
        dbapi_connection.commit()
    except Exception as e:
        logging.error(f"Erro ao limpar RLS no checkin: {e}")
        dbapi_connection.rollback()
    finally:
        cursor.close()


def install_rls_hooks(sync_engine: Engine) -> Engine:
    """Liga os hooks de RLS a um engine PostgreSQL (assíncrono: passe `engine.sync_engine`)."""
    if sync_engine.dialect.name == "postgresql":
        event.listen(sync_engine, "connect", receive_connect)
        event.listen(sync_engine, "checkout", receive_checkout)
        event.listen(sync_engine, "before_cursor_execute", enable_explicit_rls_bypass)
        event.listen(sync_engine, "after_cursor_execute", disable_explicit_rls_bypass)
        event.listen(sync_engine, "checkin", receive_checkin)
    return sync_engine


def has_rls_hooks(sync_engine: Engine) -> bool:
    """True se o engine passa pelo RLS (hooks ligados) ou se não é PostgreSQL (SQLite dos testes)."""
    if sync_engine.dialect.name != "postgresql":
        return True
    return all((
        event.contains(sync_engine, "connect", receive_connect),
        event.contains(sync_engine, "checkout", receive_checkout),
        event.contains(sync_engine, "before_cursor_execute", enable_explicit_rls_bypass),
        event.contains(sync_engine, "after_cursor_execute", disable_explicit_rls_bypass),
        event.contains(sync_engine, "checkin", receive_checkin),
    ))


def create_rls_engine(app_settings: Settings | None = None, **kwargs) -> AsyncEngine:
    """Engine assíncrono da aplicação: credencial restrita + hooks de RLS."""
    current = app_settings or get_settings()
    options = {"pool_pre_ping": True, "echo": False, **kwargs}
    engine = create_async_engine(current.runtime_async_database_url, **options)
    install_rls_hooks(engine.sync_engine)
    return engine


def create_rls_sync_engine(app_settings: Settings | None = None, **kwargs) -> Engine:
    """Engine síncrono (Celery) com a mesma credencial restrita e os mesmos hooks.

    As conexões deste engine são de escopo `system` (ver `mark_system_scope`): os jobs do Celery
    (previsões, retenção) listam os tenants e trocam de tenant a cada empresa.
    """
    current = app_settings or get_settings()
    options = {"pool_pre_ping": True, **kwargs}
    engine = install_rls_hooks(create_engine(current.runtime_sync_database_url, **options))
    if engine.dialect.name == "postgresql":
        event.listen(engine, "connect", mark_system_scope)
    return engine


engine = create_rls_engine(settings)
async_session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
