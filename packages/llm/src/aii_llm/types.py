"""Provider-neutral request and response types, including tool calling."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel

ReasoningEffort = Literal["minimal", "low", "medium", "high"]
ToolMode = Literal["auto", "none"]


class Role(StrEnum):
    USER = "user"
    MODEL = "model"


@dataclass(frozen=True, slots=True)
class Message:
    """A plain text turn."""

    role: Role
    text: str


@dataclass(frozen=True, slots=True, eq=False)
class ToolSpec:
    """A tool the model may call. ``parameters`` is a JSON schema for the arguments."""

    name: str
    description: str
    parameters: Mapping[str, Any]


@dataclass(frozen=True, slots=True, eq=False)
class ToolCall:
    """A tool call the model asked for.

    ``id`` is always set (generated when the provider gives none). ``provider_id`` is
    the provider's own call ID, echoed back with the result when it exists.
    """

    id: str
    name: str
    args: dict[str, Any] = field(default_factory=dict)
    provider_id: str | None = None


@dataclass(frozen=True, slots=True, eq=False)
class ToolResult:
    call: ToolCall
    content: dict[str, Any]


@dataclass(frozen=True, slots=True, eq=False)
class ToolResults:
    """The results of every tool call from one model turn, sent back together."""

    results: tuple[ToolResult, ...]


@dataclass(frozen=True, slots=True, eq=False)
class ModelTurn:
    """A model turn to replay in the next request.

    ``raw`` holds the provider's own message object (for Gemini, a ``Content`` with
    thought signatures). Providers replay it unchanged when present.
    """

    text: str
    tool_calls: tuple[ToolCall, ...] = ()
    raw: Any = None


ConversationItem = Message | ModelTurn | ToolResults


@dataclass(frozen=True, slots=True)
class LLMRequest:
    """One model call. Providers translate this into their own API shape."""

    messages: tuple[ConversationItem, ...]
    system: str | None = None
    response_schema: type[BaseModel] | None = None
    max_output_tokens: int | None = None
    temperature: float | None = None
    reasoning_effort: ReasoningEffort | None = None
    cached_content: str | None = None
    """Name of a provider-side context cache to reuse, if any."""
    tools: tuple[ToolSpec, ...] = ()
    tool_mode: ToolMode = "auto"


@dataclass(frozen=True, slots=True)
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            thinking_tokens=self.thinking_tokens + other.thinking_tokens,
            cached_tokens=self.cached_tokens + other.cached_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
        )


@dataclass(frozen=True, slots=True)
class LLMResponse:
    text: str
    model: str
    usage: TokenUsage
    finish_reason: str | None = None
    latency_ms: float = 0.0
    attempts: int = 1
    tool_calls: tuple[ToolCall, ...] = ()
    raw_turn: Any = field(default=None, repr=False)
    """The provider's message object for this turn, kept for exact replay."""

    @property
    def model_turn(self) -> ModelTurn:
        """This response as a turn to append to the conversation."""
        return ModelTurn(text=self.text, tool_calls=self.tool_calls, raw=self.raw_turn)


@dataclass(frozen=True, slots=True)
class StructuredResponse[T: BaseModel]:
    parsed: T
    response: LLMResponse = field(repr=False)
