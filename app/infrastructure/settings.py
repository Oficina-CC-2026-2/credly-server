import hashlib
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.infrastructure.field_encryption import parse_keyring

JWT_SECRET_PLACEHOLDER_PREFIX = "change-me"
# Segredos que já foram versionados no .env.example: públicos, valem só em development.
# Guardamos apenas o SHA-256: o código precisa reconhecê-los, não carregar o valor.
PUBLISHED_JWT_SECRET_SHA256 = frozenset({
    "25624abb8bce49f3848ce6f490689f88836f056df154453f08d17ff264317296",
})


def is_public_jwt_secret(secret: str) -> bool:
    return (
        secret.lower().startswith(JWT_SECRET_PLACEHOLDER_PREFIX)
        or hashlib.sha256(secret.encode()).hexdigest() in PUBLISHED_JWT_SECRET_SHA256
    )


# Senhas que vêm nos defaults do Settings, no .env.example e no compose de desenvolvimento.
# Servem só em development; fora dele o processo se recusa a subir com qualquer uma delas.
WEAK_SERVICE_PASSWORDS = frozenset({
    "credly", "credly-minio-development", "123456", "password", "postgres", "admin", "root",
    "secret", "changeme", "minioadmin",
    "credly-app-dev",  # POSTGRES_APP_PASSWORD padrão do docker-compose.yml (api_user)
})
MIN_SERVICE_PASSWORD_LENGTH = 8


class InsecureConfigurationError(ValueError):
    """Configuração com credencial padrão ou ausente fora de development."""


def is_weak_service_password(password: str | None) -> bool:
    if not password or len(password) < MIN_SERVICE_PASSWORD_LENGTH:
        return True
    lowered = password.lower()
    return lowered in WEAK_SERVICE_PASSWORDS or lowered.startswith(JWT_SECRET_PLACEHOLDER_PREFIX)


def _url_credentials(url: str) -> tuple[str | None, str | None]:
    try:
        parts = urlsplit(url)
        return parts.username, parts.password
    except ValueError:
        return None, None


