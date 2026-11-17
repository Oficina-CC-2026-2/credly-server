import asyncio
import logging

import pytest

from app.infrastructure import invitations
from app.infrastructure.settings import Settings

URL = "http://localhost:5173/accept-invite?token=segredo123"
EMAIL = "maria@empresa.com"


def send(monkeypatch, caplog, env: str) -> str:
    monkeypatch.setattr(invitations, "get_settings",
                        lambda: Settings(environment=env, _env_file=None))
    caplog.set_level(logging.INFO, logger="credly.notifications")
    asyncio.run(invitations.ConsoleInvitationNotifier().send_invitation(EMAIL, URL))
    return caplog.text


@pytest.mark.parametrize("env", ["test", "production"])
def test_fora_de_dev_nao_loga_token_nem_email(monkeypatch, caplog, env):
    log = send(monkeypatch, caplog, env)
    assert "segredo123" not in log
    assert EMAIL not in log
    assert "m***@empresa.com" in log


def test_em_dev_mostra_link_para_testar(monkeypatch, caplog):
    assert "segredo123" in send(monkeypatch, caplog, "development")