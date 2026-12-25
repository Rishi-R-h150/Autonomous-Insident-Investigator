"""Tool calling in LLMClient and the Gemini mapping, without the network."""

from typing import Any

from google.genai import types
from pydantic import BaseModel

from aii_llm import (
    LLMClient,
    LLMRequest,
    Message,
    ModelTurn,
    Role,
    ToolCall,
    ToolResult,
    ToolResults,
    ToolSpec,
)
from aii_llm.fake import FakeProvider, tool_call
from aii_llm.gemini import GeminiProvider, to_contents
from aii_llm.schema import plain_schema

SPEC = ToolSpec(
    name="get_error_logs",
    description="Error logs for a service.",
    parameters={
        "type": "object",
        "title": "args",
        "properties": {"service": {"type": "string", "title": "Service"}},
        "required": ["service"],
        "additionalProperties": False,
    },
)


def provider() -> GeminiProvider:
    return GeminiProvider(api_key="test-key-not-real", model="gemini-test")


def test_config_declares_tools_and_disables_automatic_calls() -> None:
    config = provider().build_config(
        LLMRequest(messages=(Message(Role.USER, "hi"),), tools=(SPEC,), tool_mode="auto")
    )
    assert config.tools
    declaration = config.tools[0].function_declarations[0]  # type: ignore[index]
    assert declaration.name == "get_error_logs"
    assert declaration.parameters_json_schema == {
        "type": "object",
        "properties": {"service": {"type": "string"}},
        "required": ["service"],
    }
    assert config.automatic_function_calling is not None
    assert config.automatic_function_calling.disable is True
    assert config.tool_config is not None
    assert config.tool_config.function_calling_config is not None
    assert config.tool_config.function_calling_config.mode == types.FunctionCallingConfigMode.AUTO

    none_mode = provider().build_config(
        LLMRequest(messages=(Message(Role.USER, "hi"),), tools=(SPEC,), tool_mode="none")
    )
    assert none_mode.tool_config.function_calling_config.mode == (  # type: ignore[union-attr]
        types.FunctionCallingConfigMode.NONE
    )


def test_plain_schema_inlines_refs_and_keeps_field_names() -> None:
    class Inner(BaseModel):
        title: str
        default: int = 3

    class Outer(BaseModel):
        inner: Inner
        items: list[Inner]

    schema = plain_schema(Outer.model_json_schema())
    assert "$defs" not in schema
    inner = schema["properties"]["inner"]
    assert set(inner["properties"]) == {"title", "default"}  # field names survive
    assert "title" not in inner
    assert "default" not in inner["properties"]["default"]
    assert schema["properties"]["items"]["items"]["properties"]["title"] == {"type": "string"}


def test_to_contents_replays_raw_turns_and_builds_function_responses() -> None:
    raw = types.Content(
        role="model",
        parts=[
            types.Part(
                function_call=types.FunctionCall(id="c1", name="get_error_logs", args={}),
                thought_signature=b"sig",
            )
        ],
    )
    call = ToolCall(id="c1", name="get_error_logs", args={}, provider_id="c1")
    contents = to_contents(
        (
            Message(Role.USER, "investigate"),
            ModelTurn(text="", tool_calls=(call,), raw=raw),
            ToolResults(results=(ToolResult(call=call, content={"evidence_id": "evd_x"}),)),
        )
    )
    assert contents[1] is raw  # replayed byte for byte, signature included
    response = contents[2].parts[0].function_response  # type: ignore[index]
    assert response is not None
    assert (response.id, response.name, response.response) == (
        "c1",
        "get_error_logs",
        {"evidence_id": "evd_x"},
    )


def test_to_contents_rebuilds_a_turn_without_raw() -> None:
    call = ToolCall(id="local", name="t", args={"a": 1}, provider_id=None)
    content = to_contents((ModelTurn(text="checking", tool_calls=(call,)),))[0]
    assert content.role == "model"
    assert content.parts[0].text == "checking"  # type: ignore[index]
    assert content.parts[1].function_call.args == {"a": 1}  # type: ignore[index,union-attr]


def test_to_response_parses_parallel_calls_without_text() -> None:
    raw = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(id="a", name="x", args={"q": 1})
                        ),
                        types.Part(function_call=types.FunctionCall(name="y", args={})),
                    ],
                ),
                finish_reason=types.FinishReason.STOP,
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=100, candidates_token_count=10, total_token_count=110
        ),
    )
    response = provider().to_response(raw)
    assert response.text == ""
    assert [c.name for c in response.tool_calls] == ["x", "y"]
    assert response.tool_calls[0].provider_id == "a"
    assert response.tool_calls[1].provider_id is None
    assert response.tool_calls[1].id.startswith("call_")
    assert response.model_turn.raw is raw.candidates[0].content  # type: ignore[index]


async def test_generate_turn_passes_tools_and_returns_calls() -> None:
    fake = FakeProvider([[tool_call("get_error_logs", {"service": "payments"})], "done"])
    client = LLMClient(fake)

    first = await client.generate_turn([Message(Role.USER, "go")], tools=[SPEC], agent="inv")
    assert first.tool_calls[0].args == {"service": "payments"}
    assert fake.requests[0].tools == (SPEC,)
    assert fake.requests[0].tool_mode == "auto"

    results = ToolResults(results=(ToolResult(call=first.tool_calls[0], content={"ok": True}),))
    second = await client.generate_turn(
        [Message(Role.USER, "go"), first.model_turn, results], tools=[SPEC]
    )
    assert second.text == "done"
    assert len(fake.requests[1].messages) == 3
    assert client.ledger.by_agent()["inv"].total_tokens == 15


async def test_fake_provider_callables_see_the_request() -> None:
    seen: list[Any] = []

    def reply(request: LLMRequest) -> str:
        seen.append(request.system)
        return "ok"

    client = LLMClient(FakeProvider([reply]))
    await client.generate("hi", system="be brief")
    assert seen == ["be brief"]
