"""Infrastructure adapters: Redis denylist and user-by-id repository."""
from dataclasses import dataclass
from uuid import UUID

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.application.auth import AuthUnavailable
from app.domain.auth import AuthUser
from app.infrastructure.models import Tenant, User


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
                    password_hash=user.password_hash,
                    name=user.name,
                    email=user.email,
                    tenant_name=tenant_name,
                )
        except (SQLAlchemyError, OSError, TimeoutError):
            raise AuthUnavailable() from None
