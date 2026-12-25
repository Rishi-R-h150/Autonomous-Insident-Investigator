"""GeminiProvider tests that never touch the network."""

from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from google import genai
from google.genai import errors, types
from pydantic import BaseModel

from aii_llm import (
    LLMBlockedError,
    LLMOutputError,
    LLMRequest,
    LLMRequestError,
    LLMRetryableError,
    Message,
    Role,
)
from aii_llm.gemini import GeminiProvider
from aii_llm.schema import plain_schema


class Answer(BaseModel):
    value: int


def request(**kwargs: Any) -> LLMRequest:
    return LLMRequest(messages=(Message(role=Role.USER, text="hi"),), **kwargs)


def response(
    *,
    text: str | None = "hello",
    finish: types.FinishReason | None = types.FinishReason.STOP,
    block: types.BlockedReason | None = None,
    thought: str | None = None,
) -> types.GenerateContentResponse:
    parts = []
    if thought is not None:
        parts.append(types.Part(text=thought, thought=True))
    if text is not None:
        parts.append(types.Part(text=text))
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(content=types.Content(role="model", parts=parts), finish_reason=finish)
        ],
        prompt_feedback=(
            types.GenerateContentResponsePromptFeedback(block_reason=block) if block else None
        ),
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=12,
            candidates_token_count=3,
            thoughts_token_count=7,
            cached_content_token_count=4,
            total_token_count=22,
        ),
        model_version="gemini-test-001",
    )


class FakeModels:
    def __init__(self, outcome: types.GenerateContentResponse | Exception) -> None:
        self.outcome = outcome
        self.calls: list[dict[str, Any]] = []

    async def generate_content(self, **kwargs: Any) -> types.GenerateContentResponse:
        self.calls.append(kwargs)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def provider_with(
    outcome: types.GenerateContentResponse | Exception,
) -> tuple[GeminiProvider, FakeModels]:
    models = FakeModels(outcome)
    client = cast(genai.Client, SimpleNamespace(aio=SimpleNamespace(models=models)))
    return GeminiProvider(api_key="", model="gemini-test", client=client), models


def test_build_config_maps_neutral_options() -> None:
    provider, _ = provider_with(response())
    config = provider.build_config(
        request(
            system="sys",
            response_schema=Answer,
            max_output_tokens=256,
            temperature=0.2,
            reasoning_effort="low",
            cached_content="cachedContents/abc",
        )
    )
    assert config.system_instruction == "sys"
    assert config.response_mime_type == "application/json"
    assert config.response_json_schema == plain_schema(Answer.model_json_schema())
    assert config.max_output_tokens == 256
    assert config.thinking_config is not None
    assert config.thinking_config.thinking_level == types.ThinkingLevel.LOW
    assert config.cached_content == "cachedContents/abc"


def test_build_config_leaves_unset_options_to_the_model() -> None:
    provider, _ = provider_with(response())
    config = provider.build_config(request())
    assert config.response_mime_type is None
    assert config.thinking_config is None
    assert config.safety_settings is None


async def test_generate_returns_text_and_usage_without_thoughts() -> None:
    provider, models = provider_with(response(thought="secret reasoning"))

    result = await provider.generate(request())

    assert result.text == "hello"
    assert result.model == "gemini-test-001"
    assert result.usage.input_tokens == 12
    assert result.usage.thinking_tokens == 7
    assert result.usage.cached_tokens == 4
    assert result.usage.total_tokens == 22
    assert result.finish_reason == "STOP"
    assert models.calls[0]["model"] == "gemini-test"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (response(block=types.BlockedReason.SAFETY), LLMBlockedError),
        (response(finish=types.FinishReason.SAFETY), LLMBlockedError),
        (response(finish=types.FinishReason.MAX_TOKENS), LLMOutputError),
        (response(text="  "), LLMOutputError),
        (response(text=None), LLMOutputError),
    ],
)
async def test_bad_responses_raise_neutral_errors(
    raw: types.GenerateContentResponse, expected: type[Exception]
) -> None:
    provider, _ = provider_with(raw)
    with pytest.raises(expected):
        await provider.generate(request())


def _api_error(cls: type[errors.APIError], code: int) -> errors.APIError:
    return cls(code, {"error": {"code": code, "message": "boom", "status": "X"}})


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (_api_error(errors.ClientError, 429), LLMRetryableError),
        (_api_error(errors.ClientError, 408), LLMRetryableError),
        (_api_error(errors.ServerError, 503), LLMRetryableError),
        (_api_error(errors.ClientError, 400), LLMRequestError),
        (_api_error(errors.ClientError, 403), LLMRequestError),
        (httpx.ReadTimeout("slow"), LLMRetryableError),
        (httpx.ConnectError("down"), LLMRetryableError),
    ],
)
async def test_sdk_errors_map_to_neutral_errors(exc: Exception, expected: type[Exception]) -> None:
    provider, _ = provider_with(exc)
    with pytest.raises(expected):
        await provider.generate(request())
