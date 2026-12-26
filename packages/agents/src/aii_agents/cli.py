"""``investigate``: run the single-agent investigator on an incident file.

    uv run investigate --incident fixtures/inc_2026_001.json
    uv run investigate --incident fixtures/inc_2026_001.json --started-at now-5m --json

Exit codes: 0 completed, 2 budget exhausted or invalid citations, 1 failed.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from aii_agents import report
from aii_agents.bridge import ToolBridge
from aii_agents.budget import InvestigationBudget
from aii_agents.investigator import Investigator
from aii_core import configure_logging
from aii_core.config import Settings
from aii_evidence import EvidenceStore
from aii_llm import LLMClient, LLMConfigError
from aii_mcp.envelope import parse_time
from aii_schemas import Incident, InvestigationRun, RunStatus


async def investigate(
    incident: Incident, settings: Settings, *, max_tool_calls: int | None = None
) -> InvestigationRun:
    """Wire up the store, the LLM client and the MCP bridge, then run one investigation."""
    budget = InvestigationBudget.from_settings(settings)
    if max_tool_calls is not None:
        budget = dataclasses.replace(budget, max_tool_calls=max_tool_calls)
    llm = LLMClient.from_settings(settings)
    await llm.ensure_ready()
    store = EvidenceStore.from_settings(settings)
    try:
        await store.prepare()
        async with ToolBridge.from_settings(settings, store) as bridge:
            return await Investigator(llm, bridge, store, budget).run(incident)
    finally:
        await store.close()


def load_incident(path: Path, started_at: str | None) -> Incident:
    data = json.loads(path.read_text())
    if started_at is not None:
        data["started_at"] = parse_time(started_at, datetime.now(UTC)).isoformat()
    return Incident.model_validate(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="investigate", description="Investigate an incident.")
    parser.add_argument("--incident", type=Path, required=True, help="incident JSON file")
    parser.add_argument(
        "--started-at",
        default="now-2m",
        help="override the incident's start time: ISO-8601 or now-5m (default now-2m); "
        "pass 'keep' to use the time in the file",
    )
    parser.add_argument("--max-tool-calls", type=int, help="override the tool-call budget")
    parser.add_argument("--json", action="store_true", help="print the full run as JSON")
    args = parser.parse_args(argv)

    settings = Settings()
    configure_logging(settings.log_level, json=settings.log_json)
    incident = load_incident(args.incident, None if args.started_at == "keep" else args.started_at)
    try:
        run = asyncio.run(investigate(incident, settings, max_tool_calls=args.max_tool_calls))
    except LLMConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    path = report.write(run, Path(settings.runs_dir))
    print(run.model_dump_json(indent=2) if args.json else report.render(run))
    print(f"\nRun report: {path}", file=sys.stderr)
    return {RunStatus.COMPLETED: 0, RunStatus.FAILED: 1}.get(run.status, 2)


if __name__ == "__main__":
    sys.exit(main())
