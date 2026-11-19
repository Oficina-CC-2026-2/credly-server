"""Sessões revogadas: desativação, troca de papel/senha, anonimização e tenant suspenso.

Tokens já emitidos (access e refresh) precisam deixar de valer assim que o usuário
muda no banco; antes disso, só o login novo era barrado.
"""
import asyncio
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import httpx
import jwt
from fakeredis.aioredis import FakeRedis
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.password_reset import ResetTarget, hash_reset_token
from app.application.session import GetMe, Logout, RefreshSession
from app.db.postgres.models import Base, Tenant, User, UserRole
from app.infrastructure.password_reset import SqlAlchemyPasswordResetRepository
from app.infrastructure.rate_limit import LoginRateLimiter
from app.infrastructure.security import hash_password
from app.infrastructure.session import (
    RedisTokenDenylist, SqlAlchemyUserByIdRepository, SqlAlchemyUserSessionRepository,
)
from app.infrastructure.settings import Settings
from app.infrastructure.tokens import TokenService
from app.infrastructure.users import SqlAlchemyUserManagementRepository
from app.main import build_login, create_app

SECRET = "test-only-signing-key-with-at-least-32-bytes"
PASSWORD = "senha-de-teste-unica"
NEW_PASSWORD = "senha-nova-bem-segura"
TENANT = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
COLAB = UUID("c0000000-0000-0000-0000-00000000000c")
EMAIL = "colab@empresa.test"


@asynccontextmanager
async def environment():
    engine = create_async_engine("sqlite+aiosqlite://", hide_parameters=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as db:
        db.add(Tenant(id=TENANT, name="Empresa A", cnpj="11222333000181", status="ativo"))
        await db.flush()
        db.add(User(id=COLAB, tenant_id=TENANT, name="Colab", email=EMAIL,
                    hashed_password=hash_password(PASSWORD), role=UserRole.colaborador))
        await db.commit()

    redis = FakeRedis()
    settings = Settings(jwt_secret=SECRET, _env_file=None)
    app = create_app(settings)
    app.state.sessions = sessions
    app.state.tenant_sessions = sessions
    app.state.login_limiter = LoginRateLimiter(redis)
    app.state.login_use_case = build_login(settings, sessions, app.state.login_limiter)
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
            yield client, sessions
        finally:
            await redis.aclose()
            await engine.dispose()


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


async def login(client, password: str = PASSWORD) -> dict:
    response = await client.post("/auth/login", json={"email": EMAIL, "password": password})
    assert response.status_code == 200, response.text
    return response.json()


async def refresh(client, tokens: dict):
    return await client.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]})


def claims_of(token: str) -> dict:
    return jwt.decode(token, SECRET, algorithms=["HS256"], audience="costly-api", issuer="costly")


async def set_user(sessions, **values) -> None:
    async with sessions() as db:
        user = await db.get(User, COLAB)
        for field, value in values.items():
            setattr(user, field, value)
        await db.commit()


def forged(*, tv: int | None, user_id: UUID = COLAB, role: str = "colaborador") -> str:
    now = int(time.time())
    claims = {
        "sub": str(user_id), "tenant_id": str(TENANT), "role": role, "type": "access",
        "iat": now, "exp": now + 300, "iss": "costly", "aud": "costly-api", "jti": str(uuid4()),
    }
    if tv is not None:
        claims["tv"] = tv
    return jwt.encode(claims, SECRET, algorithm="HS256")


def run(coro):
    return asyncio.run(coro)


def test_deactivated_user_loses_access_token_and_refresh_token():
    async def scenario():
        async with environment() as (client, sessions):
            tokens = await login(client)
            renewed = (await refresh(client, tokens)).json()
            assert (await client.get("/trips", headers=bearer(tokens["access_token"]))).status_code == 200

            async with sessions() as db:
                await SqlAlchemyUserManagementRepository(db).deactivate(TENANT, COLAB)

            for token in (tokens["access_token"], renewed["access_token"]):
                assert (await client.get("/trips", headers=bearer(token))).status_code == 401
                assert (await client.get("/auth/me", headers=bearer(token))).status_code == 401
            assert (await refresh(client, tokens)).status_code == 401
            assert (await client.post(
                "/auth/login", json={"email": EMAIL, "password": PASSWORD}
            )).status_code == 401

    run(scenario())


def test_role_change_revokes_sessions_and_new_login_carries_the_new_role():
    async def scenario():
        async with environment() as (client, sessions):
            tokens = await login(client)
            assert claims_of(tokens["access_token"])["tv"] == 0

            async with sessions() as db:
                await SqlAlchemyUserManagementRepository(db).update(
                    TENANT, COLAB, {"role": "financeiro"}
                )

            assert (await client.get("/trips", headers=bearer(tokens["access_token"]))).status_code == 401
            assert (await refresh(client, tokens)).status_code == 401

            again = await login(client)
            claims = claims_of(again["access_token"])
            assert (claims["role"], claims["tv"]) == ("financeiro", 1)
            assert (await client.get("/trips", headers=bearer(again["access_token"]))).status_code == 200

    run(scenario())


