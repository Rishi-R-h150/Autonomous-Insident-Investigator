"""OpenAICompatProvider tests against a fake HTTP server. Replies copy real llama-server ones."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from aii_agents.budget import InvestigationBudget
from aii_core.config import Settings
from aii_llm import (
    LLMClient,
    LLMConfigError,
    LLMContextError,
    LLMOutputError,
    LLMRequest,
    LLMRequestError,
    LLMRetryableError,
    Message,
    ModelTurn,
    Role,
    ToolCall,
    ToolResult,
    ToolResults,
    ToolSpec,
)
from aii_llm.openai_compat import OpenAICompatProvider, to_messages
from aii_llm.schema import plain_schema

POOL_TOOL = ToolSpec(
    name="get_pool",
    description="DB pool usage",
    parameters={
        "type": "object",
        "title": "Args",
        "properties": {"service": {"type": "string"}},
        "required": ["service"],
    },
)
TOOL_CALL = {
    "type": "function",
    "function": {"name": "get_pool", "arguments": '{"service":"payments"}'},
    "id": "UEbGPRu0",
}


class Answer(BaseModel):
    value: int


def request(**kwargs: Any) -> LLMRequest:
    return LLMRequest(messages=(Message(role=Role.USER, text="hi"),), **kwargs)


def completion(
    content: str | None = "hello", *, finish: str = "stop", **message: Any
) -> dict[str, Any]:
    return {
        "choices": [
            {
                "index": 0,
                "finish_reason": finish,
                "message": {"role": "assistant", "content": content, **message},
            }
        ],
        "usage": {
            "completion_tokens": 52,
            "prompt_tokens": 281,
            "total_tokens": 333,
            "prompt_tokens_details": {"cached_tokens": 200},
        },
        "model": "qwen3.5-4b",
    }


def provider_with(
    reply: httpx.Response | Exception | Callable[[httpx.Request], httpx.Response], **kwargs: Any
) -> OpenAICompatProvider:
    def handler(req: httpx.Request) -> httpx.Response:
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, httpx.Response) else reply(req)

    return OpenAICompatProvider(
        base_url="http://model.test/v1/",
        model="qwen3.5-4b",
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


async def test_generate_posts_the_request_and_reads_the_reply() -> None:
    seen: list[httpx.Request] = []

    def reply(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json=completion())

    result = await provider_with(reply).generate(request(system="sys", max_output_tokens=64))

    assert str(seen[0].url) == "http://model.test/v1/chat/completions"
    body = json.loads(seen[0].content)
    assert body["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
    ]
    assert body["max_tokens"] == 64
    assert body["temperature"] == 0.0
    assert result.text == "hello"
    assert result.finish_reason == "stop"
    assert result.usage.input_tokens == 281
    assert result.usage.output_tokens == 52
    assert result.usage.cached_tokens == 200
    assert result.usage.total_tokens == 333


async def test_tool_calls_are_parsed_and_replayed_unchanged() -> None:
    second = {**TOOL_CALL, "id": "Vx7goW", "function": {"name": "get_pool", "arguments": "{}"}}
    raw = completion("", finish="tool_calls", tool_calls=[TOOL_CALL, second])
    result = await provider_with(httpx.Response(200, json=raw)).generate(
        request(tools=(POOL_TOOL,))
    )

    first, other = result.tool_calls
    assert (first.id, first.name, first.args) == ("UEbGPRu0", "get_pool", {"service": "payments"})
    assert other.args == {}

    replay = LLMRequest(
        messages=(
            Message(Role.USER, "hi"),
            result.model_turn,
            ToolResults(results=(ToolResult(call=first, content={"in_use": 5}),)),
        )
    )
    messages = to_messages(replay)
    assert messages[1] == raw["choices"][0]["message"]
    assert messages[2] == {"role": "tool", "tool_call_id": "UEbGPRu0", "content": '{"in_use": 5}'}


def test_a_turn_without_a_raw_message_is_rebuilt() -> None:
    call = ToolCall(id="call_1", name="get_pool", args={"service": "orders"})
    [message] = to_messages(LLMRequest(messages=(ModelTurn(text="ok", tool_calls=(call,)),)))
    assert message["role"] == "assistant"
    assert message["tool_calls"][0]["id"] == "call_1"
    assert json.loads(message["tool_calls"][0]["function"]["arguments"]) == {"service": "orders"}


def test_schema_is_enforced_and_shown_to_the_model() -> None:
    body = provider_with(httpx.Response(200)).build_body(
        request(system="sys", response_schema=Answer)
    )
    schema = plain_schema(Answer.model_json_schema())
    assert body["response_format"]["json_schema"]["schema"] == schema
    assert body["messages"][0]["content"].startswith("sys\n\n")
    assert json.dumps(schema) in body["messages"][0]["content"]


def test_tools_use_the_plain_schema_and_tool_mode() -> None:
    body = provider_with(httpx.Response(200)).build_body(
        request(tools=(POOL_TOOL,), tool_mode="none")
    )
    assert "title" not in body["tools"][0]["function"]["parameters"]
    assert body["tool_choice"] == "none"


@pytest.mark.parametrize(
    ("thinking_tokens", "effort", "enabled"),
    [(0, "medium", False), (256, "medium", True), (256, None, True), (256, "minimal", False)],
)
def test_thinking_is_off_unless_budgeted(thinking_tokens: int, effort: Any, enabled: bool) -> None:
    provider = provider_with(httpx.Response(200), thinking_tokens=thinking_tokens)
    body = provider.build_body(request(reasoning_effort=effort))
    assert body["chat_template_kwargs"] == {"enable_thinking": enabled}
    assert body.get("thinking_budget_tokens") == (thinking_tokens if enabled else None)


def _error(status: int, kind: str = "server_error") -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": status, "message": "boom", "type": kind}})


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (_error(400, "exceed_context_size_error"), LLMContextError),
        (_error(400, "invalid_request_error"), LLMRequestError),
        (_error(503, "unavailable_error"), LLMRetryableError),
        (_error(429), LLMRetryableError),
        (httpx.Response(502, text="bad gateway"), LLMRetryableError),
        (httpx.ConnectError("refused"), LLMRetryableError),
        (httpx.ReadTimeout("slow"), LLMRequestError),
        (httpx.Response(200, text="not json"), LLMOutputError),
        (httpx.Response(200, json=completion("half", finish="length")), LLMOutputError),
        (httpx.Response(200, json=completion("  ")), LLMOutputError),
        (httpx.Response(200, json=completion(None, reasoning_content="hmm")), LLMOutputError),
        (httpx.Response(200, json={"choices": []}), LLMOutputError),
        (
            httpx.Response(
                200,
                json=completion(tool_calls=[{"function": {"name": "x", "arguments": "{oops"}}]),
            ),
            LLMOutputError,
        ),
    ],
)
async def test_failures_map_to_neutral_errors(reply: Any, expected: type[Exception]) -> None:
    with pytest.raises(expected) as info:
        await provider_with(reply).generate(request())
    assert info.type is expected


async def test_ensure_ready_checks_the_server_and_the_model() -> None:
    def models(*ids: str) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"id": i} for i in ids]})

    await provider_with(models("qwen3.5-4b")).ensure_ready()
    with pytest.raises(LLMConfigError, match="LOCAL_LLM_MODEL"):
        await provider_with(models("qwen3.5-9b")).ensure_ready()
    with pytest.raises(LLMConfigError, match="make llm-serve"):
        await provider_with(httpx.ConnectError("refused")).ensure_ready()


def test_from_settings_builds_the_local_provider_without_a_key(settings: Settings) -> None:
    client = LLMClient.from_settings(settings)
    assert client.provider.name == "local"
    assert client.provider.model == "qwen3.5-4b"


def test_the_prompt_budget_leaves_room_for_the_answer(settings: Settings) -> None:
    assert InvestigationBudget.from_settings(settings).max_prompt_tokens == 16_384 - 2_048
    gemini = settings.model_copy(update={"llm_provider": "gemini"})
    assert InvestigationBudget.from_settings(gemini).max_prompt_tokens == 30_000
