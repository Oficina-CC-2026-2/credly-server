"""M5: limite por IP e por e-mail/token em /auth/password/forgot e /reset (Redis, como o login)."""
import asyncio
from datetime import datetime, timedelta, timezone

from fakeredis.aioredis import FakeRedis
from redis.exceptions import RedisError
from sqlalchemy import select, update

from app.application.password_reset import hash_reset_token
from app.db.postgres.models import PasswordResetToken
from app.infrastructure.rate_limit import LoginRateLimiter
from test_password_reset import NEW_PASSWORD, TENANT_A, scenario_parts, token_from

FORGOT = "/auth/password/forgot"
RESET = "/auth/password/reset"


def run(coro):
    return asyncio.run(coro)


def with_limiter(client, redis):
    client._transport.app.state.password_reset_limiter = LoginRateLimiter(redis)


def test_forgot_is_limited_per_email_even_for_unknown_accounts():
    async def scenario():
        engine, sessions, client, sender, _ = await scenario_parts()
        redis = FakeRedis()
        with_limiter(client, redis)
        for email in ("ana@empresa.com", "ninguem@empresa.com"):
            await redis.flushall()  # cada e-mail parte do zero (o teto do IP é outro teste)
            statuses = [(await client.post(FORGOT, json={"email": email})).status_code
                        for _ in range(5)]
            assert statuses == [202] * 5
            blocked = await client.post(FORGOT, json={"email": email})
            assert blocked.status_code == 429
            assert int(blocked.headers["Retry-After"]) > 0
        # outro e-mail segue livre enquanto o IP está abaixo do teto
        other = await client.post(FORGOT, json={"email": "off@empresa.com"})
        assert other.status_code == 202
        # nenhuma chave do Redis carrega o e-mail em texto claro
        keys = [key.decode() for key in await redis.keys("*")]
        assert keys and not any("empresa" in key or "ninguem" in key for key in keys)
        await redis.aclose()
        await client.aclose()
        await engine.dispose()

    run(scenario())


def test_forgot_is_limited_per_ip_across_different_emails():
    async def scenario():
        engine, sessions, client, sender, _ = await scenario_parts()
        redis = FakeRedis()
        with_limiter(client, redis)
        statuses = [
            (await client.post(FORGOT, json={"email": f"alvo{i}@empresa.com"})).status_code
            for i in range(10)
        ]
        assert statuses == [202] * 10
        blocked = await client.post(FORGOT, json={"email": "alvo-novo@empresa.com"})
        assert blocked.status_code == 429
        await redis.aclose()
        await client.aclose()
        await engine.dispose()

    run(scenario())


def test_reset_is_limited_per_token_and_per_ip():
    async def scenario():
        engine, sessions, client, sender, _ = await scenario_parts()
        redis = FakeRedis()
        with_limiter(client, redis)
        payload = {"token": "x" * 43, "new_password": NEW_PASSWORD}
        statuses = [(await client.post(RESET, json=payload)).status_code for _ in range(5)]
        assert statuses == [400] * 5
        blocked = await client.post(RESET, json=payload)
        assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) > 0
        # outro token ainda é avaliado (400), até o teto do IP
        fresh = await client.post(RESET, json={**payload, "token": "y" * 43})
        assert fresh.status_code == 400
        for i in range(4):
            await client.post(RESET, json={**payload, "token": f"z{i}" * 20})
        assert (await client.post(RESET, json={**payload, "token": "w" * 43})).status_code == 429
        await redis.aclose()
        await client.aclose()
        await engine.dispose()

    run(scenario())


def test_forgot_and_reset_limits_are_independent():
    async def scenario():
        engine, sessions, client, sender, _ = await scenario_parts()
        redis = FakeRedis()
        with_limiter(client, redis)
        for _ in range(5):
            await client.post(FORGOT, json={"email": "ana@empresa.com"})
        assert (await client.post(FORGOT, json={"email": "ana@empresa.com"})).status_code == 429
        bad = await client.post(RESET, json={"token": "x" * 43, "new_password": NEW_PASSWORD})
        assert bad.status_code == 400
        await redis.aclose()
        await client.aclose()
        await engine.dispose()

    run(scenario())


def test_redis_outage_answers_503_instead_of_skipping_the_limit():
    class BrokenRedis:
        async def eval(self, *args, **kwargs):
            raise RedisError("redis fora do ar")

    async def scenario():
        engine, sessions, client, sender, _ = await scenario_parts()
        with_limiter(client, BrokenRedis())
        response = await client.post(FORGOT, json={"email": "ana@empresa.com"})
        assert response.status_code == 503
        assert sender.sent == []
        await client.aclose()
        await engine.dispose()

    run(scenario())


def test_attacker_repeating_the_victims_email_cannot_invalidate_the_link_in_hand():
    async def scenario():
        engine, sessions, client, sender, ids = await scenario_parts()
        redis = FakeRedis()
        with_limiter(client, redis)
        await client.post(FORGOT, json={"email": "ana@empresa.com"})
        victim_link = token_from(next(m for m in sender.sent))
        async with sessions() as db:  # passa o cooldown de 60 s entre pedidos
            await db.execute(update(PasswordResetToken).values(
                created_at=datetime.now(timezone.utc) - timedelta(minutes=2)))
            await db.commit()
        await client.post(FORGOT, json={"email": "ana@empresa.com"})
        async with sessions() as db:
            live = (await db.scalars(
                select(PasswordResetToken).where(PasswordResetToken.tenant_id == TENANT_A,
                                                 PasswordResetToken.used_at.is_(None))
            )).all()
        assert len(live) == 2
        assert hash_reset_token(victim_link) in {t.token_hash for t in live}
        done = await client.post(RESET, json={"token": victim_link, "new_password": NEW_PASSWORD})
        assert done.status_code == 204
        await redis.aclose()
        await client.aclose()
        await engine.dispose()

    run(scenario())
