"""Login policy. Depends only on Python and domain entities."""
from dataclasses import dataclass, field
from typing import Protocol

from app.domain.auth import AuthUser


class InvalidCredentials(Exception):
    pass


class AuthUnavailable(Exception):
    pass


class LoginBlocked(Exception):
    def __init__(self, retry_after: int):
        self.retry_after = retry_after
        super().__init__("Login temporarily blocked")


@dataclass(frozen=True)
class Tokens:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    token_type: str = "bearer"
    expires_in: int = 1800


class UserRepository(Protocol):
    async def find_by_email(
        self, email: str, tenant_cnpj: str | None = None,
    ) -> AuthUser | None: ...


class PasswordVerifier(Protocol):
    async def verify(self, password: str, password_hash: str | None) -> bool: ...


class TokenIssuer(Protocol):
    def issue(self, user: AuthUser) -> Tokens: ...


class RateLimiter(Protocol):
    async def transition(self, ip: str, event: str = "check") -> int: ...


class Login:
    def __init__(self, users: UserRepository, passwords: PasswordVerifier,
                 tokens: TokenIssuer, limiter: RateLimiter):
        self.users = users
        self.passwords = passwords
        self.tokens = tokens
        self.limiter = limiter

    async def _limit(self, ip: str, event: str = "check") -> None:
        retry_after = await self.limiter.transition(ip, event)
        if retry_after:
            raise LoginBlocked(retry_after)

    async def execute(
        self, email: str, password: str, ip: str, tenant_cnpj: str | None = None,
    ) -> Tokens:
        await self._limit(ip)
        user = await self.users.find_by_email(
            email.strip().lower(), tenant_cnpj.strip() if tenant_cnpj else None,
        )
        valid = await self.passwords.verify(password, user.password_hash if user else None)
        if not valid or user is None or not user.is_active:
            await self._limit(ip, "failure")
            raise InvalidCredentials()
        await self._limit(ip, "success")
        return self.tokens.issue(user)
