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
async def environment(active=True, **limits):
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
    app.state.login_limiter = LoginRateLimiter(redis, **limits)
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
            assert body["expires_in"] == 300 and body["token_type"] == "bearer"
            assert response.headers["cache-control"] == "no-store"
            claims = []
            for name, seconds, kind in [("access_token", 300, "access"), ("refresh_token", 604800, "refresh")]:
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


def test_ip_block_is_not_reset_by_a_successful_login_and_is_isolated_per_ip():
    async def scenario():
        async with environment() as (client, app, redis, _):
            for _ in range(4):
                assert (await login(client, "wrong")).status_code == 401
            assert (await login(client)).status_code == 200
            # A senha certa não zerou as 4 falhas do IP: a quinta fecha o bloqueio.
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


def test_successful_login_does_not_clear_failures_from_the_ip():
    async def scenario():
        async with FakeRedis() as redis:
            limiter = LoginRateLimiter(redis, attempts=5, window_seconds=900)
            for _ in range(4):
                assert await limiter.transition("shared-ip", "failure") == 0

            assert await limiter.transition("shared-ip", "success") == 0
            assert await limiter.transition("shared-ip", "failure") == 0
            assert await limiter.transition("shared-ip") > 0

    asyncio.run(scenario())


def test_account_block_uses_exponential_backoff_with_cap_and_hashed_keys():
    async def scenario():
        async with FakeRedis() as redis:
            limiter = LoginRateLimiter(
                redis,
                account_attempts=2,
                account_window_seconds=60,
                account_backoff_seconds=10,
                account_max_backoff_seconds=30,
            )
            account = "pessoa@example.test\x0011222333000181"
            async def expire_block():
                (key,) = [k for k in await redis.keys("auth:login:account:*:blocked")]
                ttl = await redis.ttl(key)
                await redis.delete(key)
                return ttl

            assert await limiter.transition_account(account) == 0
            assert await limiter.transition_account(account, "failure") == 0
            assert await limiter.transition_account(account, "failure") == 0  # fecha o bloqueio
            assert 0 < await limiter.transition_account(account) <= 10
            assert await expire_block() <= 10

            # Falha seguinte, já com o bloqueio vencido: o backoff dobra (20) e depois fica no teto (30).
            assert await limiter.transition_account(account, "failure") == 0
            assert 10 < await limiter.transition_account(account) <= 20
            await expire_block()
            assert await limiter.transition_account(account, "failure") == 0
            assert 20 < await limiter.transition_account(account) <= 30
            await expire_block()
            assert await limiter.transition_account(account, "failure") == 0
            assert 20 < await limiter.transition_account(account) <= 30

            # O contador sobrevive ao bloqueio: a escalada não recomeça a cada janela.
            (failures_key,) = await redis.keys("auth:login:account:*:failures")
            assert await redis.ttl(failures_key) > 60

            keys = [key.decode() for key in await redis.keys("auth:login:account:*")]
            assert keys and not any("pessoa" in key or "11222333000181" in key for key in keys)

            # Só a senha certa zera as falhas; as falhas de outra conta não entram na conta.
            await expire_block()
            await limiter.transition_account(account, "success")
            assert await limiter.transition_account(account, "failure") == 0
            assert await limiter.transition_account(account) == 0
            assert await limiter.transition_account("outra@example.test\x00-", "failure") == 0

    asyncio.run(scenario())


def test_failures_during_the_block_do_not_extend_it():
    async def scenario():
        async with FakeRedis() as redis:
            limiter = LoginRateLimiter(redis, account_attempts=1, account_backoff_seconds=30)
            account = "pessoa@example.test\x00-"
            await limiter.transition_account(account, "failure")
            first = await limiter.transition_account(account)
            for _ in range(5):
                assert await limiter.transition_account(account, "failure") > 0
            assert await limiter.transition_account(account) <= first
    asyncio.run(scenario())


async def login_from(app, ip, password=PASSWORD, email=EMAIL, **kwargs):
    transport = httpx.ASGITransport(app=app, client=(ip, 1234))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await login(client, password, email, **kwargs)


