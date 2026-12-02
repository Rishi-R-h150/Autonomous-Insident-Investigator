"""Calls the real Gemini API through LLMClient and logs the tokens used.

Deselected by default. Run with `make test-llm` after setting GEMINI_API_KEY.
"""

import pytest
from pydantic import BaseModel

from aii_core import configure_logging
from aii_core.config import Settings
from aii_llm import LLMClient

pytestmark = pytest.mark.llm


class Classification(BaseModel):
    category: str
    confidence: float


@pytest.fixture
def client() -> LLMClient:
    settings = Settings()
    if settings.gemini_api_key is None or not settings.gemini_api_key.get_secret_value():
        pytest.skip("GEMINI_API_KEY is not set")
    configure_logging("INFO")
    return LLMClient.from_settings(settings)


async def test_gemini_text_call_logs_tokens(client: LLMClient) -> None:
    response = await client.generate(
        "Reply with exactly one word: pong", agent="smoke-test", max_output_tokens=1024
    )

    assert "pong" in response.text.lower()
    assert response.usage.input_tokens > 0
    assert response.usage.total_tokens > 0
    assert client.ledger.calls == 1
    print(f"\nmodel={response.model} tokens={response.usage}")


async def test_gemini_structured_call(client: LLMClient) -> None:
    result = await client.generate_structured(
        Classification,
        "Classify this log line as one of: timeout, oom, auth, other. "
        "Line: 'ERROR payment_service Connection acquisition timeout after 5000ms'",
        agent="smoke-test",
        max_output_tokens=1024,
    )

    assert result.parsed.category == "timeout"
    assert 0.0 <= result.parsed.confidence <= 1.0
    print(f"\nmodel={result.response.model} tokens={result.response.usage}")
