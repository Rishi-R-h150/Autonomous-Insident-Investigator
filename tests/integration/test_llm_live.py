"""Calls real models through LLMClient and logs the tokens used.

Deselected by default. Run with `make test-llm`. Each test runs against the local model
(needs `make llm-serve`) and Gemini (needs GEMINI_API_KEY), skipping whichever is missing.
"""

import pytest
from pydantic import BaseModel

from aii_core import configure_logging
from aii_core.config import Settings
from aii_core.ids import IdPrefix, new_id
from aii_llm import (
    ConversationItem,
    LLMClient,
    LLMConfigError,
    Message,
    Role,
    ToolResult,
    ToolResults,
    ToolSpec,
)
from aii_schemas import Diagnosis

pytestmark = pytest.mark.llm


class Classification(BaseModel):
    category: str
    confidence: float


@pytest.fixture(params=["local", "gemini"])
async def client(request: pytest.FixtureRequest) -> LLMClient:
    settings = Settings().model_copy(update={"llm_provider": request.param})
    configure_logging("INFO")
    try:
        client = LLMClient.from_settings(settings)
        await client.ensure_ready()
    except LLMConfigError as exc:
        pytest.skip(str(exc))
    return client


async def test_text_call_logs_tokens(client: LLMClient) -> None:
    response = await client.generate(
        "Reply with exactly one word: pong", agent="smoke-test", max_output_tokens=1024
    )

    assert "pong" in response.text.lower()
    assert response.usage.input_tokens > 0
    assert response.usage.total_tokens > 0
    assert client.ledger.calls == 1
    print(f"\nmodel={response.model} tokens={response.usage}")


async def test_structured_call(client: LLMClient) -> None:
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


async def test_tool_turn_round_trips_(client: LLMClient) -> None:
    """Phase 2 risk check: a tool call, our result, then a follow-up turn that uses it."""
    spec = ToolSpec(
        name="get_pool_usage",
        description="Return DB connection pool usage for a service.",
        parameters={
            "type": "object",
            "properties": {"service": {"type": "string"}},
            "required": ["service"],
        },
    )
    messages: list[ConversationItem] = [
        Message(Role.USER, "How many DB connections is the payments service using? Use the tool.")
    ]
    first = await client.generate_turn(messages, tools=[spec], agent="smoke-test")
    assert first.tool_calls, f"expected a tool call, got text: {first.text!r}"
    call = first.tool_calls[0]
    assert call.name == "get_pool_usage"
    messages += [
        first.model_turn,
        ToolResults(
            results=(ToolResult(call=call, content={"in_use": 50, "size": 50, "waiting": 13}),)
        ),
    ]
    second = await client.generate_turn(messages, tools=[spec], agent="smoke-test")
    assert "50" in second.text
    print(f"\nmodel={second.model} tokens={client.ledger.total}")


async def test_accepts_the_diagnosis_schema(client: LLMClient) -> None:
    evd = new_id(IdPrefix.EVIDENCE)
    result = await client.generate_structured(
        Diagnosis,
        f"Incident INC-2026-001. Evidence {evd}: payments DB pool 50/50 in use, 662 connection "
        "acquisition timeouts since 08:39Z, version v1.9.0 deployed at 08:39Z with pool size "
        f"unchanged. Write the diagnosis citing only {evd}.",
        agent="smoke-test",
    )
    assert result.parsed.suspected_service == "payments"
    assert result.parsed.cited_ids() == {evd}
