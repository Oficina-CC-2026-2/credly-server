from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_name: str = "Credly Server"
    app_version: str = "0.1.0"

    llm_base_url: str = "http://localhost:11434/v1"
    llm_api_key: str = ""
    llm_model: str = "llama3.1:8b"
    llm_timeout_seconds: float = 20.0
    llm_use_response_format: bool = True
    ocr_confidence_threshold: float = 0.85

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="CREDLY_",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
