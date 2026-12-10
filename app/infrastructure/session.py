"""Infrastructure adapters: Redis denylist and user-by-id repository."""
from dataclasses import dataclass
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.application.auth import AuthUnavailable
from app.application.session import (
    REFRESH_GRACE, REFRESH_REVOKED, RotationResult, SessionState,
)
from app.domain.auth import AuthUser
from app.db.postgres.models import Tenant, User


# KEYS[1]: marcador de "este refresh token já foi usado"; KEYS[2]: sessão revogada; KEYS[3]: o par
# guardado da ÚLTIMA rotação da sessão (hash parent/access/refresh, TTL = janela de tolerância). Os
# três levam o sid entre chaves ({...}) para ficarem no mesmo slot num Redis Cluster.
# ARGV: 1 TTL do marcador, 2 TTL da sessão revogada, 3 jti apresentado, 4 janela (s; 0 = estrita),
# 5 access e 6 refresh do par candidato (já criado pelo chamador).
# Retorna {status[, access, refresh]} com status REFRESH_CONSUMED (0), REFRESH_REUSED (1),
# REFRESH_REVOKED (2) ou REFRESH_GRACE (3) de app.application.session.
#
# Só a última rotação fica guardada (uma chave por sessão): rotacionar de novo sobrescreve o par
# anterior, e é isso que faz o token "mais antigo" deixar de ser tolerado assim que o filho do
# imediatamente anterior é usado.
_ROTATE_REFRESH_SCRIPT = """
if redis.call('EXISTS', KEYS[2]) == 1 then return {2} end
if redis.call('EXISTS', KEYS[1]) == 1 then
    if redis.call('HGET', KEYS[3], 'parent') == ARGV[3] then
        local stored = redis.call('HMGET', KEYS[3], 'access', 'refresh')
        return {3, stored[1], stored[2]}
    end
    redis.call('SET', KEYS[2], '1', 'EX', ARGV[2])
    redis.call('DEL', KEYS[3])
    return {1}
end
redis.call('SET', KEYS[1], 'rotated', 'EX', ARGV[1])
redis.call('DEL', KEYS[3])
if tonumber(ARGV[4]) > 0 then
    redis.call('HSET', KEYS[3], 'parent', ARGV[3], 'access', ARGV[5], 'refresh', ARGV[6])
    redis.call('EXPIRE', KEYS[3], ARGV[4])
end
return {0}
"""

# KEYS[3]: o par guardado da última rotação; sessão revogada não devolve mais nada, então ele é
# apagado na hora em vez de esperar a janela.
_REVOKE_SESSION_SCRIPT = """
redis.call('SET', KEYS[1], 'revoked', 'EX', ARGV[1])
redis.call('SET', KEYS[2], '1', 'EX', ARGV[2])
redis.call('DEL', KEYS[3])
return 0
"""


class UserNotFound(Exception):
    pass


@dataclass
class FullAuthUser:
    """AuthUser fields plus display fields needed by /auth/me."""
    id: UUID
    tenant_id: UUID | None
    role: str
    is_active: bool
    password_hash: str
    name: str
    email: str
    tenant_name: str | None


class RedisTokenDenylist:
    """Store revoked JTIs in Redis with natural TTL; no manual cleanup needed."""

    _PREFIX = "auth:denylist:"
    _SESSION_PREFIX = "auth:session:"

    def __init__(self, redis: Redis):
        self._redis = redis

    async def revoke(self, jti: str, ttl_seconds: int) -> None:
        try:
            await self._redis.setex(f"{self._PREFIX}{jti}", ttl_seconds, "1")
        except RedisError:
            raise AuthUnavailable() from None

    async def is_revoked(self, jti: str) -> bool:
        try:
            return bool(await self._redis.exists(f"{self._PREFIX}{jti}"))
        except RedisError:
            raise AuthUnavailable() from None

    async def rotate(
        self, jti: str, session_id: str, ttl_seconds: int, session_ttl_seconds: int,
        access_token: str, refresh_token: str, grace_seconds: int,
    ) -> RotationResult:
        try:
            # Refresh token revogado pelo logout antigo (chave por jti, antes da rotação):
            # continua recusado até o fim da validade.
            if await self._redis.exists(f"{self._PREFIX}{jti}"):
                return RotationResult(REFRESH_REVOKED)
            reply = await self._redis.eval(
                _ROTATE_REFRESH_SCRIPT,
                3,
                f"{self._PREFIX}{{{session_id}}}:{jti}",
                f"{self._SESSION_PREFIX}{{{session_id}}}:revoked",
                f"{self._SESSION_PREFIX}{{{session_id}}}:grace",
                max(ttl_seconds, 1),
                max(session_ttl_seconds, 1),
                jti,
                max(grace_seconds, 0),
                access_token,
                refresh_token,
            )
        except RedisError:
            raise AuthUnavailable() from None
        outcome = int(reply[0])
        if outcome == REFRESH_GRACE:
            return RotationResult(
                outcome,
                *(item.decode() if isinstance(item, bytes) else item for item in reply[1:3]),
            )
        return RotationResult(outcome)

    async def revoke_session(
        self, jti: str, session_id: str, ttl_seconds: int, session_ttl_seconds: int,
    ) -> None:
        try:
            await self._redis.eval(
                _REVOKE_SESSION_SCRIPT,
                3,
                f"{self._PREFIX}{{{session_id}}}:{jti}",
                f"{self._SESSION_PREFIX}{{{session_id}}}:revoked",
                f"{self._SESSION_PREFIX}{{{session_id}}}:grace",
                max(ttl_seconds, 1),
                max(session_ttl_seconds, 1),
            )
        except RedisError:
            raise AuthUnavailable() from None

    async def is_session_revoked(self, session_id: str) -> bool:
        try:
            return bool(await self._redis.exists(
                f"{self._SESSION_PREFIX}{{{session_id}}}:revoked"
            ))
        except RedisError:
            raise AuthUnavailable() from None


