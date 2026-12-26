"""``evaluate``: run fault scenarios end to end and score the investigator.

uv run evaluate                                     # all five faults, once each
uv run evaluate --fault connection_leak --repeat 5  # the exit-criteria run
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

from aii_agents import report
from aii_agents.cli import investigate
from aii_core import configure_logging
from aii_core.config import Settings
from aii_eval.harness import Harness, HarnessError
from aii_eval.scoring import EXPECTED, ScenarioResult, pass_rates
from aii_llm import LLMClient, LLMConfigError
from aii_schemas import Incident, InvestigationRun


def render_table(results: list[ScenarioResult]) -> str:
    header = (
        f"{'fault':<16}{'result':<9}{'service (exp)':<28}{'category (exp)':<44}"
        f"{'cites':<7}{'calls':>6}{'tokens':>8}{'max prompt':>11}{'secs':>6}"
    )
    lines = [header, "-" * len(header)]
    for r in results:
        service = f"{r.actual_service or '-'} ({r.expected_service})"
        category = f"{r.actual_category or '-'} ({r.expected_category})"
        lines.append(
            f"{r.fault_type:<16}{r.outcome:<9}{service:<28}{category:<44}"
            f"{'ok' if r.citations_ok else 'no':<7}{r.tool_calls:>6}{r.total_tokens:>8}"
            f"{r.max_prompt_tokens:>11}{r.duration_s:>6.0f}"
        )
    lines.append("")
    for fault, (passes, total) in pass_rates(results).items():
        lines.append(f"{fault}: {passes}/{total} passed")
    no_alert = [r for r in results if r.outcome == "no_alert"]
    if no_alert:
        lines.append(f"{len(no_alert)} scenario(s) had no alert and are excluded.")
    return "\n".join(lines)


async def run_all(args: argparse.Namespace, settings: Settings) -> list[ScenarioResult]:
    runs_dir = Path(settings.runs_dir)

    async def run_investigation(incident: Incident) -> InvestigationRun:
        run = await investigate(incident, settings)
        report.write(run, runs_dir)
        return run

    harness = Harness(
        injector_url=settings.fault_injector_url,
        prometheus_url=settings.prometheus_url,
        investigate=run_investigation,
        state_dir=Path("var/eval"),
    )
    results: list[ScenarioResult] = []
    out = Path("var/eval") / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    faults = args.fault or list(EXPECTED)
    try:
        for fault in faults:
            for i in range(args.repeat):
                print(f"\n=== {fault} run {i + 1}/{args.repeat} ===", flush=True)
                try:
                    result = await harness.run_scenario(fault, duration_s=args.duration)
                except HarnessError as exc:
                    print(f"harness error: {exc}", file=sys.stderr)
                    if not args.keep_going:
                        raise
                    continue
                results.append(result)
                with out.open("a") as fh:
                    fh.write(result.model_dump_json() + "\n")
                print(
                    f"{result.outcome}: service={result.actual_service} "
                    f"category={result.actual_category} status={result.status} "
                    f"investigation={result.investigation_id}",
                    flush=True,
                )
                if not result.passed and not args.keep_going and args.stop_on_fail:
                    return results
    finally:
        await harness.aclose()
        print(f"\nResults: {out}", flush=True)
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="evaluate", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--fault", action="append", choices=sorted(EXPECTED), help="repeatable")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--duration", type=int, default=240, help="fault duration in seconds")
    parser.add_argument("--keep-going", action="store_true", help="continue after harness errors")
    parser.add_argument("--stop-on-fail", action="store_true", help="stop at the first failed run")
    parser.add_argument(
        "--min-pass-rate", type=float, default=0.8, help="exit non-zero below this per fault"
    )
    args = parser.parse_args(argv)

    settings = Settings()
    configure_logging(settings.log_level, json=settings.log_json)
    try:
        # Fail fast, before injecting any fault.
        asyncio.run(LLMClient.from_settings(settings).ensure_ready())
    except LLMConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        results = asyncio.run(run_all(args, settings))
    except HarnessError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print("\n" + render_table(results))
    low = [f for f, (p, t) in pass_rates(results).items() if t and p / t < args.min_pass_rate]
    return 1 if low else 0


if __name__ == "__main__":
    sys.exit(main())
