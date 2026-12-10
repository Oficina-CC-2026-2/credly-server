"""Ops: fora de development a aplicação se recusa a subir com credenciais padrão ou ausentes."""
import os
import secrets

import pytest

from app.infrastructure import settings as settings_module
from app.infrastructure.settings import (
    InsecureConfigurationError, Settings, get_settings, is_weak_service_password,
)

STRONG = {
    "jwt_secret": secrets.token_urlsafe(32),  # gerado a cada execução: nenhum segredo literal no código
    "database_url": "postgresql+asyncpg://credly:7f3a9c1e5b2d48a6b0c4e8f2a6d0b4c8@db:5432/credly",
    "mongo_url": "mongodb://credly_app:9d1b5f3a7c2e4086b8d0f2a4c6e8a0b2@mongo:27017/credly?authSource=credly",
    "redis_url": "redis://:c4a8e2b6d0f4a8c2e6b0d4f8a2c6e0b4@redis:6379/0",
    "object_storage_secret_key": "5e9a3c7b1d5f9a3c7e1b5d9f3a7c1e5b",
}


@pytest.fixture(autouse=True)
def _ambiente_limpo(monkeypatch):
    """Settings lê o ambiente do processo; o CI e a suíte com bancos reais exportam CREDLY_*_DATABASE_URL."""
    for name in list(os.environ):
        if name.startswith("CREDLY_") or name == "JWT_SECRET_KEY":
            monkeypatch.delenv(name)


def build(environment="production", **overrides) -> Settings:
    return Settings(environment=environment, _env_file=None, **{**STRONG, **overrides})


def test_development_aceita_os_padroes_do_desenvolvimento():
    development = Settings(environment="development", _env_file=None)

    development.assert_safe_for_environment()  # não levanta
    assert development.insecure_defaults()  # os padrões continuam existindo, só que tolerados


@pytest.mark.parametrize("environment", ["production", "test"])
def test_fora_de_development_os_padroes_derrubam_o_processo(environment):
    settings = Settings(environment=environment, _env_file=None)

    with pytest.raises(InsecureConfigurationError) as error:
        settings.assert_safe_for_environment()

    message = str(error.value)
    for finding in (
        "JWT_SECRET_KEY ausente", "CREDLY_POSTGRES_PASSWORD", "CREDLY_OBJECT_STORAGE_SECRET_KEY",
        "CREDLY_MONGO_URL sem usuário e senha", "CREDLY_REDIS_URL sem senha",
    ):
        assert finding in message, finding
    # nunca ecoa os valores padrão
    assert "credly-minio-development" not in message


@pytest.mark.parametrize("environment", ["production", "test"])
def test_credenciais_proprias_passam(environment):
    build(environment).assert_safe_for_environment()
    assert build(environment).insecure_defaults() == []


def test_postgres_pelas_partes_tambem_e_conferido():
    parts = {"database_url": None, "postgres_password": "credly"}
    assert "CREDLY_POSTGRES_PASSWORD padrão, curta ou ausente" in build(**parts).insecure_defaults()
    assert build(database_url=None, postgres_password=secrets.token_hex(8)).insecure_defaults() == []


def test_credencial_da_aplicacao_tambem_e_conferida():
    """api, worker e beat conectam como api_user: a senha dele não pode ser a de desenvolvimento."""
    fraca = "postgresql+asyncpg://api_user:credly-app-dev@db:5432/credly"
    achados = build(app_database_url=fraca).insecure_defaults()
    assert "senha do Postgres em CREDLY_APP_DATABASE_URL padrão, curta ou ausente" in achados
    assert "credly-app-dev" not in " ".join(achados)  # só o nome da variável, nunca o valor

    with pytest.raises(InsecureConfigurationError):
        build(app_database_url=fraca).assert_safe_for_environment()


