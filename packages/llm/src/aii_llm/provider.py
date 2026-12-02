"""The interface every model provider implements."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from aii_llm.types import LLMRequest, LLMResponse


@runtime_checkable
class LLMProvider(Protocol):
    """Makes exactly one model call. Retries and accounting live in ``LLMClient``.

    Implementations raise the errors in ``aii_llm.errors``, never SDK-specific ones.
    """

    @property
    def name(self) -> str: ...

    @property
    def model(self) -> str: ...

    async def generate(self, request: LLMRequest) -> LLMResponse: ...
