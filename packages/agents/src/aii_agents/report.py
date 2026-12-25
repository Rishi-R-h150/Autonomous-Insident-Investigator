"""Save and print an ``InvestigationRun``."""

from __future__ import annotations

from pathlib import Path

from aii_schemas import InvestigationRun


def write(run: InvestigationRun, runs_dir: Path) -> Path:
    runs_dir.mkdir(parents=True, exist_ok=True)
    path = runs_dir / f"{run.investigation_id}.json"
    path.write_text(run.model_dump_json(indent=2))
    return path


def render(run: InvestigationRun) -> str:
    """A readable summary for the terminal."""
    u = run.usage
    lines = [
        f"Investigation {run.investigation_id} for {run.incident.incident_id}: {run.status.value}"
        f" (stop: {run.stop_reason})",
        f"Window {run.window_start:%H:%M:%S} to {run.window_end:%H:%M:%S} UTC, "
        f"{len(run.tool_calls)} tool calls, {u.llm_calls} LLM calls, "
        f"{u.total_tokens} tokens (largest prompt {u.max_prompt_tokens}), {run.duration_s:.0f}s",
    ]
    if run.error:
        lines.append(f"Error: {run.error}")
    d = run.diagnosis
    if d is not None:
        lines += [
            "",
            f"Suspected service: {d.suspected_service}   Category: {d.fault_category.value}",
            f"Root cause: {d.root_cause}",
            f"  evidence: {', '.join(d.root_cause_refs)}",
            "",
            f"Summary: {d.summary}",
            "",
            "Claims:",
        ]
        for claim in d.claims:
            lines.append(f"  - {claim.statement}")
            lines.append(f"    evidence: {', '.join(claim.evidence_refs)}")
        if d.alternatives:
            lines.append("Alternatives considered:")
            for alt in d.alternatives:
                lines.append(f"  - {alt.hypothesis}: {alt.why_less_likely}")
        if d.limitations:
            lines.append("Limitations:")
            lines.extend(f"  - {item}" for item in d.limitations)
        if d.recommended_next_actions:
            lines.append("Recommended next actions:")
            lines.extend(f"  - {item}" for item in d.recommended_next_actions)
    if run.citation_errors:
        lines.append("Citation problems:")
        lines.extend(f"  - {p}" for p in run.citation_errors)
    lines.append("")
    lines.append("Tool calls:")
    for r in run.tool_calls:
        outcome = r.evidence_id or f"ERROR {r.error}"
        lines.append(f"  [turn {r.turn}] {r.name}({r.args}) -> {outcome} ({r.duration_ms:.0f}ms)")
    lines.append("")
    lines.append("Open any evidence with: uv run python -m aii_evidence.show <evidence_id>")
    return "\n".join(lines)
