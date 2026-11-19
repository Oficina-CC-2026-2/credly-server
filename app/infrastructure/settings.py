from functools import lru_cache
from typing import Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

JWT_SECRET_PLACEHOLDER_PREFIX = "change-me"
# Segredos que já foram versionados no .env.example: públicos, valem só em development.
PUBLISHED_JWT_SECRETS = frozenset({
    "SROmwJq3F7RJQVumWCF3lDoxUUtXjqRLsQzwvSVhPXa3tfQo5eTnK5zYrWBOV37w",
})


def is_public_jwt_secret(secret: str) -> bool:
    return secret.lower().startswith(JWT_SECRET_PLACEHOLDER_PREFIX) or secret in PUBLISHED_JWT_SECRETS


class Settings(BaseSettings):
    app_name: str = "Credly API - Gestão de Viagens e Despesas"
    app_version: str = "0.1.0"
    environment: Literal["development", "test", "production"] = "development"
    database_url: SecretStr | None = None
    redis_url: SecretStr = SecretStr("redis://localhost:6379/0")
    jwt_secret: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("jwt_secret", "JWT_SECRET_KEY", "CREDLY_JWT_SECRET"),
    )
    jwt_issuer: str = "costly"
    jwt_audience: str = "costly-api"
    access_token_ttl_seconds: int = Field(default=300, ge=60, le=1800)
    refresh_token_ttl_seconds: int = Field(default=604800, ge=300)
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
    security_hsts_enabled: bool = False
    seed_password: SecretStr = SecretStr("123456")
    # Libera os seeds de demonstração num ambiente marcado como produção (só a homologação).
    allow_demo_seed: bool = False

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

    llm_base_url: str = "http://localhost:11434/v1"
    llm_api_key: str = ""
    llm_model: str = "llama3.1:8b"
    llm_timeout_seconds: float = 20.0
    llm_use_response_format: bool = True
    ocr_confidence_threshold: float = Field(default=0.85, ge=0, le=1)

    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="CREDLY_", extra="ignore", hide_input_in_errors=True, populate_by_name=True,
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