def test_so_a_url_da_aplicacao_forte_basta_nos_processos_sem_a_do_dono():
    """O container da API não recebe a credencial do dono; as partes CREDLY_POSTGRES_* não entram na conta."""
    forte = f"postgresql+asyncpg://api_user:{secrets.token_hex(16)}@db:5432/credly"
    settings = build(database_url=None, app_database_url=forte)

    assert settings.insecure_defaults() == []
    settings.assert_safe_for_environment()  # não levanta


@pytest.mark.parametrize("password", ["credly", "123456", "change-me-please", "curta", "", "Postgres", "minioadmin"])
def test_senha_do_postgres_na_url_padrao_ou_fraca_e_recusada(password):
    url = f"postgresql+asyncpg://credly:{password}@db:5432/credly"

    assert any("Postgres" in finding for finding in build(database_url=url).insecure_defaults())


def test_banco_sqlite_nao_exige_senha_de_servico():
    assert build(database_url="sqlite+aiosqlite:///:memory:").insecure_defaults() == []


@pytest.mark.parametrize("secret", ["credly-minio-development", "minioadmin", "curta", "Change-Me-123456"])
def test_chave_secreta_do_minio_padrao_ou_fraca_e_recusada(secret):
    assert any("OBJECT_STORAGE_SECRET_KEY" in f for f in build(object_storage_secret_key=secret).insecure_defaults())


def test_mongo_sem_autenticacao_e_redis_sem_senha_sao_recusados():
    findings = build(mongo_url="mongodb://mongo:27017", redis_url="redis://redis:6379/0").insecure_defaults()

    assert "CREDLY_MONGO_URL sem usuário e senha" in findings
    assert "CREDLY_REDIS_URL sem senha" in findings


def test_senha_fraca_e_detectada_sem_depender_de_caixa():
    assert all(is_weak_service_password(p) for p in (None, "", "short", "CREDLY", "Credly-Minio-Development", "ChangeMe"))
    assert not is_weak_service_password("3f9a1c7d5b2e8a4c6d0f1b3a5c7e9d2f")


@pytest.fixture
def runtime_env(monkeypatch):
    """Ambiente de um container em produção, passando só pelo que o compose define."""
    for name in list(__import__("os").environ):
        if name.startswith("CREDLY_") or name == "JWT_SECRET_KEY":
            monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


def test_get_settings_recusa_producao_com_padroes_e_aceita_com_segredos_proprios(runtime_env):
    runtime_env.setenv("CREDLY_ENVIRONMENT", "production")
    runtime_env.setenv("JWT_SECRET_KEY", STRONG["jwt_secret"])

    with pytest.raises(InsecureConfigurationError, match="Configuração insegura com CREDLY_ENVIRONMENT=production"):
        get_settings()

    get_settings.cache_clear()
    runtime_env.setenv("CREDLY_DATABASE_URL", STRONG["database_url"])
    runtime_env.setenv("CREDLY_MONGO_URL", STRONG["mongo_url"])
    runtime_env.setenv("CREDLY_REDIS_URL", STRONG["redis_url"])
    runtime_env.setenv("CREDLY_OBJECT_STORAGE_SECRET_KEY", STRONG["object_storage_secret_key"])
    assert get_settings().environment == "production"


def test_get_settings_em_development_continua_subindo_com_os_padroes(runtime_env):
    assert get_settings().environment == "development"


def test_importar_o_app_em_producao_com_padroes_falha_no_boot(runtime_env, monkeypatch):
    """O uvicorn importa app.main:app, que chama get_settings(): sem checagem, subiria inseguro."""
    import importlib
    import sys

    runtime_env.setenv("CREDLY_ENVIRONMENT", "production")
    runtime_env.setenv("JWT_SECRET_KEY", STRONG["jwt_secret"])
    for name in [m for m in sys.modules if m == "app.main"]:
        monkeypatch.delitem(sys.modules, name)

    with pytest.raises(InsecureConfigurationError):
        importlib.import_module("app.main")


def test_modulo_exporta_a_lista_de_senhas_publicas():
    assert {"credly", "credly-minio-development", "123456"} <= settings_module.WEAK_SERVICE_PASSWORDS
