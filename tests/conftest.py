from __future__ import annotations

import os

import pytest

# Sandbox services must not try to export telemetry during tests.
os.environ.setdefault("OTEL_SDK_DISABLED", "true")

from aii_core.config import Settings


@pytest.fixture
def settings() -> Settings:
    """Settings that ignore the developer's .env file and process env for LLM keys."""
    return Settings(_env_file=None, app_env="test", gemini_api_key=None)  # type: ignore[call-arg]
