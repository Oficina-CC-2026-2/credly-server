"""Use-cases for token refresh, logout and user profile retrieval."""
import time
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.application.auth import Tokens
from app.application.tokens import TokenError
from app.domain.auth import AuthUser


class UserNotFound(Exception):
    pass


class TokenRefresher(Protocol):
    """Decode a refresh token and issue a new access token."""

    def decode_token(self, token: str, *, expected_type: str = "access") -> dict: ...
    def create_access_token(self, user: "AuthUser") -> str: ...


class TokenRevocationStore(Protocol):
    """Denylist for revoked refresh tokens, keyed by jti with natural TTL."""

    async def revoke(self, jti: str, ttl_seconds: int) -> None: ...
    async def is_revoked(self, jti: str) -> bool: ...


class UserByIdRepository(Protocol):
    async def find_by_id(self, user_id: UUID) -> AuthUser | None: ...


@dataclass(frozen=True)
class SessionState:
    """Estado atual do usuário no banco, usado para validar um token já emitido."""

    user_id: UUID
    tenant_id: UUID | None
    role: str
    is_active: bool
    token_version: int
    tenant_status: str | None

    @property
    def tenant_suspended(self) -> bool:
        return self.tenant_id is not None and self.tenant_status in (None, "suspenso")


class UserSessionRepository(Protocol):
    async def find_state(self, user_id: UUID, tenant_id: UUID | None) -> SessionState | None:
        """Uma consulta indexada (usuário + tenant); None se o usuário não existe ou não é do tenant."""


@dataclass(frozen=True)
class MeResponse:
    id: UUID
    name: str
    email: str
    role: str
    tenant_id: UUID | None
    tenant_name: str | None


class InvalidRefreshToken(Exception):
    pass


class RefreshSession:
    """Exchange a valid, non-revoked refresh token for a new access token.

    O usuário é relido a cada renovação: conta desativada, tenant suspenso ou
    `token_version` diferente da do token (troca de senha, mudança de papel,
    anonimização) invalidam o refresh token. O papel do novo access token vem do
    banco, não das claims antigas.
    """

    def __init__(
        self,
        tokens: TokenRefresher,
        denylist: TokenRevocationStore,
        users: UserSessionRepository,
    ):
        self.tokens = tokens
        self.denylist = denylist
        self.users = users

    async def execute(self, refresh_token: str) -> str:
        try:
            claims = self.tokens.decode_token(refresh_token, expected_type="refresh")
        except TokenError:
            raise InvalidRefreshToken() from None

        jti = claims.get("jti", "")
        if not jti or await self.denylist.is_revoked(jti):
            raise InvalidRefreshToken()

        tenant_id = UUID(claims["tenant_id"]) if claims.get("tenant_id") else None
        state = await self.users.find_state(UUID(claims["sub"]), tenant_id)
        if (
            state is None
            or not state.is_active
            or state.tenant_suspended
            or state.token_version != claims.get("tv", 0)
        ):
            raise InvalidRefreshToken()

        user = AuthUser(
            id=state.user_id,
            tenant_id=state.tenant_id,
            role=state.role,
            is_active=True,
            password_hash="",
            token_version=state.token_version,
        )
        return self.tokens.create_access_token(user)


class Logout:
    """Revoke the refresh token, making it unusable even before expiry."""

    def __init__(self, tokens: TokenRefresher, denylist: TokenRevocationStore):
        self.tokens = tokens
        self.denylist = denylist

    async def execute(self, refresh_token: str) -> None:
        try:
            claims = self.tokens.decode_token(refresh_token, expected_type="refresh")
        except TokenError:
            # Already invalid / expired — treat as already logged out (idempotent).
            return

        jti = claims.get("jti", "")
        if not jti:
            return

        ttl = max(0, int(claims["exp"]) - int(time.time()))
        if ttl > 0:
            await self.denylist.revoke(jti, ttl)


class GetMe:
    """Return the authenticated user's profile, including tenant name."""

    def __init__(self, users: UserByIdRepository):
        self.users = users

    async def execute(self, user_id: UUID) -> MeResponse:
        user = await self.users.find_by_id(user_id)
        if user is None:
            raise UserNotFound()
        return MeResponse(
            id=user.id,
            name=user.name,
            email=user.email,
            role=str(user.role.value) if hasattr(user.role, "value") else str(user.role),
            tenant_id=user.tenant_id,
            tenant_name=user.tenant_name,
        )
