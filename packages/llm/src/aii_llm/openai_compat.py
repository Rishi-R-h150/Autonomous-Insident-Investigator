"""Provider for a local model behind an OpenAI-compatible server (llama.cpp's ``llama-server``).

Local-model notes:
- Tool calls and JSON answers are constrained by the server, so they always parse. The
  schema is also written into the system prompt, because the constraint only limits which
  tokens are allowed: the model never sees the schema itself.
- Turns are replayed from the raw message the server returned. The prompt then grows only at
  its end, which lets the server reuse its prefix cache instead of reading everything again.
- Thinking is off unless ``thinking_tokens`` is set. ``chat_template_kwargs`` and
  ``thinking_budget_tokens`` are llama.cpp extensions to the OpenAI API.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Final

import httpx

from aii_llm.errors import (
    LLMConfigError,
    LLMContextError,
    LLMOutputError,
    LLMRequestError,
    LLMRetryableError,
)
from aii_llm.schema import plain_schema
from aii_llm.types import (
    LLMRequest,
    LLMResponse,
    Message,
    ModelTurn,
    Role,
    TokenUsage,
    ToolCall,
    ToolResults,
)

_RETRYABLE_STATUS: Final = frozenset({408, 429})
_CONNECT_TIMEOUT_S: Final = 5.0


def _system_text(request: LLMRequest) -> str:
    parts = [request.system] if request.system else []
    if request.response_schema is not None:
        schema = json.dumps(plain_schema(request.response_schema.model_json_schema()))
        parts.append(f"Reply with one JSON object that matches this JSON schema:\n{schema}")
    return "\n\n".join(parts)


def _assistant_message(turn: ModelTurn) -> dict[str, Any]:
    if isinstance(turn.raw, dict):
        return turn.raw  # exact replay keeps the server's prefix cache valid
    message: dict[str, Any] = {"role": "assistant", "content": turn.text}
    if turn.tool_calls:
        message["tool_calls"] = [
            {
                "id": call.provider_id or call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": json.dumps(call.args)},
            }
            for call in turn.tool_calls
        ]
    return message


def to_messages(request: LLMRequest) -> list[dict[str, Any]]:
    """Translate a provider-neutral conversation into chat-completions messages."""
    messages: list[dict[str, Any]] = []
    if system := _system_text(request):
        messages.append({"role": "system", "content": system})
    for item in request.messages:
        if isinstance(item, Message):
            role = "assistant" if item.role is Role.MODEL else "user"
            messages.append({"role": role, "content": item.text})
        elif isinstance(item, ModelTurn):
            messages.append(_assistant_message(item))
        elif isinstance(item, ToolResults):
            messages.extend(
                {
                    "role": "tool",
                    "tool_call_id": result.call.provider_id or result.call.id,
                    "content": json.dumps(result.content, ensure_ascii=False),
                }
                for result in item.results
            )
    return messages


def _tool_call(raw: dict[str, Any]) -> ToolCall:
    function = raw.get("function") or {}
    name, arguments = function.get("name") or "", function.get("arguments") or "{}"
    try:
        args = json.loads(arguments)
    except ValueError as exc:
        raise LLMOutputError(f"tool call {name!r} has invalid JSON", raw_text=arguments) from exc
    if not isinstance(args, dict):
        raise LLMOutputError(f"tool call {name!r} arguments are not an object", raw_text=arguments)
    provider_id = raw.get("id") or None
    return ToolCall(
        id=provider_id or f"call_{uuid.uuid4().hex[:10]}",
        name=name,
        args=args,
        provider_id=provider_id,
    )


def _raise_for_status(response: httpx.Response) -> None:
    if response.is_success:
        return
    try:
        error = response.json().get("error")
    except (ValueError, AttributeError):
        error = None
    details: dict[str, Any] = error if isinstance(error, dict) else {}
    message = details.get("message") or response.text[:300]
    status = response.status_code
    if details.get("type") == "exceed_context_size_error":
        raise LLMContextError(f"prompt does not fit the local model's context: {message}")
    if status in _RETRYABLE_STATUS or status >= 500:  # 503 while the model is still loading
        raise LLMRetryableError(f"local model server error {status}: {message}")
    raise LLMRequestError(f"local model server rejected the request ({status}): {message}")


class OpenAICompatProvider:
    """Makes a single chat-completions call and maps failures to ``aii_llm.errors``."""

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        timeout_s: float = 180.0,
        thinking_tokens: int = 0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._timeout_s = timeout_s
        self._thinking_tokens = thinking_tokens
        self._transport = transport

    @property
    def name(self) -> str:
        return "local"

    @property
    def model(self) -> str:
        return self._model

    def _client(self) -> httpx.AsyncClient:
        # One client per call: connecting to localhost is cheap, and nothing needs closing.
        # trust_env=False keeps a system proxy from capturing local traffic.
        return httpx.AsyncClient(
            timeout=httpx.Timeout(self._timeout_s, connect=_CONNECT_TIMEOUT_S),
            transport=self._transport,
            trust_env=False,
        )

    async def ensure_ready(self) -> None:
        """Raise ``LLMConfigError`` unless the server is up and serves the configured model."""
        try:
            async with self._client() as client:
                response = await client.get(f"{self._base_url}/models")
            response.raise_for_status()
            served = [str(entry["id"]) for entry in response.json()["data"]]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise LLMConfigError(
                f"no local model server at {self._base_url} ({type(exc).__name__}); "
                "start it with `make llm-serve`"
            ) from exc
        if self._model not in served:
            raise LLMConfigError(
                f"the server at {self._base_url} serves {', '.join(served) or 'no model'}, "
                f"not {self._model!r}; check LOCAL_LLM_MODEL"
            )

    def build_body(self, request: LLMRequest) -> dict[str, Any]:
        """Translate a provider-neutral request into a chat-completions body."""
        think = self._thinking_tokens > 0 and request.reasoning_effort != "minimal"
        body: dict[str, Any] = {
            "model": self._model,
            "messages": to_messages(request),
            "temperature": 0.0 if request.temperature is None else request.temperature,
            "chat_template_kwargs": {"enable_thinking": think},
        }
        if think:
            body["thinking_budget_tokens"] = self._thinking_tokens
        if request.max_output_tokens is not None:
            body["max_tokens"] = request.max_output_tokens
        if request.response_schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": request.response_schema.__name__,
                    "schema": plain_schema(request.response_schema.model_json_schema()),
                    "strict": True,
                },
            }
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": spec.name,
                        "description": spec.description,
                        "parameters": plain_schema(spec.parameters),
                    },
                }
                for spec in request.tools
            ]
            body["tool_choice"] = request.tool_mode
        return body

    async def generate(self, request: LLMRequest) -> LLMResponse:
        started = time.perf_counter()
        try:
            async with self._client() as client:
                response = await client.post(
                    f"{self._base_url}/chat/completions", json=self.build_body(request)
                )
        except httpx.ReadTimeout as exc:
            # Not retried: the same prompt on the same machine would just time out again.
            raise LLMRequestError(
                f"local model gave no answer within {self._timeout_s:g}s; "
                "raise LOCAL_LLM_TIMEOUT_S or shorten the prompt"
            ) from exc
        except httpx.TransportError as exc:
            raise LLMRetryableError(
                f"cannot reach the local model server at {self._base_url} ({exc!r}); "
                "start it with `make llm-serve`"
            ) from exc
        _raise_for_status(response)
        try:
            raw = response.json()
        except ValueError as exc:
            raise LLMOutputError(
                "local model server did not return JSON", raw_text=response.text[:300]
            ) from exc
        return self.to_response(raw, latency_ms=(time.perf_counter() - started) * 1000)

    def to_response(self, raw: dict[str, Any], *, latency_ms: float = 0.0) -> LLMResponse:
        """Validate a raw chat completion and convert it to ``LLMResponse``."""
        choices = raw.get("choices") or [{}]
        message: dict[str, Any] = choices[0].get("message") or {}
        finish = choices[0].get("finish_reason")
        text = message.get("content") or ""
        if finish == "length":
            raise LLMOutputError("response truncated at max_output_tokens", raw_text=text)
        tool_calls = tuple(_tool_call(call) for call in message.get("tool_calls") or [])
        if not text.strip() and not tool_calls:
            raise LLMOutputError(f"empty response (finish_reason={finish})")

        usage = raw.get("usage") or {}
        prompt_details = usage.get("prompt_tokens_details") or {}
        return LLMResponse(
            text=text,
            model=raw.get("model") or self._model,
            usage=TokenUsage(
                input_tokens=usage.get("prompt_tokens") or 0,
                # llama-server counts thinking inside completion_tokens and doesn't split it out.
                output_tokens=usage.get("completion_tokens") or 0,
                cached_tokens=prompt_details.get("cached_tokens") or 0,
                total_tokens=usage.get("total_tokens") or 0,
            ),
            finish_reason=finish,
            latency_ms=latency_ms,
            tool_calls=tool_calls,
            raw_turn=message,
        )
