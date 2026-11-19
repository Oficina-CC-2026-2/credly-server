"""Recuperação de senha: POST /auth/password/forgot e /auth/password/reset."""
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.application.password_reset import hash_reset_token
from app.db.postgres.models import Base, PasswordResetToken, Tenant, User, UserRole
from app.infrastructure.password_reset import EmailPasswordResetNotifier
from app.infrastructure.security import hash_password, verify_password
from app.main import create_app
from app.presentation.http.password_reset import (
    get_password_reset_notifier, get_password_reset_session,
)

TENANT_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
TENANT_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
SUSPENDED = UUID("cccccccc-cccc-cccc-cccc-cccccccccccc")
OLD_PASSWORD = "senha-antiga-1"
NEW_PASSWORD = "senha-nova-segura"


class CapturingSender:
    def __init__(self):
        self.sent = []

    async def send(self, *, to, subject, body):
        self.sent.append({"to": to, "subject": subject, "body": body})


def token_from(message) -> str:
    return message["body"].split("?token=")[1].split()[0]


async def scenario_parts():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    ids = {key: uuid4() for key in ("ana", "ana_b", "inactive", "suspended")}
    async with sessions() as db:
        db.add_all([
            Tenant(id=TENANT_A, name="Empresa A", cnpj="11111111111111", status="ativo"),
            Tenant(id=TENANT_B, name="Empresa B", cnpj="22222222222222", status="ativo"),
            Tenant(id=SUSPENDED, name="Empresa C", cnpj="33333333333333", status="suspenso"),
        ])
        await db.flush()
        pw = hash_password(OLD_PASSWORD)
        db.add_all([
            User(id=ids["ana"], tenant_id=TENANT_A, name="Ana", email="ana@empresa.com",
                 hashed_password=pw, role=UserRole.colaborador),
            User(id=ids["ana_b"], tenant_id=TENANT_B, name="Ana B", email="ana@empresa.com",
                 hashed_password=pw, role=UserRole.admin),
            User(id=ids["inactive"], tenant_id=TENANT_A, name="Off", email="off@empresa.com",
                 hashed_password=pw, role=UserRole.colaborador, is_active=False),
            User(id=ids["suspended"], tenant_id=SUSPENDED, name="Susp", email="susp@empresa.com",
                 hashed_password=pw, role=UserRole.colaborador),
        ])
        await db.commit()

    sender = CapturingSender()
    app = create_app()

    async def session_override():
        async with sessions() as db:
            yield db

    app.dependency_overrides[get_password_reset_session] = session_override
    app.dependency_overrides[get_password_reset_notifier] = lambda: EmailPasswordResetNotifier(sender)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    return engine, sessions, client, sender, ids


async def password_matches(sessions, user_id, password) -> bool:
    async with sessions() as db:
        user = await db.get(User, user_id)
        return verify_password(password, user.hashed_password)


def run(coro):
    return asyncio.run(coro)


def test_forgot_sends_link_with_single_use_token_that_expires_in_one_hour():
    async def scenario():
        engine, sessions, client, sender, ids = await scenario_parts()
        before = datetime.now(timezone.utc)
        response = await client.post("/auth/password/forgot", json={"email": "  ANA@empresa.com "})
        assert response.status_code == 202

        # o mesmo e-mail existe em dois tenants: cada conta recebe o seu link
        assert len(sender.sent) == 2
        assert {m["to"] for m in sender.sent} == {"ana@empresa.com"}
        assert all(m["subject"].startswith("[Credly]") for m in sender.sent)
        links = [m["body"].split()[m["body"].split().index("abaixo:") + 1] for m in sender.sent]
        assert all(link.startswith("http://localhost:5173/redefinir-senha?token=") for link in links)

        async with sessions() as db:
            tokens = (await db.scalars(select(PasswordResetToken))).all()
        assert len(tokens) == 2
        for message in sender.sent:
            raw = token_from(message)
            stored = next(t for t in tokens if t.token_hash == hash_reset_token(raw))
            assert raw not in stored.token_hash
            expires_at = stored.expires_at.replace(tzinfo=timezone.utc)
            assert timedelta(minutes=59) < expires_at - before < timedelta(minutes=61)
            assert stored.used_at is None
        await client.aclose()
        await engine.dispose()

    run(scenario())


def test_forgot_answers_the_same_for_unknown_inactive_and_suspended_accounts():
    async def scenario():
        engine, sessions, client, sender, _ = await scenario_parts()
        known = await client.post("/auth/password/forgot", json={"email": "ana@empresa.com"})
        sender.sent.clear()
        for email in ("ninguem@empresa.com", "off@empresa.com", "susp@empresa.com"):
            response = await client.post("/auth/password/forgot", json={"email": email})
            assert response.status_code == 202
            assert response.json() == known.json()
        assert sender.sent == []
        async with sessions() as db:
            owners = {t.user_id for t in (await db.scalars(select(PasswordResetToken))).all()}
        assert len(owners) == 2  # só as duas contas "ana"
        malformed = await client.post("/auth/password/forgot", json={"email": "sem-arroba"})
        assert malformed.status_code == 422
        await client.aclose()
        await engine.dispose()

    run(scenario())


