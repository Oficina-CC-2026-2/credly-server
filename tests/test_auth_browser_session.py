"""Painel: refresh token em cookie httpOnly, com rotação e proteção CSRF."""
import asyncio
import time
from contextlib import asynccontextmanager
from http.cookies import SimpleCookie

import httpx
import jwt
from fakeredis.aioredis import FakeRedis
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.session import GetMe, Logout, RefreshSession
from app.core.security import hash_password
from app.infrastructure.models import Base, Tenant, User, UserRole
from app.infrastructure.rate_limit import LoginRateLimiter
from app.infrastructure.session import (
    RedisTokenDenylist, SqlAlchemyUserByIdRepository, SqlAlchemyUserSessionRepository,
)
from app.infrastructure.settings import Settings
from app.infrastructure.tokens import TokenService
from app.main import build_login, create_app

SECRET = "test-only-signing-key-with-at-least-32-bytes"
PASSWORD = "test-only-password-unique"
EMAIL = "colab@empresaa.test"
COOKIE_PATH = "/api/auth/browser/refresh"


@asynccontextmanager
async def environment(**settings_options):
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

    redis = FakeRedis()
    settings = Settings(jwt_secret=SECRET, _env_file=None, **settings_options)
    app = create_app(settings)
    app.state.sessions = sessions
    app.state.login_limiter = LoginRateLimiter(redis)
    app.state.login_use_case = build_login(settings, sessions, app.state.login_limiter)
    token_service = TokenService(SECRET)
    denylist = RedisTokenDenylist(redis)
    app.state.refresh_use_case = RefreshSession(
        token_service, denylist, SqlAlchemyUserSessionRepository(sessions),
        settings.refresh_token_ttl_seconds,
    )
    app.state.logout_use_case = Logout(token_service, denylist, settings.refresh_token_ttl_seconds)
    app.state.token_denylist = denylist
    app.state.get_me_use_case = GetMe(SqlAlchemyUserByIdRepository(sessions))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        try:
            yield client, redis
        finally:
            await redis.aclose()
            await engine.dispose()


def cookies_of(response: httpx.Response) -> dict:
    """Set-Cookie da resposta -> {nome: Morsel}. O cliente não reenvia (Secure + path /api)."""
    jar = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        jar.load(header)
    return dict(jar)


def browser_headers(refresh: str, csrf: str | None) -> dict:
    headers = {"Cookie": f"credly_refresh={refresh}"}
    if csrf is not None:
        headers["X-CSRF-Token"] = csrf
    return headers


async def browser_login(client, remember_me=False, password=PASSWORD):
    return await client.post("/auth/browser/login", json={
        "email": EMAIL, "password": password, "remember_me": remember_me,
    })


async def session_of(client, remember_me=False):
    response = await browser_login(client, remember_me)
    assert response.status_code == 200, response.text
    cookies = cookies_of(response)
    return response, cookies["credly_refresh"].value, cookies["credly_csrf"].value


async def browser_refresh(client, refresh, csrf):
    return await client.post("/auth/browser/refresh", headers=browser_headers(refresh, csrf))


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_login_sets_httponly_secure_strict_cookie_restricted_to_the_refresh_route():
    async def scenario():
        async with environment() as (client, _):
            response = await browser_login(client)
            assert response.status_code == 200
            body = response.json()
            assert set(body) == {"access_token", "token_type", "expires_in"}
            assert "refresh_token" not in response.text
            assert response.headers["cache-control"] == "no-store"

            cookies = cookies_of(response)
            refresh = cookies["credly_refresh"]
            assert refresh["httponly"] is True
            assert refresh["secure"] is True
            assert refresh["samesite"].lower() == "strict"
            assert refresh["path"] == COOKIE_PATH
            assert refresh["max-age"] == ""  # sem "manter conectado": cookie de sessão
            claims = jwt.decode(refresh.value, SECRET, algorithms=["HS256"],
                                audience="costly-api", issuer="costly")
            assert claims["type"] == "refresh" and "rm" not in claims

            csrf = cookies["credly_csrf"]
            assert csrf["httponly"] == ""  # o painel precisa lê-lo
            assert csrf["secure"] is True and csrf["samesite"].lower() == "strict"
            assert csrf["path"] == "/"
            assert refresh.value not in response.text

    asyncio.run(scenario())


def test_remember_me_makes_both_cookies_persistent_and_survives_rotation():
    async def scenario():
        async with environment() as (client, _):
            response, refresh, csrf = await session_of(client, remember_me=True)
            cookies = cookies_of(response)
            assert cookies["credly_refresh"]["max-age"] == "604800"
            assert cookies["credly_csrf"]["max-age"] == "604800"

            rotated = await browser_refresh(client, refresh, csrf)
            assert rotated.status_code == 200
            again = cookies_of(rotated)
            assert again["credly_refresh"]["max-age"] == "604800"
            assert again["credly_csrf"]["max-age"] == "604800"

            _, plain_refresh, plain_csrf = await session_of(client, remember_me=False)
            plain = cookies_of(await browser_refresh(client, plain_refresh, plain_csrf))
            assert plain["credly_refresh"]["max-age"] == ""

    asyncio.run(scenario())


