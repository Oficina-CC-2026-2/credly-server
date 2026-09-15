import asyncio
from contextlib import asynccontextmanager
from unittest.mock import patch
from uuid import uuid4

import httpx
import jwt
import pytest
from fakeredis.aioredis import FakeRedis
from redis.exceptions import ConnectionError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.security import DUMMY_PASSWORD_HASH, hash_password, verify_password
from app.infrastructure.settings import Settings
from app.main import build_login, create_app
from app.infrastructure.models import Base, Tenant, User
from app.infrastructure.rate_limit import LoginRateLimiter

PASSWORD = "test-only-password-unique"
SECRET = "test-only-signing-key-with-at-least-32-bytes"
EMAIL = "person@example.test"
PASSWORD_HASH = hash_password(PASSWORD)


@asynccontextmanager
async def environment(active=True):
    engine = create_async_engine("sqlite+aiosqlite://", hide_parameters=True)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        tenant = Tenant(name="Test", cnpj="00000000000000", plan="test")
        session.add(tenant)
        await session.flush()
        user = User(tenant_id=tenant.id, name="Test", email=EMAIL,
                    hashed_password=PASSWORD_HASH, role="colaborador", is_active=active)
        session.add(user)
        await session.commit()
    redis = FakeRedis()
    app = create_app(Settings(jwt_secret=SECRET, _env_file=None))
    app.state.sessions = sessions
    app.state.login_limiter = LoginRateLimiter(redis)
    app.state.login_use_case = build_login(app.state.settings, sessions, app.state.login_limiter)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        try:
            yield client, app, redis, user
        finally:
            await redis.aclose()
            await engine.dispose()


async def login(client, password=PASSWORD, email=EMAIL, tenant_cnpj=None, **kwargs):
    payload = {"email": email, "password": password}
    if tenant_cnpj is not None:
        payload["tenant_cnpj"] = tenant_cnpj
    return await client.post("/auth/login", json=payload, **kwargs)


def test_password_hashing():
    first, second = hash_password(PASSWORD), hash_password(PASSWORD)
    assert first != second
    assert first.startswith("$argon2id$")
    assert PASSWORD not in first
    assert verify_password(PASSWORD, first)
    assert not verify_password("wrong", first)
    assert not verify_password(PASSWORD, "invalid hash")


def test_valid_login_tokens_and_storage(caplog):
    async def scenario():
        async with environment() as (client, app, _, user):
            response = await login(client, email=f"  {EMAIL.upper()}  ")
            assert response.status_code == 200
            body = response.json()
            assert set(body) == {"access_token", "refresh_token", "token_type", "expires_in"}
            assert body["expires_in"] == 1800 and body["token_type"] == "bearer"
            assert response.headers["cache-control"] == "no-store"
            claims = []
            for name, seconds, kind in [("access_token", 1800, "access"), ("refresh_token", 604800, "refresh")]:
                token = jwt.decode(body[name], SECRET, algorithms=["HS256"], audience="costly-api", issuer="costly")
                assert token["sub"] == str(user.id)
                assert token["tenant_id"] == str(user.tenant_id)
                assert token["role"] == "colaborador"
                assert token["exp"] - token["iat"] == seconds
                assert token["type"] == kind
                assert "password" not in token and "email" not in token
                claims.append(token)
            assert claims[0]["jti"] != claims[1]["jti"]
            with pytest.raises(jwt.InvalidSignatureError):
                jwt.decode(body["access_token"], "different-key", algorithms=["HS256"], audience="costly-api")
            async with app.state.sessions() as session:
                stored = await session.scalar(select(User))
                assert stored.hashed_password == PASSWORD_HASH
                assert PASSWORD not in repr(stored.__dict__)
            assert PASSWORD not in response.text
    asyncio.run(scenario())
    assert PASSWORD not in caplog.text


@pytest.mark.parametrize("active,password,email", [
    (True, "wrong", EMAIL), (True, PASSWORD, "missing@example.test"), (False, PASSWORD, EMAIL),
])
def test_identical_unauthorized_and_always_verify(active, password, email, caplog):
    async def scenario():
        async with environment(active) as (client, _, _, _):
            with patch("app.infrastructure.auth.verify_password", wraps=verify_password) as verify:
                response = await login(client, password, email)
            assert response.status_code == 401
            assert response.json() == {"detail": "Credenciais inválidas"}
            assert response.headers["www-authenticate"] == "Bearer"
            verify.assert_called_once()
            assert verify.call_args.args[1] == (DUMMY_PASSWORD_HASH if email != EMAIL else PASSWORD_HASH)
    asyncio.run(scenario())
    assert PASSWORD not in caplog.text


def test_block_reset_and_ip_isolation():
    async def scenario():
        async with environment() as (client, app, redis, _):
            for _ in range(4):
                assert (await login(client, "wrong")).status_code == 401
            assert (await login(client)).status_code == 200
            for _ in range(5):
                assert (await login(client, "wrong")).status_code == 401
            blocked = await login(client, headers={"X-Forwarded-For": "192.0.2.9"})
            assert blocked.status_code == 429
            assert 0 < int(blocked.headers["retry-after"]) <= 900
            assert await redis.ttl("auth:login:{127.0.0.1}:blocked") > 0
            transport = httpx.ASGITransport(app=app, client=("192.0.2.1", 123))
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as other:
                assert (await login(other)).status_code == 200
    asyncio.run(scenario())