def test_alternating_a_successful_login_does_not_evade_the_ip_limit():
    """Relatório: o sucesso zerava o contador do IP, então bastava intercalar a própria conta."""
    async def scenario():
        async with environment() as (client, app, _, user):
            async with app.state.sessions() as session:
                session.add(User(tenant_id=user.tenant_id, name="Atacante", email="atacante@example.test",
                                 hashed_password=PASSWORD_HASH, role="colaborador"))
                await session.commit()
            for round_ in range(4):
                assert (await login(client, "wrong", email=f"vitima{round_}@example.test")).status_code == 401
            assert (await login(client, email="atacante@example.test")).status_code == 200
            # Com o contador intacto, a quinta falha do mesmo IP fecha o bloqueio...
            assert (await login(client, "wrong", email="vitima4@example.test")).status_code == 401
            # ...e nem a conta própria passa até a janela acabar.
            assert (await login(client, email="atacante@example.test")).status_code == 429
    asyncio.run(scenario())


def test_account_block_spans_ips_and_blocks_even_the_correct_password():
    async def scenario():
        async with environment(account_attempts=3) as (_, app, _, _):
            for index in range(3):
                assert (await login_from(app, f"192.0.2.{10 + index}", "wrong")).status_code == 401
            with patch("app.infrastructure.auth.verify_password", wraps=verify_password) as verify:
                blocked = await login_from(app, "192.0.2.99")
            assert blocked.status_code == 429
            assert blocked.json() == {"detail": "Muitas tentativas. Tente novamente mais tarde."}
            assert 0 < int(blocked.headers["retry-after"]) <= 30
            verify.assert_not_called()  # bloqueada, a senha nem é verificada
            # Outra conta, do mesmo tenant, segue livre.
            async with app.state.sessions() as session:
                tenant_id = await session.scalar(select(Tenant.id))
                session.add(User(tenant_id=tenant_id, name="Outra", email="outra@example.test",
                                 hashed_password=PASSWORD_HASH, role="colaborador"))
                await session.commit()
            assert (await login_from(app, "192.0.2.99", email="outra@example.test")).status_code == 200
    asyncio.run(scenario())


def test_account_block_looks_the_same_for_unknown_accounts():
    """Sem oráculo: conta que não existe é bloqueada exatamente como a que existe."""
    async def scenario():
        async with environment(account_attempts=3) as (_, app, _, _):
            observed = {}
            for email in (EMAIL, "ninguem@example.test"):
                statuses, headers = [], None
                for index in range(5):
                    response = await login_from(app, f"198.51.100.{index}", "wrong", email=email)
                    statuses.append(response.status_code)
                    if response.status_code == 429:
                        headers = (response.json(), "retry-after" in response.headers)
                observed[email] = (statuses, headers)
            assert observed[EMAIL] == observed["ninguem@example.test"]
            assert observed[EMAIL][0] == [401, 401, 401, 429, 429]
    asyncio.run(scenario())


def test_a_single_ip_cannot_lock_someone_elses_account():
    """O limite por conta (10) fica acima do por IP (5): um IP sozinho é barrado antes."""
    async def scenario():
        async with environment() as (client, app, _, _):
            statuses = [(await login(client, "wrong")).status_code for _ in range(8)]
            assert statuses == [401] * 5 + [429] * 3
            assert (await login_from(app, "203.0.113.5")).status_code == 200
    asyncio.run(scenario())


def test_correct_password_resets_only_the_account_failures():
    async def scenario():
        async with environment(account_attempts=3) as (_, app, _, _):
            for index in range(2):
                assert (await login_from(app, f"192.0.2.{20 + index}", "wrong")).status_code == 401
            assert (await login_from(app, "192.0.2.30")).status_code == 200
            for index in range(2):
                assert (await login_from(app, f"192.0.2.{40 + index}", "wrong")).status_code == 401
            assert (await login_from(app, "192.0.2.50")).status_code == 200
    asyncio.run(scenario())


def test_account_key_ignores_case_and_spaces_but_not_the_tenant():
    async def scenario():
        async with environment(account_attempts=3) as (_, app, _, _):
            for index, email in enumerate((EMAIL, f"  {EMAIL.upper()}  ", EMAIL)):
                assert (await login_from(app, f"192.0.2.{60 + index}", "wrong", email=email)).status_code == 401
            assert (await login_from(app, "192.0.2.70")).status_code == 429
            assert (await login_from(app, "192.0.2.71", tenant_cnpj="00000000000000")).status_code == 200
    asyncio.run(scenario())


def test_account_limiter_redis_failure_is_closed():
    async def scenario():
        async with environment() as (client, _, redis, _):
            original = redis.eval

            async def flaky(script, numkeys, *keys_and_args):
                if "account" in keys_and_args[0]:
                    raise ConnectionError("internal detail")
                return await original(script, numkeys, *keys_and_args)

            with patch.object(redis, "eval", side_effect=flaky):
                response = await login(client)
            assert response.status_code == 503
            assert response.json() == {"detail": "Autenticação indisponível"}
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
