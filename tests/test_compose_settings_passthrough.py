"""Toda configuração de settings.py precisa chegar à api, ao worker e ao beat nos dois compose.

O compose de desenvolvimento repassava só um subconjunto antigo: com `CREDLY_METRICS_TOKEN` no `.env`,
`/metrics` respondia 404 porque a variável nunca chegava ao contêiner (e o mesmo valia para as de
autenticação, HSTS e retenção). Agora cada serviço recebe a lista inteira; uma linha `NOME:` (sem valor)
passa a variável do `.env` quando ela existe e, quando não existe, nem entra no contêiner, então vale o
padrão do código. Configuração nova em settings.py sem a linha correspondente derruba este teste.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from app.infrastructure.settings import Settings

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.homolog.yml")
SERVICES = ("api", "worker", "beat")

# Configurações que de propósito NÃO chegam aos serviços de aplicação (motivo ao lado).
NOT_FOR_RUNTIME = {
    "database_url": "credencial do DONO do schema: só migrate e seed (a aplicação usa app_database_url/api_user)",
    "seed_password": "só o serviço seed",
    "allow_demo_seed": "só o serviço seed",
    "postgres_user": "monta a URL do dono: só migrate e seed",
    "postgres_password": "monta a URL do dono: só migrate e seed",
    "postgres_host": "monta a URL do dono: só migrate e seed",
    "postgres_port": "monta a URL do dono: só migrate e seed",
    "postgres_db": "monta a URL do dono: só migrate e seed",
}


def env_names(field_name: str) -> set[str]:
    """Nomes de variável que alimentam o campo (prefixo CREDLY_ e apelidos declarados)."""
    names = {f"CREDLY_{field_name.upper()}"}
    alias = Settings.model_fields[field_name].validation_alias
    for choice in getattr(alias, "choices", []) or []:
        if isinstance(choice, str):
            names.add(choice.upper() if choice.islower() else choice)
    return names


def service_environment(compose: dict, service: str) -> dict:
    raw = compose["services"][service].get("environment") or {}
    if isinstance(raw, list):
        return {item.split("=", 1)[0]: (item.split("=", 1)[1] if "=" in item else None) for item in raw}
    return raw


def load(name: str) -> dict:
    return yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))


def reaches(environment: dict, field_name: str) -> bool:
    return bool(env_names(field_name) & set(environment))


@pytest.mark.parametrize("compose_name", COMPOSE_FILES)
@pytest.mark.parametrize("service", SERVICES)
def test_every_setting_reaches_the_service(compose_name, service):
    environment = service_environment(load(compose_name), service)
    missing = sorted(
        f"CREDLY_{name.upper()}"
        for name in Settings.model_fields
        if name not in NOT_FOR_RUNTIME and not reaches(environment, name)
    )
    assert not missing, (
        f"{compose_name}: o serviço `{service}` não recebe {missing}. Acrescente uma linha `NOME:` "
        "(sem valor) no bloco de configurações do compose, ou, se for só do seed/migrate, uma entrada "
        "em NOT_FOR_RUNTIME deste teste com o motivo."
    )


def test_the_owner_credentials_stay_out_of_the_runtime_services():
    for compose_name in COMPOSE_FILES:
        compose = load(compose_name)
        for service in SERVICES:
            environment = service_environment(compose, service)
            for name in NOT_FOR_RUNTIME:
                assert not reaches(environment, name), (
                    f"{compose_name}: `{service}` recebe {name}, que é só do seed/migrate"
                )


def test_exemptions_are_real_settings_and_not_stale():
    assert set(NOT_FOR_RUNTIME) <= set(Settings.model_fields)


def test_env_example_documents_every_setting_of_the_runtime():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    documented = set(re.findall(r"^#?\s*(?:export\s+)?([A-Z][A-Z0-9_]+)=", text, re.M))
    missing = sorted(
        f"CREDLY_{name.upper()}"
        for name in Settings.model_fields
        if name not in NOT_FOR_RUNTIME and not (env_names(name) & documented)
    )
    assert not missing, f".env.example não documenta {missing}"


# ------------------------------------------------------------ o compose de verdade resolve o `.env`


@pytest.mark.skipif(shutil.which("docker") is None, reason="Exige o docker compose")
def test_a_value_in_the_env_file_reaches_api_worker_and_beat(tmp_path):
    """O defeito do testador: `CREDLY_METRICS_TOKEN` no `.env` não chegava ao contêiner."""
    env_file = tmp_path / "test.env"
    env_file.write_text("\n".join([
        "JWT_SECRET_KEY=" + "k" * 40,
        "CREDLY_METRICS_TOKEN=metrics-token-do-teste",
        "CREDLY_AUTH_REFRESH_REUSE_GRACE_SECONDS=7",
        "CREDLY_SECURITY_HSTS_ENABLED=true",
        "CREDLY_RETENTION_RECEIPT_DAYS=900",
        "CREDLY_SMTP_TIMEOUT_SECONDS=15",
    ]) + "\n", encoding="utf-8")
    result = subprocess.run(
        ["docker", "compose", "--env-file", str(env_file), "-f", str(ROOT / "docker-compose.yml"),
         "config", "--format", "json"],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    services = json.loads(result.stdout)["services"]
    for service in SERVICES:
        environment = services[service]["environment"]
        assert environment["CREDLY_METRICS_TOKEN"] == "metrics-token-do-teste", service
        assert environment["CREDLY_AUTH_REFRESH_REUSE_GRACE_SECONDS"] == "7", service
        assert environment["CREDLY_SECURITY_HSTS_ENABLED"] == "true", service
        assert environment["CREDLY_RETENTION_RECEIPT_DAYS"] == "900", service
        assert environment["CREDLY_SMTP_TIMEOUT_SECONDS"] == "15", service
        # o que o `.env` não define sai como `null` no `config` e não é criado no contêiner (vale o
        # padrão do código): nunca como texto vazio
        assert environment.get("CREDLY_AUTH_COOKIE_SECURE") is None, service
        # nada do dono do schema
        assert "CREDLY_DATABASE_URL" not in environment, service


@pytest.mark.skipif(shutil.which("docker") is None, reason="Exige o docker compose")
def test_the_unset_settings_do_not_become_empty_strings(tmp_path):
    """Valor vazio quebraria as numéricas (`CREDLY_...=` vira int inválido): sem valor, nem entra."""
    env_file = tmp_path / "test.env"
    env_file.write_text("JWT_SECRET_KEY=" + "k" * 40 + "\n", encoding="utf-8")
    result = subprocess.run(
        ["docker", "compose", "--env-file", str(env_file), "-f", str(ROOT / "docker-compose.yml"),
         "config", "--format", "json"],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    for service in SERVICES:
        environment = json.loads(result.stdout)["services"][service]["environment"]
        numeric = [
            f"CREDLY_{name.upper()}" for name, field in Settings.model_fields.items()
            if field.annotation in (int, bool) and f"CREDLY_{name.upper()}" in environment
        ]
        assert all(environment[key] != "" for key in numeric), (service, numeric)
