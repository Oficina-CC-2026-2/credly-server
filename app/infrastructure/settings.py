from functools import lru_cache

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Credly Server"
    app_version: str = "0.1.0"
    database_url: SecretStr | None = None
    redis_url: SecretStr = SecretStr("redis://localhost:6379/0")
    jwt_secret: SecretStr | None = None
    jwt_issuer: str = "costly"
    jwt_audience: str = "costly-api"

    @field_validator("jwt_secret")
    @classmethod
    def validate_secret(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and len(value.get_secret_value().encode()) < 32:
            raise ValueError("JWT secret must contain at least 32 bytes")
        return value

    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="CREDLY_", extra="ignore", hide_input_in_errors=True,
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