def test_name_change_keeps_sessions_alive():
    async def scenario():
        async with environment() as (client, sessions):
            tokens = await login(client)
            async with sessions() as db:
                await SqlAlchemyUserManagementRepository(db).update(TENANT, COLAB, {"name": "Novo Nome"})
            assert (await client.get("/trips", headers=bearer(tokens["access_token"]))).status_code == 200
            assert (await refresh(client, tokens)).status_code == 200

    run(scenario())


def test_refresh_reads_the_role_from_the_database_not_from_old_claims():
    async def scenario():
        async with environment() as (client, sessions):
            tokens = await login(client)
            # Edição direta (sem passar pelo serviço): a versão não sobe, o papel muda.
            await set_user(sessions, role=UserRole.financeiro)

            response = await refresh(client, tokens)
            assert response.status_code == 200
            assert claims_of(response.json()["access_token"])["role"] == "financeiro"

    run(scenario())


def test_password_reset_revokes_sessions_held_before_the_reset():
    async def scenario():
        async with environment() as (client, sessions):
            stolen = await login(client)

            raw = "token-de-redefinicao-de-teste"
            async with sessions() as db:
                repository = SqlAlchemyPasswordResetRepository(db)
                target = ResetTarget(tenant_id=TENANT, user_id=COLAB, email=EMAIL, tenant_name="Empresa A")
                assert await repository.issue(
                    target, hash_reset_token(raw),
                    datetime.now(timezone.utc) + timedelta(hours=1), timedelta(seconds=0),
                )
                assert await repository.consume(hash_reset_token(raw), NEW_PASSWORD)

            assert (await client.get("/trips", headers=bearer(stolen["access_token"]))).status_code == 401
            assert (await refresh(client, stolen)).status_code == 401

            fresh = await login(client, NEW_PASSWORD)
            assert (await client.get("/trips", headers=bearer(fresh["access_token"]))).status_code == 200
            assert (await refresh(client, fresh)).status_code == 200

    run(scenario())


def test_anonymization_bumps_the_version_again():
    async def scenario():
        async with environment() as (client, sessions):
            tokens = await login(client)
            async with sessions() as db:
                repository = SqlAlchemyUserManagementRepository(db)
                await repository.deactivate(TENANT, COLAB)
                await repository.anonymize(TENANT, COLAB)
                await repository.commit()
            async with sessions() as db:
                assert (await db.get(User, COLAB)).token_version == 2
            assert (await refresh(client, tokens)).status_code == 401

    run(scenario())


def test_suspended_tenant_blocks_requests_and_refresh_until_reactivated():
    async def scenario():
        async with environment() as (client, sessions):
            tokens = await login(client)

            async with sessions() as db:
                (await db.get(Tenant, TENANT)).status = "suspenso"
                await db.commit()
            response = await client.get("/trips", headers=bearer(tokens["access_token"]))
            assert (response.status_code, response.json()["detail"]) == (403, "Tenant suspenso")
            assert (await refresh(client, tokens)).status_code == 401

            async with sessions() as db:
                (await db.get(Tenant, TENANT)).status = "ativo"
                await db.commit()
            assert (await client.get("/trips", headers=bearer(tokens["access_token"]))).status_code == 200

    run(scenario())


def test_tokens_without_version_claim_count_as_version_zero():
    async def scenario():
        async with environment() as (client, _):
            # Emitido antes da migração (sem "tv"): vale enquanto o usuário está na versão 0.
            assert (await client.get("/trips", headers=bearer(forged(tv=None)))).status_code == 200
            assert (await client.get("/trips", headers=bearer(forged(tv=0)))).status_code == 200

    run(scenario())


def test_token_with_a_version_the_user_never_had_is_rejected():
    async def scenario():
        async with environment() as (client, _):
            assert (await client.get("/trips", headers=bearer(forged(tv=7)))).status_code == 401

    run(scenario())


def test_token_for_a_user_that_does_not_exist_is_rejected():
    async def scenario():
        async with environment() as (client, _):
            token = forged(tv=0, user_id=uuid4())
            assert (await client.get("/trips", headers=bearer(token))).status_code == 401

    run(scenario())


def test_malformed_version_claim_is_a_token_error():
    async def scenario():
        async with environment() as (client, _):
            now = int(time.time())
            for bad in ("1", True, -1, 1.5):
                claims = {
                    "sub": str(COLAB), "tenant_id": str(TENANT), "role": "colaborador",
                    "type": "access", "iat": now, "exp": now + 300, "iss": "costly",
                    "aud": "costly-api", "jti": str(uuid4()), "tv": bad,
                }
                token = jwt.encode(claims, SECRET, algorithm="HS256")
                assert (await client.get("/trips", headers=bearer(token))).status_code == 401

    run(scenario())
