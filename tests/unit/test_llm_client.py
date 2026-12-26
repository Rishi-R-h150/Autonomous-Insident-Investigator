import pytest
from pydantic import BaseModel

from aii_core.config import Settings
from aii_llm import (
    LLMClient,
    LLMConfigError,
    LLMOutputError,
    LLMRequestError,
    LLMRetryableError,
    Message,
    Role,
)
from aii_llm.fake import FakeProvider


class Verdict(BaseModel):
    root_cause: str
    confidence: float


def make_client(provider: FakeProvider, max_retries: int = 2) -> LLMClient:
    return LLMClient(provider, max_retries=max_retries, retry_initial_wait_s=0, retry_max_wait_s=0)


async def test_generate_returns_text_and_records_tokens() -> None:
    provider = FakeProvider(["hello"])
    client = make_client(provider)

    response = await client.generate("ping", agent="metrics", system="be brief")

    assert response.text == "hello"
    assert response.attempts == 1
    assert client.ledger.calls == 1
    assert client.ledger.total.total_tokens == 15
    assert client.ledger.by_agent()["metrics"].input_tokens == 10
    request = provider.requests[0]
    assert request.system == "be brief"
    assert request.messages == (Message(role=Role.USER, text="ping"),)


async def test_retryable_errors_are_retried_then_succeed() -> None:
    provider = FakeProvider([LLMRetryableError("429"), LLMRetryableError("503"), "ok"])
    client = make_client(provider, max_retries=2)

    response = await client.generate("ping")

    assert response.text == "ok"
    assert response.attempts == 3
    assert len(provider.requests) == 3
    assert client.ledger.calls == 1  # only the successful call is billed


async def test_retries_stop_at_the_limit() -> None:
    provider = FakeProvider([LLMRetryableError("503")] * 3)
    client = make_client(provider, max_retries=2)

    with pytest.raises(LLMRetryableError):
        await client.generate("ping")
    assert len(provider.requests) == 3
    assert client.ledger.calls == 0


async def test_non_retryable_errors_fail_fast() -> None:
    provider = FakeProvider([LLMRequestError("400 bad request"), "never used"])
    client = make_client(provider)

    with pytest.raises(LLMRequestError):
        await client.generate("ping")
    assert len(provider.requests) == 1


async def test_structured_output_is_validated() -> None:
    provider = FakeProvider(['{"root_cause": "pool exhaustion", "confidence": 0.9}'])
    client = make_client(provider)

    result = await client.generate_structured(Verdict, "diagnose", agent="hypothesis")

    assert result.parsed == Verdict(root_cause="pool exhaustion", confidence=0.9)
    assert provider.requests[0].response_schema is Verdict


async def test_structured_output_mismatch_raises_with_raw_text() -> None:
    provider = FakeProvider(['{"root_cause": "pool exhaustion"}'])
    client = make_client(provider)

    with pytest.raises(LLMOutputError) as info:
        await client.generate_structured(Verdict, "diagnose")
    assert "pool exhaustion" in info.value.raw_text


async def test_defaults_apply_when_not_overridden() -> None:
    provider = FakeProvider(["a", "b"])
    client = LLMClient(provider, default_max_output_tokens=512, default_reasoning_effort="low")

    await client.generate("x")
    await client.generate("y", max_output_tokens=64, reasoning_effort="high")

    assert provider.requests[0].max_output_tokens == 512
    assert provider.requests[0].reasoning_effort == "low"
    assert provider.requests[1].max_output_tokens == 64
    assert provider.requests[1].reasoning_effort == "high"


async def test_empty_prompt_is_rejected() -> None:
    client = make_client(FakeProvider([]))
    with pytest.raises(ValueError, match="at least one message"):
        await client.generate([])


def test_from_settings_requires_an_api_key_for_gemini(settings: Settings) -> None:
    gemini = settings.model_copy(update={"llm_provider": "gemini"})
    with pytest.raises(LLMConfigError, match="GEMINI_API_KEY"):
        LLMClient.from_settings(gemini)
