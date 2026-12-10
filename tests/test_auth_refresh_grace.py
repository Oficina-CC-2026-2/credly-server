"""Rotação do refresh token com tolerância: o refresh imediatamente anterior, repetido dentro de
uma janela curta, devolve o MESMO par já emitido (app e cookie do painel).

Cada cenário roda contra o fakeredis (script Lua incluso) e, quando há Redis de verdade
(`S503_REAL_DATABASES=1` e `CREDLY_REDIS_URL`), também contra ele: o script é o mesmo, mas a
atomicidade e a expiração só valem de fato no servidor real.
"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie
from unittest.mock import patch

import httpx
import jwt
import pytest
from fakeredis.aioredis import FakeRedis
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.session import (
    REFRESH_CONSUMED, REFRESH_GRACE, REFRESH_REUSED, REFRESH_REVOKED, GetMe, Logout, RefreshSession,
)
from app.core.security import hash_password
from app.infrastructure.models import Base, Tenant, User, UserRole
from app.infrastructure.rate_limit import LoginRateLimiter
from app.infrastructure.session import (
    RedisTokenDenylist, SqlAlchemyUserByIdRepository, SqlAlchemyUserSessionRepository,
)
from app.infrastructure.settings import Settings
from app.infrastructure.tokens import TokenService
from app.main import _DevSqliteTokenDenylist, build_login, create_app

SECRET = "test-only-signing-key-with-at-least-32-bytes"
PASSWORD = "test-only-password-unique"
EMAIL = "colab@empresaa.test"
REAL_REDIS_URL = os.getenv("CREDLY_REDIS_URL") if os.getenv("S503_REAL_DATABASES") == "1" else None
OWNER_URL = "postgresql+asyncpg://credly:owner-secret@127.0.0.1:1/credly"
APP_URL = "postgresql+asyncpg://api_user:app-secret@127.0.0.1:1/credly"


@pytest.fixture(params=["fakeredis", "redis"])
def backend(request):
    if request.param == "redis" and not REAL_REDIS_URL:
        pytest.skip("Exige Redis real (S503_REAL_DATABASES=1 e CREDLY_REDIS_URL)")
    return request.param


@asynccontextmanager
async def environment(backend: str = "fakeredis", grace: int = 10):
    engine = create_async_engine("sqlite+aiosqlite://", hide_parameters=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        tenant = Tenant(name="Empresa A", cnpj="00000000000000", plan="test")
        session.add(tenant)
        await session.flush()
        session.add(User(tenant_id=tenant.id, name="Colaborador A", email=EMAIL,
                         hashed_password=hash_password(PASSWORD), role=UserRole.colaborador))
        await session.commit()

    redis = Redis.from_url(REAL_REDIS_URL) if backend == "redis" else FakeRedis()
    existing = set(await redis.keys("auth:*")) if backend == "redis" else set()
    settings = Settings(jwt_secret=SECRET, _env_file=None, auth_refresh_reuse_grace_seconds=grace)
    app = create_app(settings)
    app.state.sessions = sessions
    app.state.login_limiter = LoginRateLimiter(redis)
    app.state.login_use_case = build_login(settings, sessions, app.state.login_limiter)
    token_service = TokenService(SECRET)
    denylist = RedisTokenDenylist(redis)
    app.state.refresh_use_case = RefreshSession(
        token_service, denylist, SqlAlchemyUserSessionRepository(sessions),
        settings.refresh_token_ttl_seconds, settings.auth_refresh_reuse_grace_seconds,
    )
    app.state.logout_use_case = Logout(token_service, denylist, settings.refresh_token_ttl_seconds)
    app.state.token_denylist = denylist
    app.state.get_me_use_case = GetMe(SqlAlchemyUserByIdRepository(sessions))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        try:
            yield client, redis, sessions
        finally:
            if backend == "redis":  # não deixa lixo no Redis compartilhado
                created = set(await redis.keys("auth:*")) - existing
                if created:
                    await redis.delete(*created)
            await redis.aclose()
            await engine.dispose()


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def claims_of(token: str) -> dict:
    return jwt.decode(token, SECRET, algorithms=["HS256"], audience="costly-api", issuer="costly")


async def login(client) -> dict:
    response = await client.post("/auth/login", json={"email": EMAIL, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return response.json()


async def refresh(client, token: str) -> httpx.Response:
    return await client.post("/auth/refresh", json={"refresh_token": token})


def pair(response: httpx.Response) -> tuple[str, str]:
    body = response.json()
    return body["access_token"], body["refresh_token"]


async def alive(client, access: str) -> bool:
    return (await client.get("/auth/me", headers=bearer(access))).status_code == 200


async def session_keys(redis, token: str) -> dict:
    """Chaves do Redis da sessão do token -> TTL (a sessão é o `sid` das claims)."""
    sid = claims_of(token)["sid"]
    return {key.decode(): await redis.ttl(key) for key in await redis.keys(f"*{{{sid}}}*")}


async def set_user(sessions, **values) -> None:
    async with sessions() as db:
        user = await db.scalar(select(User))
        for field, value in values.items():
            setattr(user, field, value)
        await db.commit()


async def set_tenant_status(sessions, status: str) -> None:
    async with sessions() as db:
        tenant = await db.scalar(select(Tenant))
        tenant.status = status
        await db.commit()


# ── app: refresh no corpo ─────────────────────────────────────────────────────────────

def test_retry_within_the_window_returns_the_same_pair_and_does_not_revoke(backend):
    async def scenario():
        async with environment(backend) as (client, redis, _):
            first = await login(client)
            rotated = await refresh(client, first["refresh_token"])
            assert rotated.status_code == 200
            access, newest = pair(rotated)

            # A resposta "se perdeu": o app repete com o refresh antigo.
            retry = await refresh(client, first["refresh_token"])
            assert retry.status_code == 200
            assert pair(retry) == (access, newest)
            assert retry.json()["token_type"] == "bearer"

            # Nenhum terceiro par: só o refresh original foi marcado como trocado, e a
            # sessão não foi revogada.
            keys = await session_keys(redis, access)
            assert [key for key in keys if ":revoked" in key] == []
            assert len([key for key in keys if "auth:denylist:" in key]) == 1
            assert await alive(client, access) and await alive(client, first["access_token"])

    asyncio.run(scenario())


def test_the_returned_pair_works_access_and_refresh(backend):
    async def scenario():
        async with environment(backend) as (client, _, __):
            first = await login(client)
            await refresh(client, first["refresh_token"])
            retry = await refresh(client, first["refresh_token"])
            access, newest = pair(retry)

            assert await alive(client, access)
            claims = claims_of(newest)
            assert claims["type"] == "refresh" and claims["sid"] == claims_of(first["refresh_token"])["sid"]
            # O refresh devolvido rotaciona normalmente e a cadeia continua.
            following = await refresh(client, newest)
            assert following.status_code == 200
            assert pair(following)[1] not in (first["refresh_token"], newest)
            assert await alive(client, pair(following)[0])

    asyncio.run(scenario())


def test_repeated_retries_within_the_window_keep_returning_the_same_pair(backend):
    async def scenario():
        async with environment(backend) as (client, _, __):
            first = await login(client)
            original = pair(await refresh(client, first["refresh_token"]))
            for _ in range(4):
                retry = await refresh(client, first["refresh_token"])
                assert retry.status_code == 200
                assert pair(retry) == original
            assert await alive(client, original[0])

    asyncio.run(scenario())


def test_retry_after_the_window_is_reuse_and_revokes_the_session(backend, caplog):
    async def scenario():
        async with environment(backend, grace=1) as (client, redis, _):
            first = await login(client)
            access, newest = pair(await refresh(client, first["refresh_token"]))
            await asyncio.sleep(1.2)

            with caplog.at_level(logging.INFO, logger="credly.security"):
                late = await refresh(client, first["refresh_token"])
            assert late.status_code == 401
            assert any("reutilizado" in record.getMessage() for record in caplog.records)
            assert not await alive(client, access)
            assert (await refresh(client, newest)).status_code == 401
            # Sessão revogada: o par guardado também não fica esperando.
            assert not [key for key in await session_keys(redis, access) if key.endswith(":grace")]

    asyncio.run(scenario())


def test_a_token_two_rotations_back_is_reuse_even_inside_the_window(backend):
    async def scenario():
        async with environment(backend) as (client, _, __):
            oldest = await login(client)
            second = await refresh(client, oldest["refresh_token"])
            third = await refresh(client, pair(second)[1])
            assert third.status_code == 200

            # O imediatamente anterior (o segundo token) passa a ser o tolerado, devolvendo o par 3...
            assert pair(await refresh(client, pair(second)[1])) == pair(third)
            # ...e o mais antigo, que já foi tolerado, agora é reuso: derruba a sessão inteira.
            assert (await refresh(client, oldest["refresh_token"])).status_code == 401
            assert not await alive(client, pair(third)[0])
            assert (await refresh(client, pair(third)[1])).status_code == 401

    asyncio.run(scenario())


def test_the_old_token_stops_being_tolerated_once_its_child_is_used(backend):
    async def scenario():
        async with environment(backend) as (client, _, __):
            first = await login(client)
            access, newest = pair(await refresh(client, first["refresh_token"]))
            assert (await refresh(client, newest)).status_code == 200  # o filho foi usado
            assert (await refresh(client, first["refresh_token"])).status_code == 401
            assert not await alive(client, access)

    asyncio.run(scenario())


def test_concurrent_retries_converge_on_a_single_pair(backend):
    async def scenario():
        async with environment(backend) as (client, redis, _):
            first = await login(client)
            responses = await asyncio.gather(
                *(refresh(client, first["refresh_token"]) for _ in range(10))
            )
            assert [r.status_code for r in responses] == [200] * 10
            pairs = {pair(r) for r in responses}
            assert len(pairs) == 1  # uma rotação venceu; as demais receberam o par guardado
            access, newest = pairs.pop()

            keys = await session_keys(redis, access)
            assert len([key for key in keys if "auth:denylist:" in key]) == 1
            assert [key for key in keys if ":revoked" in key] == []
            assert await alive(client, access)
            assert (await refresh(client, newest)).status_code == 200

    asyncio.run(scenario())


def test_window_zero_keeps_the_strict_rotation(backend):
    async def scenario():
        async with environment(backend, grace=0) as (client, redis, _):
            first = await login(client)
            rotated = await refresh(client, first["refresh_token"])
            access, newest = pair(rotated)
            # Nada guardado: não há par para devolver.
            assert [key for key in await session_keys(redis, access) if key.endswith(":grace")] == []

            assert (await refresh(client, first["refresh_token"])).status_code == 401
            assert not await alive(client, access)
            assert (await refresh(client, newest)).status_code == 401

    asyncio.run(scenario())


def test_the_stored_pair_lives_only_for_the_window_and_holds_only_what_is_needed(backend):
    async def scenario():
        async with environment(backend, grace=10) as (client, redis, _):
            first = await login(client)
            access, newest = pair(await refresh(client, first["refresh_token"]))
            keys = await session_keys(redis, access)
            record = next(key for key in keys if key.endswith(":grace"))
            assert 0 < keys[record] <= 10  # TTL = janela, não os 7 dias do refresh

            sid = claims_of(access)["sid"]
            stored = {k.decode(): v.decode() for k, v in (await redis.hgetall(
                f"auth:session:{{{sid}}}:grace"
            )).items()}
            assert stored == {
                "parent": claims_of(first["refresh_token"])["jti"],
                "access": access,
                "refresh": newest,
            }

            # Logout apaga o par guardado na hora (sessão revogada não devolve nada).
            assert (await client.post("/auth/logout", json={"refresh_token": newest})).status_code == 204
            assert not await redis.exists(f"auth:session:{{{sid}}}:grace")
            assert (await refresh(client, first["refresh_token"])).status_code == 401

    asyncio.run(scenario())


def test_expires_in_of_the_tolerated_response_is_what_is_left_of_the_stored_access(backend):
    async def scenario():
        async with environment(backend, grace=3) as (client, _, __):
            first = await login(client)
            original = await refresh(client, first["refresh_token"])
            assert original.json()["expires_in"] == 300
            await asyncio.sleep(1.1)
            retry = await refresh(client, first["refresh_token"])
            assert pair(retry) == pair(original)
            assert 297 <= retry.json()["expires_in"] < 300

    asyncio.run(scenario())


def test_tolerated_retry_logs_at_info_without_tokens(backend, caplog):
    async def scenario():
        async with environment(backend) as (client, _, __):
            first = await login(client)
            access, newest = pair(await refresh(client, first["refresh_token"]))
            with caplog.at_level(logging.INFO, logger="credly.security"):
                assert (await refresh(client, first["refresh_token"])).status_code == 200
            sid = claims_of(access)["sid"]
            records = [r for r in caplog.records if r.name == "credly.security"]
            assert len(records) == 1 and records[0].levelno == logging.INFO
            text = records[0].getMessage()
            assert "tolerância" in text and sid in text
            for secret in (first["refresh_token"], access, newest, first["access_token"]):
                assert secret not in text and secret not in caplog.text

    asyncio.run(scenario())


# ── estado do usuário vale também para a repetição tolerada ───────────────────────────

@pytest.mark.parametrize("change", ["inactive", "suspended_tenant", "token_version"])
def test_user_state_is_rechecked_on_the_tolerated_retry(backend, change):
    async def scenario():
        async with environment(backend) as (client, redis, sessions):
            first = await login(client)
            access, _ = pair(await refresh(client, first["refresh_token"]))
            before = await session_keys(redis, access)

            if change == "inactive":
                await set_user(sessions, is_active=False)
            elif change == "suspended_tenant":
                await set_tenant_status(sessions, "suspenso")
            else:
                await set_user(sessions, token_version=1)

            retry = await refresh(client, first["refresh_token"])
            assert retry.status_code == 401
            assert "access_token" not in retry.json()
            # Recusado antes de tocar no Redis: nada mudou no registro da sessão.
            assert set(await session_keys(redis, access)) == set(before)

    asyncio.run(scenario())


def test_redis_outage_fails_closed_on_the_tolerated_retry(backend):
    async def scenario():
        async with environment(backend) as (client, redis, _):
            first = await login(client)
            await refresh(client, first["refresh_token"])
            with patch.object(redis, "eval", side_effect=RedisConnectionError("detalhe interno")):
                response = await refresh(client, first["refresh_token"])
            assert response.status_code == 503
            assert response.json() == {"detail": "Autenticação indisponível"}

    asyncio.run(scenario())


# ── painel: cookie httpOnly + CSRF ────────────────────────────────────────────────────

def cookies_of(response: httpx.Response) -> dict:
    jar = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        jar.load(header)
    return dict(jar)


def browser_headers(refresh_token: str, csrf: str | None) -> dict:
    headers = {"Cookie": f"credly_refresh={refresh_token}"}
    if csrf is not None:
        headers["X-CSRF-Token"] = csrf
    return headers


async def browser_session(client, remember_me=False):
    response = await client.post("/auth/browser/login", json={
        "email": EMAIL, "password": PASSWORD, "remember_me": remember_me,
    })
    assert response.status_code == 200, response.text
    cookies = cookies_of(response)
    return response.json()["access_token"], cookies["credly_refresh"].value, cookies["credly_csrf"].value


async def browser_refresh(client, refresh_token: str, csrf: str | None) -> httpx.Response:
    return await client.post("/auth/browser/refresh", headers=browser_headers(refresh_token, csrf))


def test_browser_retry_returns_the_same_access_and_rewrites_the_same_cookies(backend):
    async def scenario():
        async with environment(backend) as (client, _, __):
            _, cookie, csrf = await browser_session(client, remember_me=True)
            rotated = await browser_refresh(client, cookie, csrf)
            assert rotated.status_code == 200

            for _ in range(2):
                retry = await browser_refresh(client, cookie, csrf)
                assert retry.status_code == 200
                assert retry.json()["access_token"] == rotated.json()["access_token"]
                assert set(retry.json()) == {"access_token", "token_type", "expires_in"}
                original, again = cookies_of(rotated), cookies_of(retry)
                assert again["credly_refresh"].value == original["credly_refresh"].value != cookie
                assert again["credly_csrf"].value == original["credly_csrf"].value == csrf
                for name in ("credly_refresh", "credly_csrf"):
                    for attribute in ("path", "max-age", "httponly", "secure", "samesite"):
                        assert again[name][attribute] == original[name][attribute]
                assert retry.headers["cache-control"] == "no-store"

            # O cookie novo segue a cadeia e o par continua funcionando.
            assert await alive(client, retry.json()["access_token"])
            newest = cookies_of(rotated)["credly_refresh"].value
            assert (await browser_refresh(client, newest, csrf)).status_code == 200

    asyncio.run(scenario())


def test_browser_wrong_csrf_inside_the_window_is_403_and_consumes_nothing(backend):
    async def scenario():
        async with environment(backend) as (client, redis, _):
            access, cookie, csrf = await browser_session(client)
            rotated = await browser_refresh(client, cookie, csrf)
            before = await session_keys(redis, access)
            record_before = await redis.hgetall(f"auth:session:{{{claims_of(access)['sid']}}}:grace")

            for presented in (None, "", "x" * 64, csrf[:-1]):
                response = await browser_refresh(client, cookie, presented)
                assert response.status_code == 403, presented
                assert response.json() == {"detail": "Verificação CSRF falhou"}
                assert "set-cookie" not in response.headers
            assert set(await session_keys(redis, access)) == set(before)
            assert await redis.hgetall(
                f"auth:session:{{{claims_of(access)['sid']}}}:grace"
            ) == record_before

            # A tentativa legítima ainda recebe o mesmo par.
            retry = await browser_refresh(client, cookie, csrf)
            assert retry.status_code == 200
            assert retry.json()["access_token"] == rotated.json()["access_token"]

    asyncio.run(scenario())


def test_browser_retry_after_the_window_revokes_and_clears_the_cookies(backend):
    async def scenario():
        async with environment(backend, grace=1) as (client, _, __):
            access, cookie, csrf = await browser_session(client)
            rotated = await browser_refresh(client, cookie, csrf)
            await asyncio.sleep(1.2)
            late = await browser_refresh(client, cookie, csrf)
            assert late.status_code == 401
            assert cookies_of(late)["credly_refresh"]["max-age"] == "0"
            assert not await alive(client, rotated.json()["access_token"])
            newest = cookies_of(rotated)["credly_refresh"].value
            assert (await browser_refresh(client, newest, csrf)).status_code == 401

    asyncio.run(scenario())


def test_browser_user_state_is_rechecked_inside_the_window(backend):
    async def scenario():
        async with environment(backend) as (client, _, sessions):
            _, cookie, csrf = await browser_session(client)
            assert (await browser_refresh(client, cookie, csrf)).status_code == 200
            await set_user(sessions, is_active=False)
            retry = await browser_refresh(client, cookie, csrf)
            assert retry.status_code == 401
            assert cookies_of(retry)["credly_refresh"]["max-age"] == "0"

    asyncio.run(scenario())


# ── configuração ──────────────────────────────────────────────────────────────────────

def test_the_setting_defaults_to_ten_seconds_and_is_bounded():
    assert Settings(jwt_secret=SECRET, _env_file=None).auth_refresh_reuse_grace_seconds == 10
    assert Settings(
        jwt_secret=SECRET, _env_file=None, auth_refresh_reuse_grace_seconds=0,
    ).auth_refresh_reuse_grace_seconds == 0
    for invalid in (-1, 121):
        with pytest.raises(ValueError):
            Settings(jwt_secret=SECRET, _env_file=None, auth_refresh_reuse_grace_seconds=invalid)


def test_application_wiring_passes_the_configured_window_to_the_use_case():
    settings = Settings(
        jwt_secret=SECRET, database_url=OWNER_URL, app_database_url=APP_URL,
        environment="development", _env_file=None, auth_refresh_reuse_grace_seconds=7,
    )
    app = create_app(settings)

    async def scenario():
        async with app.router.lifespan_context(app):
            return app.state.refresh_use_case.reuse_grace_seconds

    assert asyncio.run(scenario()) == 7


def test_development_fallback_store_keeps_the_same_contract():
    """O armazenamento do desenvolvimento com SQLite (Redis opcional) segue o mesmo contrato."""
    async def rotate(store, jti, access="a", refresh="r"):
        return await store.rotate(jti, "sessao-1", 600, 600, access, refresh, 10)

    async def scenario():
        redis = FakeRedis()
        online = _DevSqliteTokenDenylist(redis)
        assert (await rotate(online, "j1", "a2", "r2")).outcome == REFRESH_CONSUMED
        tolerated = await rotate(online, "j1", "a3", "r3")
        assert (tolerated.outcome, tolerated.access_token, tolerated.refresh_token) == (REFRESH_GRACE, "a2", "r2")
        assert (await rotate(online, "j2", "a4", "r4")).outcome == REFRESH_CONSUMED  # o filho foi usado
        assert (await rotate(online, "j1")).outcome == REFRESH_REUSED  # j1 deixou de ser tolerado
        assert (await rotate(online, "j2")).outcome == REFRESH_REVOKED  # sessão derrubada
        await redis.aclose()

        # Sem Redis: rotação estrita em memória, sem tolerância.
        offline = _DevSqliteTokenDenylist(FakeRedis())
        with patch.object(offline._redis, "eval", side_effect=RedisConnectionError("fora do ar")):
            assert (await rotate(offline, "j1")).outcome == REFRESH_CONSUMED
            assert (await rotate(offline, "j1")).outcome == REFRESH_REUSED
            assert (await rotate(offline, "j2")).outcome == REFRESH_REVOKED

    asyncio.run(scenario())
