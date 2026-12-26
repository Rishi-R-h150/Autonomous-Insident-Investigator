"""``LLMClient``: the single entry point agents use to call a model.

It owns retries, structured-output validation, token accounting and logging,
so providers stay thin and agents never touch an SDK directly.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from pydantic import BaseModel, ValidationError
from structlog.typing import FilteringBoundLogger
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential_jitter,
)

from aii_core.config import Settings
from aii_core.logging import get_logger
from aii_llm.errors import LLMConfigError, LLMOutputError, LLMRetryableError
from aii_llm.ledger import TokenLedger
from aii_llm.provider import LLMProvider
from aii_llm.types import (
    ConversationItem,
    LLMRequest,
    LLMResponse,
    Message,
    ReasoningEffort,
    Role,
    StructuredResponse,
    ToolMode,
    ToolSpec,
)

Prompt = str | Sequence[ConversationItem]


class LLMClient:
    def __init__(
        self,
        provider: LLMProvider,
        *,
        max_retries: int = 3,
        retry_initial_wait_s: float = 1.0,
        retry_max_wait_s: float = 20.0,
        default_max_output_tokens: int | None = None,
        default_reasoning_effort: ReasoningEffort | None = None,
        ledger: TokenLedger | None = None,
        logger: FilteringBoundLogger | None = None,
    ) -> None:
        self.provider = provider
        self.ledger = ledger or TokenLedger()
        self._max_retries = max_retries
        self._initial_wait = retry_initial_wait_s
        self._max_wait = retry_max_wait_s
        self._default_max_output_tokens = default_max_output_tokens
        self._default_effort: ReasoningEffort | None = default_reasoning_effort
        self._log = logger or get_logger("llm")

    @classmethod
    def from_settings(cls, settings: Settings, *, ledger: TokenLedger | None = None) -> LLMClient:
        """Build a client for the provider named by ``settings.llm_provider``."""
        if settings.llm_provider == "local":
            from aii_llm.openai_compat import OpenAICompatProvider

            return cls(
                OpenAICompatProvider(
                    base_url=settings.local_llm_base_url,
                    model=settings.local_llm_model,
                    timeout_s=settings.local_llm_timeout_s,
                    thinking_tokens=settings.local_llm_thinking_tokens,
                ),
                max_retries=settings.llm_max_retries,
                default_max_output_tokens=settings.local_llm_max_output_tokens,
                default_reasoning_effort=settings.llm_reasoning_effort,
                ledger=ledger,
            )

        from aii_llm.gemini import GeminiProvider

        if settings.gemini_api_key is None or not settings.gemini_api_key.get_secret_value():
            raise LLMConfigError("GEMINI_API_KEY is not set; add it to .env")
        provider = GeminiProvider(
            api_key=settings.gemini_api_key.get_secret_value(),
            model=settings.gemini_model,
            timeout_s=settings.llm_timeout_s,
        )
        return cls(
            provider,
            max_retries=settings.llm_max_retries,
            default_max_output_tokens=settings.llm_max_output_tokens,
            default_reasoning_effort=settings.llm_reasoning_effort,
            ledger=ledger,
        )

    async def ensure_ready(self) -> None:
        """Check the provider before slow work starts. Raises ``LLMConfigError``.

        Only providers that define ``ensure_ready`` are checked (the local server).
        """
        check = getattr(self.provider, "ensure_ready", None)
        if check is not None:
            await check()

    async def generate(
        self,
        prompt: Prompt,
        *,
        agent: str = "unknown",
        system: str | None = None,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        cached_content: str | None = None,
    ) -> LLMResponse:
        """Return the model's text response."""
        request = self._build_request(
            prompt,
            system=system,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            reasoning_effort=reasoning_effort,
            cached_content=cached_content,
        )
        return await self._call(request, agent=agent)

    async def generate_turn(
        self,
        messages: Sequence[ConversationItem],
        *,
        tools: Sequence[ToolSpec],
        agent: str = "unknown",
        system: str | None = None,
        tool_mode: ToolMode = "auto",
        max_output_tokens: int | None = None,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> LLMResponse:
        """One turn of a tool-using conversation.

        The response carries ``text`` and/or ``tool_calls``. Append
        ``response.model_turn`` and then a ``ToolResults`` before the next turn.
        The caller runs the tools: nothing is executed automatically.
        """
        request = replace(
            self._build_request(
                messages,
                system=system,
                max_output_tokens=max_output_tokens,
                temperature=None,
                reasoning_effort=reasoning_effort,
                cached_content=None,
            ),
            tools=tuple(tools),
            tool_mode=tool_mode,
        )
        return await self._call(request, agent=agent)

    async def generate_structured[T: BaseModel](
        self,
        schema: type[T],
        prompt: Prompt,
        *,
        agent: str = "unknown",
        system: str | None = None,
        max_output_tokens: int | None = None,
        temperature: float | None = None,
        reasoning_effort: ReasoningEffort | None = None,
        cached_content: str | None = None,
    ) -> StructuredResponse[T]:
        """Return a response validated against ``schema``.

        The provider is asked for JSON matching the schema, and the result is
        validated again here, because a provider-side schema is not a guarantee.
        """
        request = replace(
            self._build_request(
                prompt,
                system=system,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
                reasoning_effort=reasoning_effort,
                cached_content=cached_content,
            ),
            response_schema=schema,
        )
        response = await self._call(request, agent=agent)
        try:
            parsed = schema.model_validate_json(response.text)
        except ValidationError as exc:
            self._log.warning(
                "llm.schema_mismatch", agent=agent, schema=schema.__name__, errors=exc.error_count()
            )
            raise LLMOutputError(
                f"response did not match {schema.__name__}: {exc.error_count()} error(s)",
                raw_text=response.text,
            ) from exc
        return StructuredResponse(parsed=parsed, response=response)

    def _build_request(
        self,
        prompt: Prompt,
        *,
        system: str | None,
        max_output_tokens: int | None,
        temperature: float | None,
        reasoning_effort: ReasoningEffort | None,
        cached_content: str | None,
    ) -> LLMRequest:
        messages = (
            (Message(role=Role.USER, text=prompt),) if isinstance(prompt, str) else tuple(prompt)
        )
        if not messages:
            raise ValueError("prompt must contain at least one message")
        return LLMRequest(
            messages=messages,
            system=system,
            max_output_tokens=max_output_tokens or self._default_max_output_tokens,
            temperature=temperature,
            reasoning_effort=(
                reasoning_effort if reasoning_effort is not None else self._default_effort
            ),
            cached_content=cached_content,
        )

    async def _call(self, request: LLMRequest, *, agent: str) -> LLMResponse:
        def log_retry(state: RetryCallState) -> None:
            exc = state.outcome.exception() if state.outcome else None
            self._log.warning(
                "llm.retry",
                agent=agent,
                model=self.provider.model,
                attempt=state.attempt_number,
                error=str(exc),
            )

        attempts = 0
        response: LLMResponse | None = None
        retrying = AsyncRetrying(
            retry=retry_if_exception_type(LLMRetryableError),
            stop=stop_after_attempt(self._max_retries + 1),
            wait=wait_exponential_jitter(initial=self._initial_wait, max=self._max_wait),
            before_sleep=log_retry,
            reraise=True,
        )
        try:
            async for attempt in retrying:
                with attempt:
                    attempts = attempt.retry_state.attempt_number
                    response = await self.provider.generate(request)
        except Exception as exc:
            self._log.error(
                "llm.failed",
                agent=agent,
                provider=self.provider.name,
                model=self.provider.model,
                attempts=attempts,
                error_type=type(exc).__name__,
                error=str(exc),
            )
            raise

        if response is None:  # reraise=True means failures raise; this guards the type only
            raise RuntimeError("retry loop ended without a response")
        response = replace(response, attempts=attempts)
        self.ledger.record(agent, response.model, response.usage)
        self._log.info(
            "llm.call",
            agent=agent,
            provider=self.provider.name,
            model=response.model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            thinking_tokens=response.usage.thinking_tokens,
            cached_tokens=response.usage.cached_tokens,
            total_tokens=response.usage.total_tokens,
            latency_ms=round(response.latency_ms, 1),
            attempts=attempts,
            finish_reason=response.finish_reason,
            tool_calls=len(response.tool_calls),
        )
        return response
