"""M8: segredo de exemplo só em development e portas do compose de desenvolvimento só no loopback."""
import hashlib
import logging
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.infrastructure.settings import (
    PUBLISHED_JWT_SECRET_SHA256,
    Settings,
    is_public_jwt_secret,
)
from app.main import create_app
from credly_test_support.published_secrets import PUBLISHED_JWT_SECRETS

ROOT = Path(__file__).resolve().parents[1]
GENERATED = "k9Zq-Lw3Xr7vT1mN8bYc5dFgHjKp2sQe4uAoRiEx6W0"


def env_example_secret() -> str:
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    return re.search(r"^JWT_SECRET_KEY=(.+)$", text, re.M).group(1).strip()


def test_env_example_ships_a_placeholder_that_still_boots_in_development():
    secret = env_example_secret()
    assert is_public_jwt_secret(secret) and secret not in PUBLISHED_JWT_SECRETS
    assert len(secret.encode()) >= 32  # `cp .env.example .env` continua passando na validação de tamanho
    settings = Settings(environment="development", jwt_secret=secret, _env_file=None)
    assert settings.jwt_secret.get_secret_value() == secret


@pytest.mark.parametrize("environment", ["production", "test"])
@pytest.mark.parametrize("secret", [None, *PUBLISHED_JWT_SECRETS])
def test_example_and_published_secrets_are_refused_outside_development(environment, secret):
    with pytest.raises(ValidationError, match="não é aceito fora de development"):
        Settings(environment=environment, jwt_secret=secret or env_example_secret(), _env_file=None)


def test_a_generated_secret_is_accepted_everywhere():
    for environment in ("development", "test", "production"):
        assert Settings(environment=environment, jwt_secret=GENERATED, _env_file=None)


def test_the_error_does_not_echo_the_secret():
    with pytest.raises(ValidationError) as error:
        Settings(environment="production", jwt_secret=env_example_secret(), _env_file=None)
    assert env_example_secret() not in str(error.value)


def test_development_boot_with_the_placeholder_logs_a_warning(caplog):
    caplog.set_level(logging.WARNING, logger="credly.security")
    create_app(Settings(environment="development", jwt_secret=env_example_secret(), _env_file=None))
    assert [r for r in caplog.records if r.name == "credly.security"]
    assert "JWT_SECRET_KEY de exemplo" in caplog.text
    caplog.clear()
    create_app(Settings(environment="development", jwt_secret=GENERATED, _env_file=None))
    assert not [r for r in caplog.records if r.name == "credly.security"]


def test_dev_compose_publishes_every_port_on_loopback_only():
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    published = [
        spec for spec in re.findall(r'^\s+- "([^"]+)"\s*$', text, re.M)
        if re.fullmatch(r".*\d+:\d+", spec)
    ]
    assert len(published) >= 6  # api, db, redis, mongo, minio (2)
    for spec in published:
        assert spec.startswith(("127.0.0.1:", "${API_HOST_IP:-127.0.0.1}:",
                                "${MINIO_HOST_IP:-127.0.0.1}:")), spec


def test_dev_compose_seed_requires_the_password_without_a_default():
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "CREDLY_SEED_PASSWORD:-123456" not in text
    assert "CREDLY_SEED_PASSWORD:?" in text


def test_production_code_keeps_only_the_hash_of_published_secrets():
    """O valor do segredo publicado não fica em app/; o código só reconhece o hash dele."""
    for secret in PUBLISHED_JWT_SECRETS:
        assert hashlib.sha256(secret.encode()).hexdigest() in PUBLISHED_JWT_SECRET_SHA256
        assert is_public_jwt_secret(secret)
        for path in (ROOT / "app").rglob("*.py"):
            assert secret not in path.read_text(encoding="utf-8"), path
