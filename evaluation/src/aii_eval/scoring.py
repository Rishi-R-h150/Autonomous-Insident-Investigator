"""Ground-truth mapping and scoring. A run passes on service + category + clean citations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from aii_schemas import FaultCategory, InvestigationRun, RunStatus


@dataclass(frozen=True)
class Expected:
    service: str
    category: FaultCategory
    mechanism_words: tuple[str, ...]
    """Words the root cause should mention. Reported, not used to pass or fail."""


EXPECTED: dict[str, Expected] = {
    "connection_leak": Expected(
        "payments", FaultCategory.RESOURCE_EXHAUSTION, ("pool", "connection", "leak")
    ),
    "bad_config": Expected("payments", FaultCategory.CONFIGURATION, ("pool", "size")),
    "slow_dependency": Expected(
        "provider-mock", FaultCategory.DEPENDENCY_LATENCY, ("provider", "latency", "slow")
    ),
    "service_outage": Expected(
        "inventory", FaultCategory.SERVICE_OUTAGE, ("inventory", "503", "unavailable", "down")
    ),
    "cache_stampede": Expected("cart", FaultCategory.CACHE_FAILURE, ("cache",)),
}

Outcome = Literal["pass", "fail", "no_alert", "error"]


class ScenarioResult(BaseModel):
    fault_type: str
    outcome: Outcome
    fault_id: str | None = None
    incident_id: str | None = None
    investigation_id: str | None = None
    alert: str | None = None
    expected_service: str
    actual_service: str | None = None
    expected_category: str
    actual_category: str | None = None
    status: str | None = None
    citations_ok: bool = False
    mechanism_mentioned: bool = False
    tool_calls: int = 0
    total_tokens: int = 0
    max_prompt_tokens: int = 0
    duration_s: float = 0.0
    error: str | None = None
    started_at: datetime

    @property
    def passed(self) -> bool:
        return self.outcome == "pass"


def normalize_service(name: str | None) -> str | None:
    if not name:
        return None
    value = name.strip().lower().replace("_", "-").replace(" ", "-")
    if "provider" in value:
        return "provider-mock"
    return value


def score(run: InvestigationRun, fault_type: str, **context: object) -> ScenarioResult:
    expected = EXPECTED[fault_type]
    d = run.diagnosis
    actual_service = normalize_service(d.suspected_service) if d else None
    actual_category = d.fault_category.value if d else None
    citations_ok = d is not None and not run.citation_errors
    mechanism = bool(d) and any(
        word in (d.root_cause + " " + d.summary).lower() for word in expected.mechanism_words
    )
    passed = (
        run.status == RunStatus.COMPLETED
        and actual_service == expected.service
        and actual_category == expected.category.value
        and citations_ok
    )
    return ScenarioResult(
        fault_type=fault_type,
        outcome="pass" if passed else "fail",
        investigation_id=run.investigation_id,
        incident_id=run.incident.incident_id,
        expected_service=expected.service,
        actual_service=actual_service,
        expected_category=expected.category.value,
        actual_category=actual_category,
        status=run.status.value,
        citations_ok=citations_ok,
        mechanism_mentioned=mechanism,
        tool_calls=len(run.tool_calls),
        total_tokens=run.usage.total_tokens,
        max_prompt_tokens=run.usage.max_prompt_tokens,
        duration_s=run.duration_s,
        error=run.error,
        started_at=run.started_at,
        **context,  # type: ignore[arg-type]
    )


def pass_rates(results: list[ScenarioResult]) -> dict[str, tuple[int, int]]:
    """Per fault: (passes, scored runs). ``no_alert`` runs are excluded: the fault failed."""
    rates: dict[str, tuple[int, int]] = {}
    for r in results:
        if r.outcome == "no_alert":
            continue
        passes, total = rates.get(r.fault_type, (0, 0))
        rates[r.fault_type] = (passes + (1 if r.passed else 0), total + 1)
    return rates
