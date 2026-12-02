"""A scripted provider for tests. No network, deterministic output."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable

from aii_llm.types import LLMRequest, LLMResponse, TokenUsage

Scripted = LLMResponse | str | Exception


class FakeProvider:
    """Returns scripted responses (or raises scripted errors) in order."""

    def __init__(self, script: Iterable[Scripted], *, model: str = "fake-model") -> None:
        self._script: deque[Scripted] = deque(script)
        self._model = model
        self.requests: list[LLMRequest] = []

    @property
    def name(self) -> str:
        return "fake"

    @property
    def model(self) -> str:
        return self._model

    async def generate(self, request: LLMRequest) -> LLMResponse:
        self.requests.append(request)
        if not self._script:
            raise AssertionError("FakeProvider script is exhausted")
        item = self._script.popleft()
        if isinstance(item, Exception):
            raise item
        if isinstance(item, str):
            return LLMResponse(
                text=item,
                model=self._model,
                usage=TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15),
                finish_reason="STOP",
            )
        return item