class Settings(BaseSettings):
    app_name: str = "Credly API - Gestão de Viagens e Despesas"
    app_version: str = "0.1.0"
    environment: Literal["development", "test", "production"] = "development"
    # Credencial do DONO do schema (superusuário do contêiner Postgres): só migração e seed.
    database_url: SecretStr | None = None
    # Credencial da APLICAÇÃO (api, worker e beat): papel `api_user`, sem superusuário e sem
    # BYPASSRLS. Sem ela, o processo cai na credencial do dono (só development; ver
    # `runtime_async_database_url`).
    app_database_url: SecretStr | None = None
    redis_url: SecretStr = SecretStr("redis://localhost:6379/0")
    jwt_secret: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("jwt_secret", "JWT_SECRET_KEY", "CREDLY_JWT_SECRET"),
    )
    jwt_issuer: str = "costly"
    jwt_audience: str = "costly-api"
    access_token_ttl_seconds: int = Field(default=300, ge=60, le=1800)
    refresh_token_ttl_seconds: int = Field(default=604800, ge=300)
    # Cookie do refresh token do painel. O caminho é o que o NAVEGADOR enxerga: o painel chama a
    # API por /api (nginx/Caddy/Vite removem o prefixo), então o padrão leva o /api. Sem proxy,
    # use /auth/browser/refresh. Secure só pode ser desligado em desenvolvimento por HTTP puro.
    auth_refresh_cookie_path: str = Field(
        default="/api/auth/browser/refresh", pattern=r"^/[^\s;,]*$",
    )
    auth_cookie_secure: bool = True
    # Tolerância de rotação do refresh token: se a resposta de /auth/refresh se perde, o cliente
    # repete com o refresh antigo. Dentro desta janela (segundos) o refresh imediatamente anterior
    # ainda é aceito e devolve o MESMO par já emitido; fora dela, ou para tokens mais antigos, o
    # reuso derruba a sessão. 0 desliga a tolerância (rotação estrita).
    auth_refresh_reuse_grace_seconds: int = Field(default=10, ge=0, le=120)
    # Bloqueio por conta (e-mail + tenant) no login: acima do limite por IP (5) para que um
    # único IP não consiga trancar a conta de outra pessoa sozinho.
    login_account_attempts: int = Field(default=10, ge=1)
    login_account_window_seconds: int = Field(default=900, ge=1)
    login_account_backoff_seconds: int = Field(default=30, ge=1)
    login_account_max_backoff_seconds: int = Field(default=900, ge=1)
    invitation_ttl_hours: int = Field(default=72, ge=1, le=720)
    invitation_acceptance_url: str = "http://localhost:5173/accept-invite"
    # Base pública do painel; o link de recuperação de senha é <frontend_url>/redefinir-senha.
    frontend_url: str = "http://localhost:5173"
    password_reset_ttl_minutes: int = Field(default=60, ge=5, le=1440)
    mongo_url: SecretStr = SecretStr("mongodb://localhost:27017")
    mongo_db: str = "credly"
    object_storage_endpoint: str = "http://localhost:9000"
    object_storage_internal_endpoint: str | None = None
    # Readiness probe URL; defaults to the MinIO liveness path on the endpoint.
    object_storage_health_url: str | None = None
    object_storage_access_key: str = "credly-minio"
    object_storage_secret_key: SecretStr = SecretStr("credly-minio-development")
    object_storage_bucket: str = "credly-receipts"
    object_storage_region: str = "us-east-1"
    receipt_url_ttl_seconds: int = Field(default=300, ge=1, le=900)
    receipt_max_size_bytes: int = Field(default=10 * 1024 * 1024, ge=1)
    # S5-15: sem smtp_host, o e-mail de notificação só é registrado no log (com endereço mascarado).
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_from: str = "Credly <nao-responda@credly.local>"
    smtp_starttls: bool = True
    smtp_timeout_seconds: int = Field(default=10, ge=1, le=60)
    cors_allowed_origins: str = "http://localhost:8081,http://127.0.0.1:8081"
    # None = automático: ligado fora de development (o TLS termina no proxy), desligado em development.
    # Defina CREDLY_SECURITY_HSTS_ENABLED=false só para um ambiente que ainda não serve HTTPS.
    security_hsts_enabled: bool | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    metrics_token: SecretStr | None = None
    sentry_dsn: SecretStr | None = None
    sentry_traces_sample_rate: float = Field(default=0.0, ge=0, le=1)
    seed_password: SecretStr = SecretStr("123456")
    # Libera os seeds de demonstração num ambiente marcado como produção (só a homologação).
    allow_demo_seed: bool = False

    # LGPD: cifra em repouso de CPF, telefone e chave PIX (ver app/infrastructure/field_encryption.py).
    # Chaveiro "id:chave,id:chave" (chave = 32 bytes em base64 url-safe): a primeira cifra, todas decifram.
    # Sem elas, development e test usam uma chave pública de desenvolvimento; production recusa subir.
    pii_encryption_keys: SecretStr | None = None
    pii_blind_index_key: SecretStr | None = None
    # LGPD: retenção e expurgo (tarefa do Celery Beat, app/modules/retention). Nada é apagado
    # enquanto retention_enabled for falso; com retention_dry_run só relata o que seria removido.
    # Cada prazo é em dias; 0 desliga aquele tipo de dado. Os padrões são conservadores.
    retention_enabled: bool = False
    retention_dry_run: bool = True
    retention_batch_size: int = Field(default=500, ge=1, le=10000)
    retention_deactivated_user_days: int = Field(default=365, ge=0)
    retention_receipt_days: int = Field(default=1825, ge=0)
    retention_expired_token_days: int = Field(default=30, ge=0)
    retention_audit_days: int = Field(default=1825, ge=0)
    retention_privacy_audit_days: int = Field(default=1825, ge=0)
    retention_notification_days: int = Field(default=730, ge=0)

    @property
    def password_reset_url(self) -> str:
        return f"{self.frontend_url.rstrip('/')}/redefinir-senha"

    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.cors_allowed_origins.split(",") if origin.strip()]

    @field_validator("jwt_secret")
    @classmethod
    def validate_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value().encode()) < 32:
            raise ValueError("JWT secret must contain at least 32 bytes")
        return value

    @field_validator("pii_encryption_keys", "pii_blind_index_key", mode="before")
    @classmethod
    def blank_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def validate_pii_keys(self) -> "Settings":
        """Chave malformada derruba o boot em qualquer ambiente (a mensagem não repete a chave)."""
        if self.pii_encryption_keys is not None:
            parse_keyring(self.pii_encryption_keys.get_secret_value())
        if self.pii_blind_index_key is not None:
            try:
                parse_keyring("blind:" + self.pii_blind_index_key.get_secret_value())
            except ValueError as error:
                raise ValueError(f"CREDLY_PII_BLIND_INDEX_KEY inválida: {error}") from None
        return self

    @field_validator("metrics_token", "sentry_dsn")
    @classmethod
    def blank_means_disabled(cls, value: SecretStr | None, info: ValidationInfo) -> SecretStr | None:
        """`CREDLY_METRICS_TOKEN=` vazio (o que o compose repassa) desliga o recurso; token fraco não liga."""
        if value is None or not value.get_secret_value().strip():
            return None
        if info.field_name == "metrics_token" and len(value.get_secret_value()) < 16:
            raise ValueError("CREDLY_METRICS_TOKEN precisa ter ao menos 16 caracteres")
        return value

    @model_validator(mode="after")
    def refuse_public_jwt_secret(self) -> "Settings":
        """O segredo de exemplo do .env.example (e o que já foi publicado) só vale em development."""
        if self.jwt_secret is not None and self.environment != "development":
            secret = self.jwt_secret.get_secret_value()
            if is_public_jwt_secret(secret):
                raise ValueError(
                    "JWT_SECRET_KEY de exemplo não é aceito fora de development; "
                    "gere um segredo próprio (python -c 'import secrets; print(secrets.token_urlsafe(48))')"
                )
        return self

    @model_validator(mode="after")
    def require_secure_auth_cookie_in_production(self) -> "Settings":
        if self.environment == "production" and not self.auth_cookie_secure:
            raise ValueError("CREDLY_AUTH_COOKIE_SECURE não pode ser false em produção")
        return self

    @model_validator(mode="after")
    def default_hsts_outside_development(self) -> "Settings":
        if self.security_hsts_enabled is None:
            self.security_hsts_enabled = self.environment != "development"
        return self

    def insecure_defaults(self) -> list[str]:
        """Nomes (nunca valores) das credenciais padrão ou ausentes; só importam fora de development."""
        findings: list[str] = []
        if self.jwt_secret is None:
            findings.append("JWT_SECRET_KEY ausente")
        database_url = self.database_url.get_secret_value() if self.database_url else ""
        app_database_url = self.app_database_url.get_secret_value() if self.app_database_url else ""
        # A API, o worker e o beat conectam com a credencial da aplicação (api_user); a do dono do
        # schema só existe nos processos de migração e seed. Cada URL presente é conferida; sem
        # nenhuma, vale a montada pelas partes CREDLY_POSTGRES_* (o que o código usaria).
        if app_database_url and is_weak_service_password(_url_credentials(app_database_url)[1]):
            findings.append("senha do Postgres em CREDLY_APP_DATABASE_URL padrão, curta ou ausente")
        if database_url and "sqlite" in database_url.split(":", 1)[0]:
            pass  # banco em arquivo/memória não tem senha de serviço
        elif database_url:
            if is_weak_service_password(_url_credentials(database_url)[1]):
                findings.append("senha do Postgres em CREDLY_DATABASE_URL padrão, curta ou ausente")
        elif not app_database_url and is_weak_service_password(self.postgres_password):
            findings.append("CREDLY_POSTGRES_PASSWORD padrão, curta ou ausente")
        if is_weak_service_password(self.object_storage_secret_key.get_secret_value()):
            findings.append("CREDLY_OBJECT_STORAGE_SECRET_KEY padrão, curta ou ausente")
        if not all(_url_credentials(self.mongo_url.get_secret_value())):
            findings.append("CREDLY_MONGO_URL sem usuário e senha")
        if not _url_credentials(self.redis_url.get_secret_value())[1]:
            findings.append("CREDLY_REDIS_URL sem senha")
        return findings

    def assert_safe_for_environment(self) -> None:
        """Recusa subir fora de development com credencial padrão, como o segredo JWT já faz."""
        if self.environment == "development":
            return
        findings = self.insecure_defaults()
        if findings:
            raise InsecureConfigurationError(
                f"Configuração insegura com CREDLY_ENVIRONMENT={self.environment}: "
                + "; ".join(findings)
                + ". Defaults de desenvolvimento só valem em development; defina credenciais próprias "
                "(openssl rand -hex 32)."
            )

    # PostgreSQL (Banco de Dados para o Multi-tenant)
    postgres_user: str = "credly"
    postgres_password: str = "credly"
    postgres_host: str = "db"
    postgres_port: str = "5432"
    postgres_db: str = "credly"

    @property
    def async_database_url(self) -> str:
        if self.database_url is not None and self.database_url.get_secret_value():
            return self.database_url.get_secret_value()
        return f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"

    @property
    def sync_database_url(self) -> str:
        if self.database_url is not None and self.database_url.get_secret_value():
            val = self.database_url.get_secret_value()
            if "sqlite+aiosqlite://" in val:
                return val.replace("sqlite+aiosqlite://", "sqlite://", 1)
            return val.replace("postgresql+asyncpg://", "postgresql://", 1)
        return f"postgresql://{self.postgres_user}:{self.postgres_password}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"

    @property
    def uses_app_database_role(self) -> bool:
        """True quando a aplicação tem credencial própria, distinta da do dono do schema."""
        return self.app_database_url is not None and bool(self.app_database_url.get_secret_value())

    @property
    def runtime_async_database_url(self) -> str:
        """URL que a API, o worker e o beat usam: `app_database_url`, ou a do dono em development."""
        if self.uses_app_database_role:
            return self.app_database_url.get_secret_value()
        return self.async_database_url

    @property
    def runtime_sync_database_url(self) -> str:
        """Mesma credencial de `runtime_async_database_url`, para o driver síncrono (Celery)."""
        if self.uses_app_database_role:
            val = self.app_database_url.get_secret_value()
            if "sqlite+aiosqlite://" in val:
                return val.replace("sqlite+aiosqlite://", "sqlite://", 1)
            return val.replace("postgresql+asyncpg://", "postgresql://", 1)
        return self.sync_database_url

    llm_base_url: str = "http://localhost:11434/v1"
    llm_api_key: str = ""
    llm_model: str = "llama3.1:8b"
    llm_timeout_seconds: float = 20.0
    llm_use_response_format: bool = True
    ocr_confidence_threshold: float = Field(default=0.85, ge=0, le=1)
    # Tesseract: modo de segmentação principal e os de reserva, usados em ordem quando a leitura
    # não achou um total com valor. O padrão do Tesseract (3) perdeu o total em 20 de 20 notas.
    ocr_tesseract_psm: int = Field(default=6, ge=0, le=13)
    ocr_tesseract_fallback_psms: str = "11,3"
    # PDF de nota (DANFE de hotel): só as primeiras páginas e até este tamanho.
    ocr_pdf_max_pages: int = Field(default=5, ge=1, le=50)
    ocr_pdf_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1)
    # Varredura de leituras paradas (Celery Beat): reenfileira o que ficou pendente/processando
    # há mais de N minutos, até M vezes; depois marca como falhou.
    ocr_requeue_after_minutes: int = Field(default=10, ge=1)
    ocr_requeue_max_attempts: int = Field(default=3, ge=1)
    ocr_requeue_interval_seconds: int = Field(default=300, ge=30)
    ocr_requeue_batch_size: int = Field(default=100, ge=1, le=1000)

    @field_validator("ocr_tesseract_fallback_psms")
    @classmethod
    def validate_fallback_psms(cls, value: str) -> str:
        for item in value.split(","):
            if item.strip() and not (item.strip().isdigit() and 0 <= int(item) <= 13):
                raise ValueError("ocr_tesseract_fallback_psms deve ser uma lista de números de 0 a 13")
        return value

    @property
    def ocr_tesseract_fallback_psm_list(self) -> list[int]:
        return [int(item) for item in self.ocr_tesseract_fallback_psms.split(",") if item.strip()]

    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="CREDLY_", extra="ignore", hide_input_in_errors=True, populate_by_name=True,
    )


@lru_cache
def get_settings() -> Settings:
    # Caminho de runtime (API, worker, beat, seeds): aqui a configuração insegura derruba o processo.
    # Settings(...) construído direto, como nos testes, não passa por esta checagem.
    settings = Settings()
    settings.assert_safe_for_environment()
    return settings
