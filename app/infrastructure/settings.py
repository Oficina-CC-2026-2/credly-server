from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Credly Server"
    app_version: str = "0.1.0"

    # PostgreSQL (Banco de Dados para o Multi-tenant)
    postgres_user: str = "credly"
    postgres_password: str = "credly"
    postgres_host: str = "localhost"
    postgres_port: str = "5433"
    postgres_db: str = "credly"

    @property
    def async_database_url(self) -> str:
        return f"postgresql+asyncpg://{self.postgres_user}:{self.postgres_password}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"

    @property
    def sync_database_url(self) -> str:
        return f"postgresql://{self.postgres_user}:{self.postgres_password}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="CREDLY_",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
