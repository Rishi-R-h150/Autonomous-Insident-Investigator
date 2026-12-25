"""Gemini provider built on the Google Gen AI SDK (``google-genai``).

This is the only module that imports the SDK. Everything else talks to
``LLMProvider`` so the model can be swapped later.

Tool calling notes:
- Automatic function calling is off: the caller runs every tool itself.
- Model turns are replayed from the raw ``Content`` Gemini returned, which keeps
  the ``thought_signature``s Gemini requires on the next request.
"""

from __future__ import annotations

import time
import uuid
from typing import Final

import httpx
from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from aii_llm.errors import (
    LLMBlockedError,
    LLMConfigError,
    LLMOutputError,
    LLMRequestError,
    LLMRetryableError,
)
from aii_llm.schema import plain_schema
from aii_llm.types import (
    ConversationItem,
    LLMRequest,
    LLMResponse,
    Message,
    ModelTurn,
    ReasoningEffort,
    TokenUsage,
    ToolCall,
    ToolResults,
)

_RETRYABLE_STATUS: Final = frozenset({408, 429})

_EFFORT_TO_LEVEL: Final[dict[ReasoningEffort, types.ThinkingLevel]] = {
    "minimal": types.ThinkingLevel.MINIMAL,
    "low": types.ThinkingLevel.LOW,
    "medium": types.ThinkingLevel.MEDIUM,
    "high": types.ThinkingLevel.HIGH,
}

_BLOCKED_FINISH: Final = frozenset(
    {
        types.FinishReason.SAFETY,
        types.FinishReason.PROHIBITED_CONTENT,
        types.FinishReason.BLOCKLIST,
        types.FinishReason.SPII,
        types.FinishReason.RECITATION,
    }
)

_SAFETY_CATEGORIES: Final = (
    types.HarmCategory.HARM_CATEGORY_HARASSMENT,
    types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
    types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
    types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
)


def to_contents(messages: tuple[ConversationItem, ...]) -> list[types.Content]:
    """Translate a provider-neutral conversation into Gemini ``Content``s."""
    contents: list[types.Content] = []
    for item in messages:
        if isinstance(item, Message):
            contents.append(types.Content(role=item.role.value, parts=[types.Part(text=item.text)]))
        elif isinstance(item, ModelTurn):
            if isinstance(item.raw, types.Content):
                contents.append(item.raw)  # exact replay keeps thought signatures
                continue
            parts: list[types.Part] = [types.Part(text=item.text)] if item.text else []
            parts.extend(
                types.Part(
                    function_call=types.FunctionCall(
                        id=call.provider_id, name=call.name, args=call.args
                    )
                )
                for call in item.tool_calls
            )
            contents.append(types.Content(role="model", parts=parts))
        elif isinstance(item, ToolResults):
            contents.append(
                types.Content(
                    role="user",
                    parts=[
                        types.Part(
                            function_response=types.FunctionResponse(
                                id=result.call.provider_id,
                                name=result.call.name,
                                response=result.content,
                            )
                        )
                        for result in item.results
                    ],
                )
            )
    return contents


