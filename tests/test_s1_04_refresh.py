"""Integration tests for S1-04: /auth/refresh, /auth/logout, /auth/me."""
import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

import httpx
import pytest
from fakeredis.aioredis import FakeRedis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.session import GetMe, Logout, RefreshSession
from app.core.security import hash_password
from app.infrastructure.models import Base, Tenant, User, UserRole
from app.infrastructure.rate_limit import LoginRateLimiter
from app.infrastructure.session import (
    RedisTokenDenylist, SqlAlchemyUserByIdRepository, SqlAlchemyUserSessionRepository,
)
from app.infrastructure.settings import Settings
from app.main import build_login, create_app

SECRET = "test-only-signing-key-with-at-least-32-bytes"
PASSWORD = "test-only-password-unique"
EMAIL = "colab@empresaa.test"


@asynccontextmanager
async def environment():
    engine = create_async_engine("sqlite+aiosqlite://", hide_parameters=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async with sessions() as session:
        tenant = Tenant(name="Empresa A", cnpj="00000000000000", plan="test")
        session.add(tenant)
        await session.flush()
        user = User(
            tenant_id=tenant.id,
            name="Colaborador A",
            email=EMAIL,
            hashed_password=hash_password(PASSWORD),
            role=UserRole.colaborador,
        )
        session.add(user)
        await session.commit()

    redis = FakeRedis()
    settings = Settings(jwt_secret=SECRET, _env_file=None)
    app = create_app(settings)
    app.state.sessions = sessions
    app.state.login_limiter = LoginRateLimiter(redis)
    app.state.login_use_case = build_login(settings, sessions, app.state.login_limiter)

    from app.infrastructure.tokens import TokenService
    token_service = TokenService(SECRET)
    denylist = RedisTokenDenylist(redis)
    app.state.refresh_use_case = RefreshSession(
        token_service, denylist, SqlAlchemyUserSessionRepository(sessions)
    )
    app.state.logout_use_case = Logout(token_service, denylist)
    app.state.get_me_use_case = GetMe(SqlAlchemyUserByIdRepository(sessions))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        try:
            yield client, app, redis, user
        finally:
            await redis.aclose()
            await engine.dispose()


async def do_login(client) -> dict:
    resp = await client.post("/auth/login", json={"email": EMAIL, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return resp.json()


# ── /auth/refresh ────────────────────────────────────────────────────────────

def test_valid_refresh_returns_new_access_token():
    async def scenario():
        async with environment() as (client, *_):
            tokens = await do_login(client)
            resp = await client.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
            assert resp.status_code == 200
            body = resp.json()
            assert "access_token" in body
            assert body["token_type"] == "bearer"
            # New access token must be usable on /auth/me
            me = await client.get("/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
            assert me.status_code == 200

    asyncio.run(scenario())


def test_expired_refresh_token_returns_401():
    async def scenario():
        import time, jwt
        async with environment() as (client, *_):
            # Manually craft an already-expired refresh token
            now = int(time.time())
            claims = {
                "sub": str(uuid4()),
                "tenant_id": str(uuid4()),
                "role": "colaborador",
                "type": "refresh",
                "iat": now - 700000,
                "exp": now - 1,           # already expired
                "iss": "costly",
                "aud": "costly-api",
                "jti": str(uuid4()),
            }
            expired_token = jwt.encode(claims, SECRET, algorithm="HS256")
            resp = await client.post("/auth/refresh", json={"refresh_token": expired_token})
            assert resp.status_code == 401

    asyncio.run(scenario())


# ── /auth/logout ─────────────────────────────────────────────────────────────

def test_after_logout_refresh_token_returns_401():
    async def scenario():
        async with environment() as (client, *_):
            tokens = await do_login(client)
            refresh = tokens["refresh_token"]

            # Logout: should always return 204
            resp = await client.post("/auth/logout", json={"refresh_token": refresh})
            assert resp.status_code == 204

            # Same refresh token must now be rejected
            resp2 = await client.post("/auth/refresh", json={"refresh_token": refresh})
            assert resp2.status_code == 401

    asyncio.run(scenario())


def test_logout_is_idempotent():
    async def scenario():
        async with environment() as (client, *_):
            tokens = await do_login(client)
            refresh = tokens["refresh_token"]

            # First logout
            r1 = await client.post("/auth/logout", json={"refresh_token": refresh})
            assert r1.status_code == 204

            # Second logout with same token → still 204, not an error
            r2 = await client.post("/auth/logout", json={"refresh_token": refresh})
            assert r2.status_code == 204

    asyncio.run(scenario())


# ── /auth/me ──────────────────────────────────────────────────────────────────

def test_me_without_token_returns_401():
    async def scenario():
        async with environment() as (client, *_):
            resp = await client.get("/auth/me")
            assert resp.status_code == 401

    asyncio.run(scenario())


def test_me_with_valid_token_returns_user_data():
    async def scenario():
        async with environment() as (client, _, __, user):
            tokens = await do_login(client)
            resp = await client.get(
                "/auth/me",
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["id"] == str(user.id)
            assert body["email"] == EMAIL
            assert body["name"] == "Colaborador A"
            assert body["role"] == "colaborador"
            assert body["tenant_id"] == str(user.tenant_id)
            assert body["tenant_name"] == "Empresa A"

    asyncio.run(scenario())


def test_me_with_refresh_token_returns_401():
    """Refresh token must not be accepted as access token on /auth/me."""
    async def scenario():
        async with environment() as (client, *_):
            tokens = await do_login(client)
            resp = await client.get(
                "/auth/me",
                headers={"Authorization": f"Bearer {tokens['refresh_token']}"},
            )
            assert resp.status_code == 401

    asyncio.run(scenario())


def test_me_returns_404_when_token_user_no_longer_exists():
    async def scenario():
        async with environment() as (client, app, _, user):
            tokens = await do_login(client)

            class EmptyRepository:
                async def find_by_id(self, user_id):
                    assert user_id == user.id
                    return None

            app.state.get_me_use_case = GetMe(EmptyRepository())
            response = await client.get(
                "/auth/me",
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
            )

            assert response.status_code == 404
            assert response.json() == {"detail": "Usuário não encontrado"}

    asyncio.run(scenario())
