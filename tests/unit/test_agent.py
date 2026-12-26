"""ToolBridge, citation check and the Investigator, with an in-process MCP server,
a scripted model and a SQLite evidence store. No network, no Gemini."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from aii_agents.bridge import ToolBridge
from aii_agents.budget import InvestigationBudget
from aii_agents.citations import check_citations
from aii_agents.investigator import Investigator
from aii_evidence import EvidenceStore
from aii_llm import LLMClient, LLMContextError, LLMRequest, LLMRequestError, TokenUsage
from aii_llm.fake import FakeProvider, tool_call
from aii_schemas import Diagnosis, Incident, RunStatus, Severity
from tests.unit.conftest import envelope

NOW = datetime(2026, 12, 2, 16, 15, tzinfo=UTC)
INCIDENT = Incident(
    incident_id="INC-2026-001",
    service="checkout",
    severity=Severity.CRITICAL,
    title="Checkout error rate is above 5%",
    started_at=datetime(2026, 12, 2, 16, 12, tzinfo=UTC),
    metrics={"checkout_error_ratio": 0.98},
)
EVD = re.compile(r"\[(evd_[0-9A-HJKMNP-TV-Z]{26})\]")


def fake_server() -> MCPServer:
    server = MCPServer("fake")

    @server.tool()
    async def get_service_overview(start: str = "now-15m", end: str = "now") -> dict[str, Any]:
        """Overview."""
        return envelope("get_service_overview", "payments 5xx 100% (baseline 0%)", source="metrics")

    @server.tool()
    async def get_error_logs(service: str = "payments") -> dict[str, Any]:
        """Errors."""
        return envelope("get_error_logs", f"Connection pool exhausted in {service}")

    @server.tool()
    async def broken(query: str = "") -> dict[str, Any]:
        """Always fails."""
        raise ToolError("backend rejected the query")

    @server.tool()
    async def slow() -> dict[str, Any]:
        """Never answers in time."""
        await asyncio.sleep(5)
        return envelope("slow")

    return server


def make_bridge(store: EvidenceStore) -> ToolBridge:
    # Opened inside each test: the MCP client must enter and exit in the same task.
    return ToolBridge({"fake": fake_server()}, store, tool_timeout_s=0.5)


def diagnosis_from(request: LLMRequest, **overrides: Any) -> str:
    """A finalize reply that cites the IDs listed in the finalize prompt."""
    prompt = request.messages[0].text  # type: ignore[union-attr]
    ids = EVD.findall(prompt)
    data: dict[str, Any] = {
        "incident_id": "INC-0000-001",  # wrong on purpose: the investigator overrides it
        "suspected_service": "payments",
        "fault_category": "resource_exhaustion",
        "root_cause": "Payments exhausted its DB connection pool",
        "root_cause_refs": ids[:1],
        "summary": "Pool at its limit",
        "claims": [{"statement": "Errors say the pool is exhausted", "evidence_refs": ids[-1:]}],
        "confidence_inputs": {
            "independent_sources": 2,
            "mechanism_observed": True,
            "alternatives_contradicted": False,
        },
    }
    data.update(overrides)
    return json.dumps(data)


def investigator(
    script: list[Any], bridge: ToolBridge, store: EvidenceStore, **budget: Any
) -> tuple[Investigator, FakeProvider]:
    fake = FakeProvider(
        script, usage=TokenUsage(input_tokens=1000, output_tokens=50, total_tokens=1050)
    )
    llm = LLMClient(fake, retry_initial_wait_s=0, retry_max_wait_s=0)
    return Investigator(llm, bridge, store, InvestigationBudget(**budget), clock=lambda: NOW), fake


# --- bridge ---------------------------------------------------------------------


async def test_bridge_lists_tools_and_stores_before_returning(store: EvidenceStore) -> None:
    async with make_bridge(store) as bridge:
        assert {s.name for s in bridge.tool_specs()} == {
            "get_service_overview",
            "get_error_logs",
            "broken",
            "slow",
        }
        outcome = await bridge.call(
            "inv_01JD3Q7K8Z6X2V0M4N5P9R1S2T",
            tool_call("get_error_logs", {"service": "orders"}),
            turn=1,
        )
        assert set(outcome.content) == {"evidence_id", "summary", "truncated"}
        assert outcome.content["summary"] == "Connection pool exhausted in orders"
        record, payload = await store.get(outcome.content["evidence_id"])
        assert record.args == {"service": "orders"}
        assert payload["tool"] == "get_error_logs"


@pytest.mark.parametrize(
    ("name", "args", "message"),
    [
        ("broken", {"query": "x"}, "backend rejected the query"),
        ("slow", {}, "timed out"),
        ("nope", {}, "unknown tool"),
    ],
)
async def test_bridge_errors_get_no_evidence_id(
    store: EvidenceStore, name: str, args: dict[str, Any], message: str
) -> None:
    async with make_bridge(store) as bridge:
        outcome = await bridge.call("inv_01JD3Q7K8Z6X2V0M4N5P9R1S2T", tool_call(name, args), turn=1)
        assert set(outcome.content) == {"error"}
        assert message in outcome.content["error"]
        assert outcome.record.evidence_id is None


async def test_bridge_runs_calls_concurrently_in_order(store: EvidenceStore) -> None:
    async with make_bridge(store) as bridge:
        calls = [tool_call("get_error_logs", {"service": s}) for s in ("a", "b", "c")]
        outcomes = await bridge.call_many("inv_01JD3Q7K8Z6X2V0M4N5P9R1S2T", calls, turn=2)
        assert [o.content["summary"][-1] for o in outcomes] == ["a", "b", "c"]
        assert all(o.record.turn == 2 for o in outcomes)


# --- citation check ---------------------------------------------------------------


async def test_citation_check_flags_unknown_ids(store: EvidenceStore) -> None:
    saved = await store.save("inv_01JD3Q7K8Z6X2V0M4N5P9R1S2T", envelope())
    invented = "evd_01JD3Q7K8Z6X2V0M4N5P9R1S2T"
    diagnosis = Diagnosis.model_validate(
        {
            "incident_id": "INC-2026-001",
            "suspected_service": "payments",
            "fault_category": "resource_exhaustion",
            "root_cause": "r",
            "root_cause_refs": [saved.evidence_id],
            "summary": "s",
            "claims": [{"statement": "x", "evidence_refs": [invented]}],
            "confidence_inputs": {
                "independent_sources": 1,
                "mechanism_observed": False,
                "alternatives_contradicted": False,
            },
        }
    )
    assert await check_citations(diagnosis, {saved.evidence_id}, store) == [
        f"cites evidence this investigation did not produce: {invented}"
    ]
    assert await check_citations(diagnosis, {saved.evidence_id, invented}, store) == [
        f"evidence missing from the store: {invented}"
    ]


# --- investigator -----------------------------------------------------------------


async def test_happy_path_completes_with_valid_citations(store: EvidenceStore) -> None:
    async with make_bridge(store) as bridge:
        inv, fake = investigator(
            [
                [tool_call("get_service_overview", {"start": "a", "end": "b"})],
                [tool_call("get_error_logs", {"service": "payments"}), tool_call("broken", {})],
                "Payments' DB pool is exhausted.",
                diagnosis_from,
            ],
            bridge,
            store,
        )
        run = await inv.run(INCIDENT)

        assert run.status == RunStatus.COMPLETED
        assert run.stop_reason == "model_finished"
        assert run.diagnosis is not None
        assert run.diagnosis.incident_id == "INC-2026-001"
        assert len(run.tool_calls) == 3
        assert len(run.evidence_ids) == 2
        assert "backend rejected" in (run.tool_calls[2].error or "")
        assert run.notes == "Payments' DB pool is exhausted."
        assert run.usage.llm_calls == 4
        assert run.usage.max_prompt_tokens == 1000
        # Window: 15 minutes before the alert until now (alert + 3 min, capped at now).
        assert run.window_start == datetime(2026, 12, 2, 15, 57, tzinfo=UTC)
        assert run.window_end == NOW
        # The model saw summaries and IDs, never raw data.
        tool_results = fake.requests[1].messages[-1]
        content = tool_results.results[0].content  # type: ignore[union-attr]
        assert set(content) == {"evidence_id", "summary", "truncated"}
        # Finalize ran without tools, with the incident and the valid IDs in the prompt.
        final = fake.requests[3]
        assert final.tools == ()
        assert final.response_schema is Diagnosis
        assert all(i in final.messages[0].text for i in run.evidence_ids)  # type: ignore[union-attr]


async def test_invented_id_is_repaired_once(store: EvidenceStore) -> None:
    async with make_bridge(store) as bridge:
        invented = "evd_01JD3Q7K8Z6X2V0M4N5P9R1S2T"
        inv, fake = investigator(
            [
                [tool_call("get_error_logs", {})],
                "done",
                lambda r: diagnosis_from(r, root_cause_refs=[invented]),
                diagnosis_from,
            ],
            bridge,
            store,
        )
        run = await inv.run(INCIDENT)
        assert run.status == RunStatus.COMPLETED
        assert invented in fake.requests[3].messages[0].text  # type: ignore[union-attr]
        assert "rejected" in fake.requests[3].messages[0].text  # type: ignore[union-attr]


async def test_persistent_invented_id_ends_invalid(store: EvidenceStore) -> None:
    async with make_bridge(store) as bridge:
        invented = "evd_01JD3Q7K8Z6X2V0M4N5P9R1S2T"
        bad = lambda r: diagnosis_from(r, root_cause_refs=[invented])  # noqa: E731
        inv, _ = investigator([[tool_call("get_error_logs", {})], "done", bad, bad], bridge, store)
        run = await inv.run(INCIDENT)
        assert run.status == RunStatus.INVALID_CITATIONS
        assert run.diagnosis is not None
        assert invented in run.citation_errors[0]


async def test_tool_budget_stops_the_loop(store: EvidenceStore) -> None:
    async with make_bridge(store) as bridge:
        calls = [tool_call("get_error_logs", {"service": str(i)}) for i in range(5)]
        inv, fake = investigator([calls, diagnosis_from], bridge, store, max_tool_calls=3)
        run = await inv.run(INCIDENT)
        assert run.status == RunStatus.BUDGET_EXHAUSTED
        assert run.stop_reason == "tool_budget"
        assert len(run.tool_calls) == 3  # the last two never ran
        assert "stopped early" in fake.requests[-1].messages[0].text  # type: ignore[union-attr]


async def test_turn_and_token_budgets(store: EvidenceStore) -> None:
    async with make_bridge(store) as bridge:
        looping = [[tool_call("get_service_overview", {})] for _ in range(2)]
        inv, _ = investigator([*looping, diagnosis_from], bridge, store, max_turns=2)
        run = await inv.run(INCIDENT)
        assert run.stop_reason == "turn_budget"

        inv, _ = investigator(
            [[tool_call("get_service_overview", {})], diagnosis_from],
            bridge,
            store,
            max_prompt_tokens=1_200,  # first prompt (1000 tokens) is past 80%
        )
        run = await inv.run(INCIDENT)
        assert run.stop_reason == "token_budget"


async def test_unparseable_diagnosis_twice_fails(store: EvidenceStore) -> None:
    async with make_bridge(store) as bridge:
        inv, _ = investigator(["done", "not json", '{"also": "wrong"}'], bridge, store)
        run = await inv.run(INCIDENT)
        assert run.status == RunStatus.FAILED
        assert run.diagnosis is None
        assert "no valid diagnosis" in (run.error or "")


async def test_a_full_context_window_still_gets_a_diagnosis(store: EvidenceStore) -> None:
    async with make_bridge(store) as bridge:
        script = [tool_call("get_error_logs"), LLMContextError("too long"), diagnosis_from]
        agent, _ = investigator(script, bridge, store)
        run = await agent.run(INCIDENT)
    assert run.status is RunStatus.BUDGET_EXHAUSTED
    assert run.stop_reason == "token_budget"
    assert run.diagnosis is not None


async def test_llm_error_in_the_loop_fails_the_run(store: EvidenceStore) -> None:
    async with make_bridge(store) as bridge:
        inv, _ = investigator([LLMRequestError("400 bad request")], bridge, store)
        run = await inv.run(INCIDENT)
        assert run.status == RunStatus.FAILED
        assert "investigation failed" in (run.error or "")
