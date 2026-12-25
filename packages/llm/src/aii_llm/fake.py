"""A scripted provider for tests. No network, deterministic output.

Script items, consumed one per call:
- ``str``: a text reply.
- ``ToolCall`` or a list of them: a turn that asks for those tools.
- ``LLMResponse``: returned as is.
- ``Exception``: raised.
- A callable taking the ``LLMRequest``: called, and its return value used as above.
"""

from __future__ import annotations

import itertools
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from aii_llm.types import LLMRequest, LLMResponse, TokenUsage, ToolCall

Scripted = LLMResponse | str | Exception | ToolCall | Sequence[ToolCall] | Callable[..., Any]

_counter = itertools.count(1)


def tool_call(
    name: str, args: dict[str, Any] | None = None, *, call_id: str | None = None
) -> ToolCall:
    """Build a ``ToolCall`` for a script."""
    cid = call_id or f"call_{next(_counter)}"
    return ToolCall(id=cid, name=name, args=dict(args or {}), provider_id=cid)


class FakeProvider:
    """Returns scripted responses (or raises scripted errors) in order."""

    def __init__(
        self,
        script: Iterable[Scripted],
        *,
        model: str = "fake-model",
        usage: TokenUsage | None = None,
    ) -> None:
        self._script: deque[Scripted] = deque(script)
        self._model = model
        self._usage = usage or TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)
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
        return self._resolve(self._script.popleft(), request)

    def _resolve(self, item: Any, request: LLMRequest) -> LLMResponse:
        if isinstance(item, Exception):
            raise item
        if isinstance(item, LLMResponse):
            return item
        if isinstance(item, str):
            return LLMResponse(
                text=item, model=self._model, usage=self._usage, finish_reason="STOP"
            )
        if isinstance(item, ToolCall):
            item = [item]
        if isinstance(item, Sequence) and all(isinstance(i, ToolCall) for i in item):
            return LLMResponse(
                text="",
                model=self._model,
                usage=self._usage,
                finish_reason="STOP",
                tool_calls=tuple(item),
            )
        if callable(item):
            return self._resolve(item(request), request)
        raise TypeError(f"unsupported script item: {item!r}")