def test_cookie_path_and_secure_flag_are_configurable():
    async def scenario():
        async with environment(
            auth_refresh_cookie_path="/auth/browser/refresh", auth_cookie_secure=False,
        ) as (client, _):
            cookies = cookies_of(await browser_login(client))
            assert cookies["credly_refresh"]["path"] == "/auth/browser/refresh"
            assert cookies["credly_refresh"]["secure"] == ""

    asyncio.run(scenario())


def test_wrong_credentials_and_blocking_behave_like_the_regular_login():
    async def scenario():
        async with environment() as (client, _):
            response = await browser_login(client, password="errada")
            assert response.status_code == 401
            assert response.json() == {"detail": "Credenciais inválidas"}
            assert "set-cookie" not in response.headers
            statuses = [(await browser_login(client, password="errada")).status_code for _ in range(5)]
            assert statuses[-1] == 429

    asyncio.run(scenario())


def test_refresh_rotates_the_cookie_and_the_new_access_token_works():
    async def scenario():
        async with environment() as (client, _):
            login, refresh, csrf = await session_of(client)
            rotated = await browser_refresh(client, refresh, csrf)
            assert rotated.status_code == 200
            body = rotated.json()
            assert set(body) == {"access_token", "token_type", "expires_in"}
            assert body["expires_in"] == 300
            assert rotated.headers["cache-control"] == "no-store"

            cookies = cookies_of(rotated)
            assert cookies["credly_refresh"].value not in ("", refresh)
            assert cookies["credly_refresh"]["httponly"] is True
            assert cookies["credly_refresh"]["path"] == COOKIE_PATH
            # O token CSRF acompanha a sessão (mesmo sid), não o cookie.
            assert cookies["credly_csrf"].value == csrf
            me = await client.get("/auth/me", headers=bearer(body["access_token"]))
            assert me.status_code == 200
            assert (await browser_refresh(
                client, cookies["credly_refresh"].value, cookies["credly_csrf"].value,
            )).status_code == 200

    asyncio.run(scenario())


def test_reusing_a_rotated_cookie_revokes_the_session_and_clears_the_cookies():
    async def scenario():
        async with environment() as (client, _):
            login, refresh, csrf = await session_of(client)
            rotated = await browser_refresh(client, refresh, csrf)
            newest = cookies_of(rotated)["credly_refresh"].value

            replay = await browser_refresh(client, refresh, csrf)
            assert replay.status_code == 401
            cleared = cookies_of(replay)
            assert cleared["credly_refresh"].value == "" and cleared["credly_refresh"]["max-age"] == "0"
            assert cleared["credly_refresh"]["path"] == COOKIE_PATH
            assert cleared["credly_csrf"]["max-age"] == "0" and cleared["credly_csrf"]["path"] == "/"

            assert (await browser_refresh(client, newest, csrf)).status_code == 401
            assert (await client.get(
                "/auth/me", headers=bearer(rotated.json()["access_token"]),
            )).status_code == 401

    asyncio.run(scenario())


def test_refresh_without_cookie_or_with_a_bad_cookie_is_401_and_clears_cookies():
    async def scenario():
        async with environment() as (client, _):
            _, refresh, csrf = await session_of(client)
            for headers in ({"X-CSRF-Token": csrf}, browser_headers("nao-e-um-jwt", csrf)):
                response = await client.post("/auth/browser/refresh", headers=headers)
                assert response.status_code == 401
                assert cookies_of(response)["credly_refresh"]["max-age"] == "0"
            # Access token no lugar do refresh token: tipo errado.
            access = (await browser_login(client)).json()["access_token"]
            assert (await browser_refresh(client, access, csrf)).status_code == 401

    asyncio.run(scenario())


def test_refresh_requires_a_matching_csrf_token_and_does_not_burn_the_cookie():
    async def scenario():
        async with environment() as (client, _):
            _, refresh, csrf = await session_of(client)
            _, _, other_csrf = await session_of(client)
            for presented in (None, "", "x" * 64, other_csrf, csrf[:-1]):
                response = await browser_refresh(client, refresh, presented)
                assert response.status_code == 403, presented
                assert response.json() == {"detail": "Verificação CSRF falhou"}
                assert "set-cookie" not in response.headers
            # Cada tentativa forjada deixou o refresh token intacto.
            assert (await browser_refresh(client, refresh, csrf)).status_code == 200

    asyncio.run(scenario())


