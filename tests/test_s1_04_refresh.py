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
    app.state.token_denylist = denylist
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
            assert body["refresh_token"] != tokens["refresh_token"]
            assert body["token_type"] == "bearer"
            # New access token must be usable on /auth/me
            me = await client.get("/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
            assert me.status_code == 200

    asyncio.run(scenario())


def test_reusing_rotated_refresh_revokes_the_whole_session_family():
    async def scenario():
        async with environment() as (client, *_):
            tokens = await do_login(client)
            rotated = await client.post(
                "/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
            )
            assert rotated.status_code == 200
            new_refresh = rotated.json()["refresh_token"]

            assert (await client.post(
                "/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
            )).status_code == 401
            assert (await client.post(
                "/auth/refresh", json={"refresh_token": new_refresh}
            )).status_code == 401

    asyncio.run(scenario())


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def refresh(client, token: str):
    return await client.post("/auth/refresh", json={"refresh_token": token})


def test_each_refresh_rotates_and_only_the_newest_token_works():
    async def scenario():
        async with environment() as (client, *_):
            tokens = await do_login(client)
            first = (await refresh(client, tokens["refresh_token"])).json()
            second = await refresh(client, first["refresh_token"])
            assert second.status_code == 200
            assert second.json()["refresh_token"] not in (tokens["refresh_token"], first["refresh_token"])
            # Os access tokens emitidos antes da rotação continuam valendo até expirarem.
            assert (await client.get("/auth/me", headers=bearer(first["access_token"]))).status_code == 200
            assert (await client.get("/auth/me", headers=bearer(second.json()["access_token"]))).status_code == 200

    asyncio.run(scenario())


def test_reuse_detection_also_revokes_the_access_tokens_of_the_session():
    async def scenario():
        async with environment() as (client, *_):
            tokens = await do_login(client)
            rotated = (await refresh(client, tokens["refresh_token"])).json()
            assert (await client.get("/auth/me", headers=bearer(rotated["access_token"]))).status_code == 200

            # Alguém reapresenta o refresh token antigo (cópia/replay): derruba a sessão toda.
            assert (await refresh(client, tokens["refresh_token"])).status_code == 401
            for access in (tokens["access_token"], rotated["access_token"]):
                assert (await client.get("/auth/me", headers=bearer(access))).status_code == 401
            assert (await refresh(client, rotated["refresh_token"])).status_code == 401

    asyncio.run(scenario())


def test_reuse_or_logout_of_one_session_leaves_the_others_alone():
    async def scenario():
        async with environment() as (client, *_):
            phone, laptop = await do_login(client), await do_login(client)
            assert (await client.post("/auth/logout", json={"refresh_token": phone["refresh_token"]})).status_code == 204
            assert (await client.get("/auth/me", headers=bearer(phone["access_token"]))).status_code == 401
            assert (await client.get("/auth/me", headers=bearer(laptop["access_token"]))).status_code == 200
            assert (await refresh(client, laptop["refresh_token"])).status_code == 200

    asyncio.run(scenario())


def test_concurrent_refreshes_with_the_same_token_rotate_only_once():
    async def scenario():
        async with environment() as (client, *_):
            tokens = await do_login(client)
            responses = await asyncio.gather(
                *(refresh(client, tokens["refresh_token"]) for _ in range(6))
            )
            assert sorted(r.status_code for r in responses) == [200] + [401] * 5

    asyncio.run(scenario())


def test_refresh_token_revoked_by_the_old_jti_denylist_stays_revoked():
    """Logout feito antes da rotação gravava só o jti; esses tokens não podem voltar a valer."""
    async def scenario():
        async with environment() as (client, _, redis, _):
            tokens = await do_login(client)
            import jwt
            jti = jwt.decode(tokens["refresh_token"], options={"verify_signature": False})["jti"]
            await redis.setex(f"auth:denylist:{jti}", 600, "1")
            assert (await refresh(client, tokens["refresh_token"])).status_code == 401

    asyncio.run(scenario())


def test_refresh_token_issued_before_session_ids_still_works_and_is_upgraded():
    async def scenario():
        import time, jwt
        async with environment() as (client, _, __, user):
            now = int(time.time())
            legacy = jwt.encode({
                "sub": str(user.id), "tenant_id": str(user.tenant_id), "role": "colaborador",
                "type": "refresh", "iat": now, "exp": now + 600, "iss": "costly",
                "aud": "costly-api", "jti": str(uuid4()), "tv": 0,
            }, SECRET, algorithm="HS256")
            rotated = await refresh(client, legacy)
            assert rotated.status_code == 200
            claims = jwt.decode(rotated.json()["refresh_token"], SECRET, algorithms=["HS256"],
                                audience="costly-api", issuer="costly")
            assert claims["sid"]
            assert (await refresh(client, legacy)).status_code == 401

    asyncio.run(scenario())


def test_rejected_refresh_does_not_burn_the_token():
    """Usuário desativado é recusado antes de consumir: o token não vira 'reuso' depois."""
    async def scenario():
        async with environment() as (client, app, redis, user):
            tokens = await do_login(client)
            async with app.state.sessions() as session:
                stored = await session.scalar(select(User))
                stored.is_active = False
                await session.commit()
            assert (await refresh(client, tokens["refresh_token"])).status_code == 401
            assert not await redis.keys("auth:session:*")
            assert not await redis.keys("auth:denylist:*")

    asyncio.run(scenario())


def test_session_denylist_outage_fails_closed_on_authenticated_routes():
    async def scenario():
        from unittest.mock import patch
        from redis.exceptions import ConnectionError
        async with environment() as (client, _, redis, _):
            tokens = await do_login(client)
            with patch.object(redis, "exists", side_effect=ConnectionError("internal detail")):
                response = await client.get("/auth/me", headers=bearer(tokens["access_token"]))
            assert response.status_code == 503
            assert response.json() == {"detail": "Autenticação indisponível"}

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

            access = await client.get(
                "/auth/me", headers={"Authorization": f"Bearer {tokens['access_token']}"}
            )
            assert access.status_code == 401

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
