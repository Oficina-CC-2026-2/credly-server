"""Infrastructure adapters: Redis denylist and user-by-id repository."""
from dataclasses import dataclass
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.application.auth import AuthUnavailable
from app.application.session import SessionState
from app.domain.auth import AuthUser
from app.db.postgres.models import Tenant, User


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
