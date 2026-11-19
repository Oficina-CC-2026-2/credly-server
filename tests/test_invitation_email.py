"""Convite entregue por e-mail com o mesmo remetente das notificações de aprovação."""
import asyncio
import logging
from types import SimpleNamespace
from uuid import uuid4

from pydantic import SecretStr

from app.application.invitations import InvitationService
from app.infrastructure.invitations import EmailInvitationNotifier, invitation_notifier_for
from app.infrastructure.notifications import ConsoleEmailSender, SmtpEmailSender
from app.infrastructure.settings import Settings

URL = "http://localhost:5173/accept-invite?token=segredo123"
EMAIL = "maria@empresa.com"


class CapturingSender:
    def __init__(self, error: Exception | None = None):
        self.sent = []
        self.error = error

    async def send(self, *, to, subject, body):
        if self.error is not None:
            raise self.error
        self.sent.append({"to": to, "subject": subject, "body": body})


def test_invitation_email_carries_the_acceptance_link():
    sender = CapturingSender()
    asyncio.run(EmailInvitationNotifier(sender).send_invitation(EMAIL, URL))

    assert len(sender.sent) == 1
    message = sender.sent[0]
    assert message["to"] == EMAIL
    assert message["subject"].startswith("[Credly]")
    assert URL in message["body"]


def test_invitation_service_sends_the_raw_token_by_email():
    class Repository:
        async def issue(self, tenant_id, email, role, token_hash, expires_at, name=None):
            return SimpleNamespace(id=uuid4(), tenant_id=tenant_id, email=email,
                                   role=SimpleNamespace(value=role), expires_at=expires_at)

    sender = CapturingSender()
    service = InvitationService(Repository(), EmailInvitationNotifier(sender),
                                "https://painel.example/accept-invite")
    created = asyncio.run(service.issue(uuid4(), "Pessoa@Empresa.com", "colaborador"))

    assert sender.sent[0]["to"] == "pessoa@empresa.com"
    assert f"https://painel.example/accept-invite?token={created.raw_token}" in sender.sent[0]["body"]


def test_delivery_failure_does_not_break_issuing_and_does_not_log_the_address(caplog):
    caplog.set_level(logging.INFO, logger="credly.notifications")
    sender = CapturingSender(error=ConnectionRefusedError(f"recusado para {EMAIL}"))

    asyncio.run(EmailInvitationNotifier(sender).send_invitation(EMAIL, URL))

    assert "ConnectionRefusedError" in caplog.text
    assert EMAIL not in caplog.text
    assert "segredo123" not in caplog.text


def test_notifier_uses_smtp_only_when_a_host_is_configured():
    with_host = Settings(environment="production", smtp_host="smtp.example.test",
                         smtp_password=SecretStr("x"), _env_file=None)
    without_host = Settings(environment="production", smtp_host=None, _env_file=None)

    assert isinstance(invitation_notifier_for(with_host).sender, SmtpEmailSender)
    assert isinstance(invitation_notifier_for(without_host).sender, ConsoleEmailSender)


def test_console_fallback_logs_link_only_in_development(caplog):
    caplog.set_level(logging.INFO, logger="credly.notifications")

    development = Settings(environment="development", smtp_host=None, _env_file=None)
    asyncio.run(invitation_notifier_for(development).send_invitation(EMAIL, URL))
    assert "segredo123" in caplog.text
    assert EMAIL not in caplog.text

    caplog.clear()
    production = Settings(environment="production", smtp_host=None, _env_file=None)
    asyncio.run(invitation_notifier_for(production).send_invitation(EMAIL, URL))
    assert "segredo123" not in caplog.text
    assert EMAIL not in caplog.text
    assert "m***@empresa.com" in caplog.text


def test_smtp_sender_delivers_the_invitation(monkeypatch):
    delivered = []

    def fake_send(self, message):
        delivered.append(message)

    monkeypatch.setattr(SmtpEmailSender, "_send_sync", fake_send)
    settings = Settings(environment="production", smtp_host="smtp.example.test", _env_file=None)

    asyncio.run(invitation_notifier_for(settings).send_invitation(EMAIL, URL))

    assert delivered[0]["To"] == EMAIL
    assert URL in delivered[0].get_content()
