import logging
from sqlalchemy import event
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker

from app.infrastructure.settings import get_settings
from app.core.middleware.tenant_context import super_admin_context, tenant_context

settings = get_settings()

engine = create_async_engine(settings.async_database_url, pool_pre_ping=True, echo=False)
async_session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


def receive_checkout(dbapi_connection, connection_record, connection_proxy):
    """
    Hook executado sempre que o SQLAlchemy pega uma conexão do Pool.
    Injeta a variável de sessão RLS do PostgreSQL baseado no contexto da requisição.
    """
    tenant_id = tenant_context.get()

    cursor = dbapi_connection.cursor()
    try:
        # Rebaixa o privilégio para um usuário não-superadmin para que o RLS funcione.
        # (O usuário credly padrão do docker é superadmin e ignoraria o RLS).
        cursor.execute("SET ROLE api_user;")
        cursor.execute("SET app.rls_bypass = 'off';")

        if tenant_id:
            # Setamos a variável para a sessão. Como é checkout do pool, ela persistirá
            # até o checkin.
            cursor.execute(f"SET app.current_tenant = '{tenant_id}';")
        else:
            # Garantia de que a conexão limpa inicia sem tenant
            cursor.execute("RESET app.current_tenant;")
    except Exception as e:
        logging.error(f"Erro ao setar RLS no checkout: {e}")
        # Importante dar rollback em caso de falha de injeção
        dbapi_connection.rollback()
        raise
    finally:
        cursor.close()


def enable_explicit_rls_bypass(conn, cursor, statement, parameters, context, executemany):
    if context.execution_options.get("credly_rls_bypass"):
        if not super_admin_context.get():
            raise PermissionError("RLS bypass requires an authenticated super admin")
        cursor.execute("SET LOCAL app.rls_bypass = 'on';")


def disable_explicit_rls_bypass(conn, cursor, statement, parameters, context, executemany):
    if context.execution_options.get("credly_rls_bypass"):
        reset_cursor = conn.connection.cursor()
        try:
            reset_cursor.execute("SET LOCAL app.rls_bypass = 'off';")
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
        cursor.execute("RESET app.current_tenant;")
        cursor.execute("RESET app.rls_bypass;")
        cursor.execute("RESET ROLE;")
    except Exception as e:
        logging.error(f"Erro ao limpar RLS no checkin: {e}")
        dbapi_connection.rollback()
    finally:
        cursor.close()


if engine.dialect.name == "postgresql":
    event.listen(engine.sync_engine, "checkout", receive_checkout)
    event.listen(engine.sync_engine, "before_cursor_execute", enable_explicit_rls_bypass)
    event.listen(engine.sync_engine, "after_cursor_execute", disable_explicit_rls_bypass)
    event.listen(engine.sync_engine, "checkin", receive_checkin)