def test_redis_failure_is_closed():
    async def scenario():
        async with environment() as (client, _, redis, _):
            with patch.object(redis, "eval", side_effect=ConnectionError("internal detail")):
                response = await login(client)
            assert response.status_code == 503
            assert response.json() == {"detail": "Autenticação indisponível"}
    asyncio.run(scenario())


def test_expiry_and_atomic_concurrent_failures():
    async def scenario():
        async with FakeRedis() as redis:
            limiter = LoginRateLimiter(redis, attempts=5, window_seconds=1)
            await limiter.transition("ip", "failure")
            await asyncio.sleep(1.1)
            for _ in range(4):
                await limiter.transition("ip", "failure")
            assert await limiter.transition("ip") == 0
            await limiter.transition("ip", "failure")
            assert await limiter.transition("ip") > 0
            await asyncio.sleep(1.1)
            assert await limiter.transition("ip") == 0
            outcomes = await asyncio.gather(*(limiter.transition("parallel", "failure") for _ in range(20)))
            assert outcomes.count(0) == 5
            assert await limiter.transition("parallel", "success") > 0
    asyncio.run(scenario())


def test_validation_never_echoes_password():
    async def scenario():
        async with environment() as (client, _, _, _):
            for password in ["x" * 1025, {"secret": PASSWORD}]:
                response = await login(client, password)
                assert response.status_code == 422
                assert PASSWORD not in response.text
                assert "x" * 1025 not in response.text
                assert all("input" not in error for error in response.json()["detail"])
    asyncio.run(scenario())


def test_email_unique_across_tenants():
    async def scenario():
        async with environment() as (_, app, _, user):
            async with app.state.sessions() as session:
                # Same email, different tenant -> Should succeed
                tenant = Tenant(name="Other", cnpj="11111111111111", plan="test")
                session.add(tenant)
                await session.flush()
                session.add(User(id=uuid4(), tenant_id=tenant.id, name="Other", email=EMAIL,
                                 hashed_password=PASSWORD_HASH, role="colaborador"))
                await session.commit()

                # Same email, same tenant -> Should fail
                session.add(User(id=uuid4(), tenant_id=user.tenant_id, name="Duplicate", email=EMAIL,
                                 hashed_password=PASSWORD_HASH, role="colaborador"))
                with pytest.raises(IntegrityError):
                    await session.commit()
    asyncio.run(scenario())


def test_duplicate_email_requires_tenant_and_logs_into_selected_tenant():
    async def scenario():
        async with environment() as (client, app, _, first_user):
            async with app.state.sessions() as session:
                second_tenant = Tenant(name="Other", cnpj="11111111111111", plan="test")
                session.add(second_tenant)
                await session.flush()
                session.add(User(
                    tenant_id=second_tenant.id,
                    name="Other",
                    email=EMAIL,
                    hashed_password=PASSWORD_HASH,
                    role="colaborador",
                ))
                await session.commit()

            ambiguous = await login(client)
            assert ambiguous.status_code == 401
            assert ambiguous.json() == {"detail": "Credenciais inválidas"}

            first = await login(client, tenant_cnpj="00000000000000")
            second = await login(client, tenant_cnpj="11111111111111")
            unknown = await login(client, tenant_cnpj="99999999999999")

            assert first.status_code == 200
            assert second.status_code == 200
            assert unknown.status_code == 401

            first_claims = jwt.decode(
                first.json()["access_token"], SECRET, algorithms=["HS256"],
                audience="costly-api", issuer="costly",
            )
            second_claims = jwt.decode(
                second.json()["access_token"], SECRET, algorithms=["HS256"],
                audience="costly-api", issuer="costly",
            )
            assert first_claims["tenant_id"] == str(first_user.tenant_id)
            assert second_claims["tenant_id"] == str(second_tenant.id)

    asyncio.run(scenario())


def test_short_secret_rejected():
    with pytest.raises(ValueError):
        Settings(jwt_secret="short", _env_file=None)


@pytest.mark.parametrize("error", [OSError("connection refused"), TimeoutError(),
                                  IntegrityError("query", {}, Exception("database error"))])
def test_database_failure_does_not_expose_details(error):
    async def scenario():
        async with environment() as (client, app, _, _):
            with patch.object(app.state.login_use_case.users, "sessions", side_effect=error):
                response = await login(client)
            assert response.status_code == 503
            assert response.json() == {"detail": "Autenticação indisponível"}
    asyncio.run(scenario())


def test_lifespan_wires_database_and_closes_resources():
    async def scenario():
        app = create_app(Settings(jwt_secret=SECRET, database_url="sqlite+aiosqlite://", _env_file=None))
        redis = FakeRedis()
        with patch("app.main.Redis.from_url", return_value=redis):
            async with app.router.lifespan_context(app):
                assert app.state.login_limiter.redis is redis
                async with app.state.sessions() as session:
                    connection = await session.connection()
                    await connection.run_sync(Base.metadata.create_all)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                    response = await login(client)
                    assert response.status_code == 401
    asyncio.run(scenario())


def test_missing_configuration_returns_503():
    async def scenario():
        app = create_app(Settings(jwt_secret=None, database_url=None, _env_file=None))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert (await login(client)).status_code == 503
    asyncio.run(scenario())
