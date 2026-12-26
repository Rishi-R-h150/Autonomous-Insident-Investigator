"""Typed settings loaded from the environment and an optional `.env` file."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["dev", "test", "ci", "prod"]
ReasoningEffort = Literal["minimal", "low", "medium", "high"]
LLMProviderName = Literal["local", "gemini"]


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

    # Which model the agents use: a local llama-server or the Gemini API.
    llm_provider: LLMProviderName = "local"

    # Local model (`make llm-serve`). The context size must match the server's.
    local_llm_base_url: str = "http://localhost:8081/v1"
    local_llm_model: str = "qwen3.5-4b"
    local_llm_context_tokens: int = Field(default=16_384, ge=4_096)
    local_llm_max_output_tokens: int = Field(default=2_048, gt=0)
    local_llm_timeout_s: float = Field(default=180.0, gt=0)
    local_llm_thinking_tokens: int = Field(default=0, ge=0)
    """Thinking allowed per call. 0 turns thinking off."""

    # LLM (Gemini via google-genai). The key is optional so the app can boot
    # without one; LLMClient raises a clear error when it is actually needed.
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-flash-latest"
    llm_timeout_s: float = Field(default=60.0, gt=0)
    llm_max_retries: int = Field(default=3, ge=0, le=10)
    llm_max_output_tokens: int = Field(default=8192, gt=0)
    llm_reasoning_effort: ReasoningEffort | None = None

    # Telemetry backends the MCP servers read from.
    prometheus_url: str = "http://localhost:9090"
    loki_url: str = "http://localhost:3100"

    # Evidence store blobs: any S3-compatible store (SeaweedFS locally).
    s3_endpoint: str = "http://localhost:8333"
    s3_access_key: str = "aii"
    s3_secret_key: SecretStr = SecretStr("aii-secret")
    s3_region: str = "us-east-1"
    evidence_bucket: str = "evidence"

    # Sandbox control plane, used only by the evaluation harness.
    fault_injector_url: str = "http://localhost:8090"

    # Investigation budgets.
    investigation_max_turns: int = Field(default=8, ge=1, le=50)
    investigation_max_tool_calls: int = Field(default=12, ge=1, le=100)
    investigation_max_prompt_tokens: int = Field(default=30_000, ge=1_000)
    investigation_timeout_s: float = Field(default=300.0, gt=0)
    tool_timeout_s: float = Field(default=20.0, gt=0)
    investigation_reasoning_effort: ReasoningEffort | None = "medium"
    finalize_reasoning_effort: ReasoningEffort | None = "low"
    runs_dir: str = "var/runs"


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings, read once."""
    return Settings()
