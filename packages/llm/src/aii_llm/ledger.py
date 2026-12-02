"""Token accounting across every call a process makes."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from aii_llm.types import TokenUsage


@dataclass(frozen=True, slots=True)
class LedgerEntry:
    agent: str
    model: str
    usage: TokenUsage


class TokenLedger:
    """Records the token usage of each call so budgets and costs can be enforced later."""

    def __init__(self) -> None:
        self._entries: list[LedgerEntry] = []

    def record(self, agent: str, model: str, usage: TokenUsage) -> None:
        self._entries.append(LedgerEntry(agent=agent, model=model, usage=usage))

    @property
    def calls(self) -> int:
        return len(self._entries)

    @property
    def total(self) -> TokenUsage:
        return sum((e.usage for e in self._entries), TokenUsage())

    def by_agent(self) -> dict[str, TokenUsage]:
        totals: defaultdict[str, TokenUsage] = defaultdict(TokenUsage)
        for entry in self._entries:
            totals[entry.agent] = totals[entry.agent] + entry.usage
        return dict(totals)