class SqlAlchemyUserSessionRepository:
    """Estado de sessão do usuário: uma consulta por PK, com o tenant em `outerjoin`."""

    def __init__(self, sessions: async_sessionmaker):
        self._sessions = sessions

    async def find_state(self, user_id: UUID, tenant_id: UUID | None) -> SessionState | None:
        # Import tardio: tenant_context importa presentation.http.dependencies.
        from app.core.middleware.tenant_context import super_admin_context, tenant_context

        query = (
            select(User.tenant_id, User.role, User.is_active, User.token_version, Tenant.status)
            .select_from(User)
            .outerjoin(Tenant, Tenant.id == User.tenant_id)
            .where(User.id == user_id)
        )
        # Usuário de tenant lê a própria linha pela policy RLS; super admin (sem
        # tenant) só lê com o bypass explícito, válido apenas dentro desta consulta.
        tenant_token = tenant_context.set(str(tenant_id)) if tenant_id is not None else None
        super_token = super_admin_context.set(True) if tenant_id is None else None
        if tenant_id is None:
            query = query.execution_options(credly_rls_bypass=True)
        try:
            async with self._sessions() as session:
                row = (await session.execute(query)).one_or_none()
        except (SQLAlchemyError, OSError, TimeoutError):
            raise AuthUnavailable() from None
        finally:
            if tenant_token is not None:
                tenant_context.reset(tenant_token)
            if super_token is not None:
                super_admin_context.reset(super_token)
        if row is None or row.tenant_id != tenant_id:
            return None
        role = row.role.value if hasattr(row.role, "value") else str(row.role)
        return SessionState(
            user_id=user_id,
            tenant_id=row.tenant_id,
            role=role,
            is_active=bool(row.is_active),
            token_version=row.token_version or 0,
            tenant_status=row.status,
        )


class SqlAlchemyUserByIdRepository:
    def __init__(self, sessions: async_sessionmaker):
        self._sessions = sessions

    async def find_by_id(self, user_id: UUID) -> FullAuthUser | None:
        try:
            async with self._sessions() as session:
                if session.get_bind().dialect.name == "postgresql":
                    return await self._find_by_id_rls(session, user_id)
                user = await session.scalar(
                    select(User).where(User.id == user_id)
                )
                if user is None:
                    return None

                tenant_name: str | None = None
                if user.tenant_id is not None:
                    tenant = await session.scalar(
                        select(Tenant).where(Tenant.id == user.tenant_id)
                    )
                    tenant_name = tenant.name if tenant else None

                role_val = user.role.value if hasattr(user.role, "value") else str(user.role)

                return FullAuthUser(
                    id=user.id,
                    tenant_id=user.tenant_id,
                    role=role_val,
                    is_active=user.is_active,
                    password_hash=user.hashed_password,
                    name=user.name,
                    email=user.email,
                    tenant_name=tenant_name,
                )
        except (SQLAlchemyError, OSError, TimeoutError):
            raise AuthUnavailable() from None

    @staticmethod
    async def _find_by_id_rls(session, user_id: UUID) -> FullAuthUser | None:
        """Em PostgreSQL o perfil vem de `credly_auth_profile` (SECURITY DEFINER, migração
        u9f4a7c1d2e8): esta consulta roda sem tenant no contexto e a policy RLS de `"user"`
        esconderia a linha. A função não devolve o hash da senha."""
        row = (await session.execute(
            text("SELECT id, tenant_id, role, is_active, name, email, tenant_name "
                 "FROM public.credly_auth_profile(:user_id)"),
            {"user_id": user_id},
        )).one_or_none()
        if row is None:
            return None
        return FullAuthUser(id=row.id, tenant_id=row.tenant_id, role=row.role,
                            is_active=row.is_active, password_hash="", name=row.name,
                            email=row.email, tenant_name=row.tenant_name)
