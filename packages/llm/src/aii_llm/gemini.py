"""Gemini provider built on the Google Gen AI SDK (``google-genai``).

This is the only module that imports the SDK. Everything else talks to
``LLMProvider`` so the model can be swapped later.
"""

from __future__ import annotations

import time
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
from aii_llm.types import LLMRequest, LLMResponse, ReasoningEffort, TokenUsage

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
            config.response_json_schema = request.response_schema.model_json_schema()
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
        contents = [
            types.Content(role=m.role.value, parts=[types.Part(text=m.text)])
            for m in request.messages
        ]
        started = time.perf_counter()
        try:
            raw = await self._client.aio.models.generate_content(
                model=self._model, contents=contents, config=self.build_config(request)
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

        text = "".join(
            part.text
            for part in (candidate.content.parts or [] if candidate and candidate.content else [])
            if part.text and not part.thought
        )
        if finish == types.FinishReason.MAX_TOKENS:
            raise LLMOutputError("response truncated at max_output_tokens", raw_text=text)
        if not text.strip():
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
        )
