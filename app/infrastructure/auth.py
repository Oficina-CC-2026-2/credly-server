import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import jwt
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.application.auth import AuthUnavailable, Tokens
from app.domain.auth import AuthUser
from app.infrastructure.models import User
from app.infrastructure.security import DUMMY_PASSWORD_HASH, verify_password


class SqlAlchemyUserRepository:
    def __init__(self, sessions: async_sessionmaker):
        self.sessions = sessions

    async def find_by_email(self, email: str) -> AuthUser | None:
        try:
            async with self.sessions() as session:
                user = await session.scalar(select(User).where(
                    func.lower(func.trim(User.email)) == email
                ))
                if user is None:
                    return None
                return AuthUser(id=user.id, tenant_id=user.tenant_id, role=user.role,
                                is_active=user.is_active, password_hash=user.password_hash)
        except (SQLAlchemyError, OSError, TimeoutError):
            raise AuthUnavailable() from None


class Argon2PasswordVerifier:
    async def verify(self, password: str, password_hash: str | None) -> bool:
        return await asyncio.to_thread(verify_password, password,
                                       password_hash if password_hash is not None else DUMMY_PASSWORD_HASH)


class JwtTokenIssuer:
    def __init__(self, secret: str, issuer: str, audience: str):
        self._secret = secret
        self.issuer = issuer
        self.audience = audience

    def issue(self, user: AuthUser) -> Tokens:
        now = datetime.now(timezone.utc)
        claims = {"sub": str(user.id), "tenant_id": str(user.tenant_id), "role": user.role,
                  "iat": now, "iss": self.issuer, "aud": self.audience}

        def token(kind: str, seconds: int) -> str:
            return jwt.encode({**claims, "exp": now + timedelta(seconds=seconds),
                               "type": kind, "jti": str(uuid4())},
                              self._secret, algorithm="HS256")

        return Tokens(access_token=token("access", 1800), refresh_token=token("refresh", 604800))
