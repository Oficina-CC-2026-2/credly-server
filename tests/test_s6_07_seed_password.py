import asyncio

import pytest
from pydantic import SecretStr

from app.db import seed as seed_module
from app.infrastructure.settings import Settings


@pytest.mark.parametrize("password", ["123456", "curta-11ch"])
def test_seed_refuses_weak_password_in_production(monkeypatch, password) -> None:
    settings = Settings(environment="production", seed_password=SecretStr(password))
    monkeypatch.setattr(seed_module, "get_settings", lambda: settings)

    with pytest.raises(SystemExit, match="CREDLY_SEED_PASSWORD"):
        asyncio.run(seed_module.seed())


def test_seed_password_keeps_development_default() -> None:
    assert Settings(_env_file=None).seed_password.get_secret_value() == "123456"