def test_reset_changes_only_the_token_owner_password_and_token_is_single_use():
    async def scenario():
        engine, sessions, client, sender, ids = await scenario_parts()
        await client.post("/auth/password/forgot", json={"email": "ana@empresa.com"})
        async with sessions() as db:
            by_tenant = {
                t.tenant_id: t.token_hash for t in (await db.scalars(select(PasswordResetToken))).all()
            }
        token_a = next(token_from(m) for m in sender.sent
                       if hash_reset_token(token_from(m)) == by_tenant[TENANT_A])
        assert by_tenant[TENANT_A] != by_tenant[TENANT_B]

        done = await client.post("/auth/password/reset",
                                 json={"token": token_a, "new_password": NEW_PASSWORD})
        assert done.status_code == 204 and done.content == b""
        assert await password_matches(sessions, ids["ana"], NEW_PASSWORD)
        assert not await password_matches(sessions, ids["ana"], OLD_PASSWORD)
        # isolamento: a conta de mesmo e-mail no outro tenant não muda
        assert await password_matches(sessions, ids["ana_b"], OLD_PASSWORD)

        again = await client.post("/auth/password/reset",
                                  json={"token": token_a, "new_password": "outra-senha-forte"})
        assert again.status_code == 400
        assert await password_matches(sessions, ids["ana"], NEW_PASSWORD)
        await client.aclose()
        await engine.dispose()

    run(scenario())


def test_reset_rejects_invalid_expired_and_weak_password():
    async def scenario():
        engine, sessions, client, sender, ids = await scenario_parts()
        invalid = await client.post("/auth/password/reset",
                                    json={"token": "x" * 43, "new_password": NEW_PASSWORD})
        assert invalid.status_code == 400
        assert invalid.json()["detail"] == "Token inválido ou expirado"
        short = await client.post("/auth/password/reset",
                                  json={"token": "curto", "new_password": NEW_PASSWORD})
        assert short.status_code == 400

        await client.post("/auth/password/forgot", json={"email": "off@empresa.com"})
        await client.post("/auth/password/forgot", json={"email": "ana@empresa.com"})
        raw = token_from(sender.sent[0])

        weak = await client.post("/auth/password/reset", json={"token": raw, "new_password": "1234567"})
        assert weak.status_code == 422
        async with sessions() as db:  # senha fraca não consome o token
            row = await db.scalar(select(PasswordResetToken)
                                  .where(PasswordResetToken.token_hash == hash_reset_token(raw)))
            assert row.used_at is None
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            await db.commit()

        expired = await client.post("/auth/password/reset",
                                    json={"token": raw, "new_password": NEW_PASSWORD})
        assert expired.status_code == 400
        assert await password_matches(sessions, ids["ana"], OLD_PASSWORD)
        await client.aclose()
        await engine.dispose()

    run(scenario())


def test_reset_is_refused_when_the_account_was_deactivated_after_the_request():
    async def scenario():
        engine, sessions, client, sender, ids = await scenario_parts()
        await client.post("/auth/password/forgot", json={"email": "ana@empresa.com"})
        raw = token_from(sender.sent[0])
        async with sessions() as db:
            for user_id in (ids["ana"], ids["ana_b"]):
                (await db.get(User, user_id)).is_active = False
            await db.commit()
        response = await client.post("/auth/password/reset",
                                     json={"token": raw, "new_password": NEW_PASSWORD})
        assert response.status_code == 400
        await client.aclose()
        await engine.dispose()

    run(scenario())


def test_new_request_keeps_previous_link_valid_and_rapid_repeats_send_nothing():
    async def scenario():
        engine, sessions, client, sender, ids = await scenario_parts()
        # um link antigo, emitido há 5 minutos
        old_raw = "o" * 43
        async with sessions() as db:
            db.add(PasswordResetToken(
                tenant_id=TENANT_A, user_id=ids["ana"], token_hash=hash_reset_token(old_raw),
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=55),
                created_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            ))
            await db.commit()

        await client.post("/auth/password/forgot", json={"email": "ana@empresa.com"})
        assert len(sender.sent) == 2
        # repetir logo em seguida não gera novos e-mails
        await client.post("/auth/password/forgot", json={"email": "ana@empresa.com"})
        assert len(sender.sent) == 2

        hashes_a = {t.token_hash for t in await _tokens(sessions, TENANT_A)}
        fresh_a = next(token_from(m) for m in sender.sent
                       if hash_reset_token(token_from(m)) in hashes_a)
        # Um novo pedido não revoga o link anterior: quem repete o e-mail da vítima não consegue
        # invalidar o link que ela está prestes a usar.
        ok = await client.post("/auth/password/reset",
                               json={"token": old_raw, "new_password": NEW_PASSWORD})
        assert ok.status_code == 204
        # Usar um link queima os demais pendentes da conta.
        burned = await client.post("/auth/password/reset",
                                   json={"token": fresh_a, "new_password": "outra-senha-forte"})
        assert burned.status_code == 400
        assert await password_matches(sessions, ids["ana"], NEW_PASSWORD)
        await client.aclose()
        await engine.dispose()

    run(scenario())


async def _tokens(sessions, tenant_id):
    async with sessions() as db:
        return (await db.scalars(
            select(PasswordResetToken).where(PasswordResetToken.tenant_id == tenant_id)
        )).all()


def test_email_body_names_the_company_and_the_validity_without_leaking_in_logs(caplog):
    class Failing:
        async def send(self, *, to, subject, body):
            raise ConnectionRefusedError(f"recusado para {to}")

    from app.application.password_reset import ResetDelivery

    delivery = ResetDelivery(email="ana@empresa.com", tenant_name="Empresa A",
                             reset_url="http://x/redefinir-senha?token=segredo", ttl_minutes=60)
    sender = CapturingSender()
    run(EmailPasswordResetNotifier(sender).send_reset(delivery))
    assert "Empresa A" in sender.sent[0]["body"]
    assert "60 minutos" in sender.sent[0]["body"]

    caplog.set_level("INFO", logger="credly.notifications")
    run(EmailPasswordResetNotifier(Failing()).send_reset(delivery))
    assert "ConnectionRefusedError" in caplog.text
    assert "ana@empresa.com" not in caplog.text
    assert "segredo" not in caplog.text