def test_csrf_token_is_bound_to_the_secret_and_the_session():
    service, other = TokenService(SECRET), TokenService("another-test-only-signing-key-32-bytes!")
    assert service.csrf_token("sessao-1") == service.csrf_token("sessao-1")
    assert service.csrf_token("sessao-1") != service.csrf_token("sessao-2")
    assert service.csrf_token("sessao-1") != other.csrf_token("sessao-1")
    assert len(service.csrf_token("sessao-1")) == 64


def test_logout_revokes_the_session_and_clears_the_cookies():
    async def scenario():
        async with environment() as (client, _):
            login, refresh, csrf = await session_of(client)
            access = login.json()["access_token"]
            assert (await client.get("/auth/me", headers=bearer(access))).status_code == 200

            response = await client.delete("/auth/browser/refresh", headers=browser_headers(refresh, csrf))
            assert response.status_code == 204
            cleared = cookies_of(response)
            assert cleared["credly_refresh"]["max-age"] == "0"
            assert cleared["credly_refresh"]["path"] == COOKIE_PATH
            assert cleared["credly_csrf"]["max-age"] == "0"

            assert (await client.get("/auth/me", headers=bearer(access))).status_code == 401
            assert (await browser_refresh(client, refresh, csrf)).status_code == 401

    asyncio.run(scenario())


def test_logout_requires_csrf_and_is_idempotent_without_a_cookie():
    async def scenario():
        async with environment() as (client, _):
            login, refresh, csrf = await session_of(client)
            forged = await client.delete("/auth/browser/refresh", headers=browser_headers(refresh, None))
            assert forged.status_code == 403
            assert (await client.get(
                "/auth/me", headers=bearer(login.json()["access_token"]),
            )).status_code == 200  # a sessão continua de pé

            nothing = await client.delete("/auth/browser/refresh")
            assert nothing.status_code == 204
            assert cookies_of(nothing)["credly_refresh"]["max-age"] == "0"

    asyncio.run(scenario())


def test_app_login_and_refresh_keep_returning_the_refresh_token_in_the_body():
    """Contrato do app: refresh no corpo, sem cookies; o painel é um caminho à parte."""
    async def scenario():
        async with environment() as (client, _):
            login = await client.post("/auth/login", json={"email": EMAIL, "password": PASSWORD})
            assert login.status_code == 200
            assert set(login.json()) == {"access_token", "refresh_token", "token_type", "expires_in"}
            assert "set-cookie" not in login.headers

            rotated = await client.post("/auth/refresh", json={"refresh_token": login.json()["refresh_token"]})
            assert rotated.status_code == 200
            assert set(rotated.json()) == {"access_token", "refresh_token", "token_type", "expires_in"}
            assert "set-cookie" not in rotated.headers

            # Um refresh do app não serve no painel: sem o token CSRF da sessão a rota recusa.
            stolen = await browser_refresh(client, rotated.json()["refresh_token"], None)
            assert stolen.status_code == 403

    asyncio.run(scenario())


def test_expired_refresh_cookie_is_refused_and_cleared():
    async def scenario():
        async with environment() as (client, _):
            _, refresh, csrf = await session_of(client)
            claims = jwt.decode(refresh, SECRET, algorithms=["HS256"], audience="costly-api", issuer="costly")
            claims.update(iat=int(time.time()) - 900, exp=int(time.time()) - 1)
            expired = jwt.encode(claims, SECRET, algorithm="HS256")
            response = await browser_refresh(client, expired, csrf)
            assert response.status_code == 401
            assert cookies_of(response)["credly_refresh"]["max-age"] == "0"

    asyncio.run(scenario())


def test_openapi_documents_the_browser_routes_and_keeps_the_app_contract():
    schema = create_app(Settings(jwt_secret=SECRET, _env_file=None)).openapi()
    paths = schema["paths"]
    assert {"post"} == set(paths["/auth/browser/login"])
    assert {"post", "delete"} == set(paths["/auth/browser/refresh"])
    assert {"401", "403", "503"} <= paths["/auth/browser/refresh"]["post"]["responses"].keys()
    assert {"401", "429", "503"} <= paths["/auth/browser/login"]["post"]["responses"].keys()
    names = {parameter["name"]: parameter["in"] for parameter in paths["/auth/browser/refresh"]["post"]["parameters"]}
    assert names == {"credly_refresh": "cookie", "X-CSRF-Token": "header"}
    browser = schema["components"]["schemas"]["BrowserSessionResponse"]
    assert "refresh_token" not in browser["properties"]
    assert "refresh_token" in schema["components"]["schemas"]["AccessTokenResponse"]["properties"]
    assert "refresh_token" in schema["components"]["schemas"]["TokenResponse"]["properties"]
