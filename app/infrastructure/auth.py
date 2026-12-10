import asyncio
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.application.auth import AuthUnavailable
from app.domain.auth import AuthUser
from app.db.postgres.models import Tenant, User
from app.infrastructure.security import DUMMY_PASSWORD_HASH, verify_password


class SqlAlchemyUserRepository:
    def __init__(self, sessions: async_sessionmaker):
        self.sessions = sessions

    async def find_by_email(
        self, email: str, tenant_cnpj: str | None = None,
    ) -> AuthUser | None:
        try:
            async with self.sessions() as session:
                if session.get_bind().dialect.name == "postgresql":
                    return await self._find_by_email_rls(session, email, tenant_cnpj)
                query = select(User).outerjoin(Tenant).where(func.lower(func.trim(User.email)) == email, (User.tenant_id.is_(None)) | (Tenant.status != 'suspenso'))
                if tenant_cnpj is not None:
                    query = query.where(Tenant.cnpj == tenant_cnpj)

                users = (await session.scalars(query.limit(2))).all()
                if len(users) != 1:
                    return None
                user = users[0]
                role = user.role.value if hasattr(user.role, "value") else str(user.role)
                return AuthUser(id=user.id, tenant_id=user.tenant_id, role=role,
                                is_active=user.is_active, password_hash=user.hashed_password,
                                token_version=user.token_version or 0)
        except (SQLAlchemyError, OSError, TimeoutError):
            raise AuthUnavailable() from None

    @staticmethod
    async def _find_by_email_rls(session, email: str, tenant_cnpj: str | None) -> AuthUser | None:
        """Login acontece antes de haver tenant: a policy RLS de `"user"` não devolveria nada.

        Em PostgreSQL a consulta passa por `credly_auth_find_login`, função SECURITY DEFINER que
        devolve só as colunas do login (migração u9f4a7c1d2e8). Mesma regra da consulta ORM acima.
        """
        rows = (await session.execute(
            text("SELECT id, tenant_id, role, is_active, hashed_password, token_version "
                 "FROM public.credly_auth_find_login(:email, :cnpj)"),
            {"email": email, "cnpj": tenant_cnpj},
        )).all()
        if len(rows) != 1:
            return None
        row = rows[0]
        return AuthUser(id=row.id, tenant_id=row.tenant_id, role=row.role,
                        is_active=row.is_active, password_hash=row.hashed_password,
                        token_version=row.token_version or 0)


class Argon2PasswordVerifier:
    async def verify(self, password: str, password_hash: str | None) -> bool:
        return await asyncio.to_thread(verify_password, password,
                                       password_hash if password_hash is not None else DUMMY_PASSWORD_HASH)


# Compatibility for callers of the original login issuer.
from app.infrastructure.tokens import TokenService as JwtTokenIssuer