class GeminiProvider:
    """Makes a single Gemini call and maps SDK errors to ``aii_llm.errors``."""

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        timeout_s: float = 60.0,
        safety_threshold: types.HarmBlockThreshold | None = None,
        client: genai.Client | None = None,
    ) -> None:
        if not api_key and client is None:
            raise LLMConfigError("GEMINI_API_KEY is not set")
        self._model = model
        self._safety_threshold = safety_threshold
        # Retries belong to LLMClient, so the SDK makes exactly one attempt.
        self._client = client or genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=int(timeout_s * 1000),
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )

    @property
    def name(self) -> str:
        return "gemini"

    @property
    def model(self) -> str:
        return self._model

    def build_config(self, request: LLMRequest) -> types.GenerateContentConfig:
        """Translate a provider-neutral request into a Gemini config."""
        config = types.GenerateContentConfig(
            system_instruction=request.system,
            max_output_tokens=request.max_output_tokens,
            temperature=request.temperature,
            cached_content=request.cached_content,
        )
        if request.response_schema is not None:
            config.response_mime_type = "application/json"
            config.response_json_schema = plain_schema(request.response_schema.model_json_schema())
        if request.tools:
            config.tools = [
                types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration(
                            name=spec.name,
                            description=spec.description,
                            parameters_json_schema=plain_schema(spec.parameters),
                        )
                        for spec in request.tools
                    ]
                )
            ]
            config.automatic_function_calling = types.AutomaticFunctionCallingConfig(disable=True)
            config.tool_config = types.ToolConfig(
                function_calling_config=types.FunctionCallingConfig(
                    mode=types.FunctionCallingConfigMode.AUTO
                    if request.tool_mode == "auto"
                    else types.FunctionCallingConfigMode.NONE
                )
            )
        if request.reasoning_effort is not None:
            config.thinking_config = types.ThinkingConfig(
                thinking_level=_EFFORT_TO_LEVEL[request.reasoning_effort]
            )
        if self._safety_threshold is not None:
            config.safety_settings = [
                types.SafetySetting(category=c, threshold=self._safety_threshold)
                for c in _SAFETY_CATEGORIES
            ]
        return config

    async def generate(self, request: LLMRequest) -> LLMResponse:
        started = time.perf_counter()
        try:
            raw = await self._client.aio.models.generate_content(
                model=self._model,
                contents=to_contents(request.messages),
                config=self.build_config(request),
            )
        except genai_errors.ServerError as exc:
            raise LLMRetryableError(f"Gemini server error {exc.code}: {exc.message}") from exc
        except genai_errors.ClientError as exc:
            if exc.code in _RETRYABLE_STATUS:
                raise LLMRetryableError(f"Gemini {exc.code}: {exc.message}") from exc
            raise LLMRequestError(
                f"Gemini rejected the request ({exc.code}): {exc.message}"
            ) from exc
        except (httpx.TimeoutException, httpx.TransportError, TimeoutError) as exc:
            raise LLMRetryableError(f"Gemini transport error: {exc!r}") from exc
        latency_ms = (time.perf_counter() - started) * 1000
        return self.to_response(raw, latency_ms=latency_ms)

    def to_response(
        self, raw: types.GenerateContentResponse, *, latency_ms: float = 0.0
    ) -> LLMResponse:
        """Validate a raw SDK response and convert it to ``LLMResponse``."""
        if raw.prompt_feedback is not None and raw.prompt_feedback.block_reason is not None:
            raise LLMBlockedError(f"prompt blocked: {raw.prompt_feedback.block_reason}")

        candidate = raw.candidates[0] if raw.candidates else None
        finish = candidate.finish_reason if candidate is not None else None
        if finish in _BLOCKED_FINISH:
            raise LLMBlockedError(f"response blocked: {finish}")

        content = candidate.content if candidate is not None else None
        parts = (content.parts or []) if content is not None else []
        text = "".join(part.text for part in parts if part.text and not part.thought)
        tool_calls = tuple(
            ToolCall(
                id=part.function_call.id or f"call_{uuid.uuid4().hex[:10]}",
                name=part.function_call.name or "",
                args=dict(part.function_call.args or {}),
                provider_id=part.function_call.id,
            )
            for part in parts
            if part.function_call is not None
        )
        if finish == types.FinishReason.MAX_TOKENS:
            raise LLMOutputError("response truncated at max_output_tokens", raw_text=text)
        if not text.strip() and not tool_calls:
            raise LLMOutputError(f"empty response (finish_reason={finish})")

        meta = raw.usage_metadata
        usage = (
            TokenUsage(
                input_tokens=meta.prompt_token_count or 0,
                output_tokens=meta.candidates_token_count or 0,
                thinking_tokens=meta.thoughts_token_count or 0,
                cached_tokens=meta.cached_content_token_count or 0,
                total_tokens=meta.total_token_count or 0,
            )
            if meta is not None
            else TokenUsage()
        )
        return LLMResponse(
            text=text,
            model=raw.model_version or self._model,
            usage=usage,
            finish_reason=finish.value if finish is not None else None,
            latency_ms=latency_ms,
            tool_calls=tool_calls,
            raw_turn=content,
        )
