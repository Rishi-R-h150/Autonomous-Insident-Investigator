"""Hard limits for one investigation, enforced in code."""

from __future__ import annotations

from dataclasses import dataclass

from aii_core.config import ReasoningEffort, Settings


@dataclass(frozen=True)
class InvestigationBudget:
    max_turns: int = 8
    max_tool_calls: int = 12
    max_prompt_tokens: int = 30_000
    timeout_s: float = 300.0
    finalize_at_fraction: float = 0.8
    """Once a prompt passes this share of ``max_prompt_tokens``, finalize next."""
    investigate_effort: ReasoningEffort | None = "medium"
    finalize_effort: ReasoningEffort | None = "low"

    @classmethod
    def from_settings(cls, settings: Settings) -> InvestigationBudget:
        max_prompt_tokens = settings.investigation_max_prompt_tokens
        if settings.llm_provider == "local":
            # The local context window holds the prompt and the answer together.
            room = settings.local_llm_context_tokens - settings.local_llm_max_output_tokens
            max_prompt_tokens = min(max_prompt_tokens, room)
        return cls(
            max_turns=settings.investigation_max_turns,
            max_tool_calls=settings.investigation_max_tool_calls,
            max_prompt_tokens=max_prompt_tokens,
            timeout_s=settings.investigation_timeout_s,
            investigate_effort=settings.investigation_reasoning_effort,
            finalize_effort=settings.finalize_reasoning_effort,
        )
