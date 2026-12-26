"""The single-agent investigator: investigate with tools, finalize, check citations.

    run = await Investigator(llm, bridge, store, budget).run(incident)

Stages:
1. Context: system prompt (role, method, topology, rules) and the incident.
2. Investigate: a bounded tool loop. Every result is stored as evidence by the bridge.
3. Finalize: a separate structured call that turns the transcript into a ``Diagnosis``.
4. Citation check: every cited ID must be one this run produced; one repair attempt.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from aii_agents import prompts
from aii_agents.bridge import ToolBridge
from aii_agents.budget import InvestigationBudget
from aii_agents.citations import check_citations
from aii_core.ids import IdPrefix, new_id
from aii_evidence import EvidenceStore
from aii_llm import (
    ConversationItem,
    LLMClient,
    LLMContextError,
    LLMError,
    LLMOutputError,
    LLMResponse,
    Message,
    Role,
    TokenUsage,
    ToolResult,
    ToolResults,
)
from aii_schemas import (
    Diagnosis,
    Incident,
    InvestigationRun,
    RunStatus,
    RunUsage,
    ToolCallRecord,
)

log = logging.getLogger("aii.investigator")

WINDOW_BEFORE = timedelta(minutes=15)
WINDOW_AFTER = timedelta(minutes=10)
BUDGET_STOPS = frozenset({"turn_budget", "tool_budget", "token_budget", "timeout"})


def utcnow() -> datetime:
    return datetime.now(UTC)


class _Usage:
    def __init__(self) -> None:
        self.total = TokenUsage()
        self.calls = 0
        self.max_prompt = 0
        self.model: str | None = None

    def add(self, response: LLMResponse) -> None:
        self.total = self.total + response.usage
        self.calls += 1
        self.max_prompt = max(self.max_prompt, response.usage.input_tokens)
        self.model = response.model

    def summary(self) -> RunUsage:
        return RunUsage(
            llm_calls=self.calls,
            input_tokens=self.total.input_tokens,
            output_tokens=self.total.output_tokens,
            thinking_tokens=self.total.thinking_tokens,
            cached_tokens=self.total.cached_tokens,
            total_tokens=self.total.total_tokens,
            max_prompt_tokens=self.max_prompt,
        )


class Investigator:
    def __init__(
        self,
        llm: LLMClient,
        bridge: ToolBridge,
        store: EvidenceStore,
        budget: InvestigationBudget | None = None,
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.llm = llm
        self.bridge = bridge
        self.store = store
        self.budget = budget or InvestigationBudget()
        self.clock = clock

    def window_for(self, incident: Incident) -> tuple[datetime, datetime]:
        now = self.clock()
        start = incident.started_at - WINDOW_BEFORE
        end = min(incident.started_at + WINDOW_AFTER, now)
        if end - start < timedelta(minutes=2):
            end = min(start + timedelta(minutes=2), now)
        return start, end

    async def run(self, incident: Incident) -> InvestigationRun:
        investigation_id = new_id(IdPrefix.INVESTIGATION)
        started_at = self.clock()
        start, end = self.window_for(incident)
        usage = _Usage()
        records: list[ToolCallRecord] = []
        notes: str | None = None
        stop_reason = "model_finished"
        log.info(
            "investigation.start id=%s incident=%s window=%s..%s",
            investigation_id,
            incident.incident_id,
            start.isoformat(),
            end.isoformat(),
        )

        def finish(
            status: RunStatus,
            *,
            diagnosis: Diagnosis | None = None,
            citation_errors: list[str] | None = None,
            error: str | None = None,
        ) -> InvestigationRun:
            run = InvestigationRun(
                investigation_id=investigation_id,
                incident=incident,
                status=status,
                stop_reason=stop_reason,
                window_start=start,
                window_end=end,
                diagnosis=diagnosis,
                tool_calls=records,
                evidence_ids=[r.evidence_id for r in records if r.evidence_id],
                citation_errors=citation_errors or [],
                notes=notes,
                error=error,
                usage=usage.summary(),
                model=usage.model,
                started_at=started_at,
                finished_at=self.clock(),
            )
            log.info(
                "investigation.finished id=%s status=%s tool_calls=%d tokens=%d max_prompt=%d",
                investigation_id,
                status.value,
                len(records),
                run.usage.total_tokens,
                run.usage.max_prompt_tokens,
            )
            return run

        # 2. Investigate.
        try:
            async with asyncio.timeout(self.budget.timeout_s):
                stop_reason, notes = await self._investigate(
                    investigation_id, incident, start, end, usage, records
                )
        except TimeoutError:
            stop_reason = "timeout"
        except LLMContextError as exc:
            log.warning("context window full, finalizing early: %s", exc)
            stop_reason = "token_budget"
        except LLMError as exc:
            return finish(RunStatus.FAILED, error=f"investigation failed: {exc}")

        # 3. Finalize, and 4. check citations (with one repair attempt).
        produced = {r.evidence_id for r in records if r.evidence_id}
        prompt = prompts.finalize_prompt(incident, start, end, records, notes, stop_reason)
        diagnosis: Diagnosis | None = None
        problems: list[str] = []
        previous = ""
        for attempt in (1, 2):
            text = prompt if attempt == 1 else prompts.repair_prompt(prompt, problems, previous)
            try:
                result = await self.llm.generate_structured(
                    Diagnosis,
                    text,
                    agent="finalizer",
                    system=prompts.FINALIZE_SYSTEM,
                    reasoning_effort=self.budget.finalize_effort,
                )
            except LLMOutputError as exc:
                problems, previous, diagnosis = [str(exc)], exc.raw_text[:4000], None
                continue
            except LLMError as exc:
                return finish(RunStatus.FAILED, error=f"finalize failed: {exc}")
            usage.add(result.response)
            diagnosis = result.parsed.model_copy(update={"incident_id": incident.incident_id})
            problems = await check_citations(diagnosis, produced, self.store)
            if not problems:
                break
            previous = diagnosis.model_dump_json()
            log.warning("citation check failed (attempt %d): %s", attempt, problems)

        if diagnosis is None:
            return finish(RunStatus.FAILED, error=f"no valid diagnosis: {'; '.join(problems)}")
        if problems:
            return finish(
                RunStatus.INVALID_CITATIONS, diagnosis=diagnosis, citation_errors=problems
            )
        if stop_reason in BUDGET_STOPS:
            return finish(RunStatus.BUDGET_EXHAUSTED, diagnosis=diagnosis)
        return finish(RunStatus.COMPLETED, diagnosis=diagnosis)

    async def _investigate(
        self,
        investigation_id: str,
        incident: Incident,
        start: datetime,
        end: datetime,
        usage: _Usage,
        records: list[ToolCallRecord],
    ) -> tuple[str, str | None]:
        """The tool loop. Returns (stop_reason, the agent's last free-text note)."""
        budget = self.budget
        tools = self.bridge.tool_specs()
        messages: list[ConversationItem] = [
            Message(role=Role.USER, text=prompts.first_message(incident, start, end))
        ]
        notes: str | None = None
        calls_used = 0
        for turn in range(1, budget.max_turns + 1):
            response = await self.llm.generate_turn(
                messages,
                tools=tools,
                agent="investigator",
                system=prompts.SYSTEM,
                reasoning_effort=budget.investigate_effort,
            )
            usage.add(response)
            messages.append(response.model_turn)
            if response.text.strip():
                notes = response.text.strip()
            if not response.tool_calls:
                return "model_finished", notes

            allowed = max(0, budget.max_tool_calls - calls_used)
            to_run, skipped = response.tool_calls[:allowed], response.tool_calls[allowed:]
            outcomes = await self.bridge.call_many(investigation_id, to_run, turn=turn)
            calls_used += len(to_run)
            records.extend(o.record for o in outcomes)
            results = [ToolResult(call=o.call, content=o.content) for o in outcomes]
            results += [
                ToolResult(
                    call=c, content={"error": "tool budget exhausted; conclude with what you have"}
                )
                for c in skipped
            ]
            messages.append(ToolResults(results=tuple(results)))

            if calls_used >= budget.max_tool_calls:
                return "tool_budget", notes
            if usage.max_prompt >= budget.finalize_at_fraction * budget.max_prompt_tokens:
                return "token_budget", notes
        return "turn_budget", notes
