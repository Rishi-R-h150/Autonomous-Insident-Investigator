"""Typed settings loaded from the environment and an optional `.env` file."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["dev", "test", "ci", "prod"]
ReasoningEffort = Literal["minimal", "low", "medium", "high"]


class Settings(BaseSettings):
    """All runtime configuration. Every field maps to an upper-case env var."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Environment = "dev"
    log_level: str = "INFO"
    log_json: bool = False

    database_url: str = "postgresql://aii:aii@localhost:5432/aii"
    redis_url: str = "redis://localhost:6379/0"

    # LLM (Gemini via google-genai). The key is optional so the app can boot
    # without one; LLMClient raises a clear error when it is actually needed.
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-flash-latest"
    llm_timeout_s: float = Field(default=60.0, gt=0)
    llm_max_retries: int = Field(default=3, ge=0, le=10)
    llm_max_output_tokens: int = Field(default=8192, gt=0)
    llm_reasoning_effort: ReasoningEffort | None = None


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings, read once."""
    return Settings()
