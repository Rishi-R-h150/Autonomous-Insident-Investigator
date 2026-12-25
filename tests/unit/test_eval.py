"""Scoring and alert-to-incident conversion for the evaluation harness."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from aii_core.ids import IdPrefix, new_id
from aii_eval.incidents import IncidentCounter, incident_from_alert, parse_alert_time, pick_alert
from aii_eval.scoring import EXPECTED, ScenarioResult, normalize_service, pass_rates, score
from aii_schemas import (
    Diagnosis,
    FaultCategory,
    Incident,
    InvestigationRun,
    RunStatus,
    Severity,
)

NOW = datetime(2026, 12, 2, 16, 15, tzinfo=UTC)


def run_with(
    service: str, category: FaultCategory, status: RunStatus = RunStatus.COMPLETED, **kw: Any
) -> InvestigationRun:
    evd = new_id(IdPrefix.EVIDENCE)
    diagnosis = Diagnosis.model_validate(
        {
            "incident_id": "INC-2026-001",
            "suspected_service": service,
            "fault_category": category,
            "root_cause": kw.pop("root_cause", "Payments DB pool exhausted by leaked connections"),
            "root_cause_refs": [evd],
            "summary": "s",
            "claims": [{"statement": "c", "evidence_refs": [evd]}],
            "confidence_inputs": {
                "independent_sources": 2,
                "mechanism_observed": True,
                "alternatives_contradicted": True,
            },
        }
    )
    return InvestigationRun(
        investigation_id=new_id(IdPrefix.INVESTIGATION),
        incident=Incident(
            incident_id="INC-2026-001",
            service="checkout",
            severity=Severity.CRITICAL,
            title="t",
            started_at=NOW,
        ),
        status=status,
        stop_reason="model_finished",
        window_start=NOW,
        window_end=NOW,
        diagnosis=diagnosis,
        started_at=NOW,
        finished_at=NOW,
        **kw,
    )


def test_every_fault_has_an_expectation() -> None:
    assert set(EXPECTED) == {
        "connection_leak",
        "bad_config",
        "slow_dependency",
        "service_outage",
        "cache_stampede",
    }


@pytest.mark.parametrize(
    ("run", "outcome"),
    [
        (run_with("payments", FaultCategory.RESOURCE_EXHAUSTION), "pass"),
        (run_with("Payments", FaultCategory.RESOURCE_EXHAUSTION), "pass"),
        (run_with("payments", FaultCategory.CONFIGURATION), "fail"),
        (run_with("gateway", FaultCategory.RESOURCE_EXHAUSTION), "fail"),
        (
            run_with("payments", FaultCategory.RESOURCE_EXHAUSTION, RunStatus.BUDGET_EXHAUSTED),
            "fail",
        ),
        (
            run_with(
                "payments",
                FaultCategory.RESOURCE_EXHAUSTION,
                RunStatus.INVALID_CITATIONS,
                citation_errors=["bad id"],
            ),
            "fail",
        ),
    ],
)
def test_score_connection_leak(run: InvestigationRun, outcome: str) -> None:
    result = score(run, "connection_leak", fault_id="flt_x")
    assert result.outcome == outcome
    assert result.mechanism_mentioned is True
    assert result.fault_id == "flt_x"


def test_normalize_service() -> None:
    assert normalize_service("Provider Mock") == "provider-mock"
    assert normalize_service("external payment provider") == "provider-mock"
    assert normalize_service("provider_mock") == "provider-mock"
    assert normalize_service(None) is None


def test_pass_rates_exclude_no_alert() -> None:
    base = {"expected_service": "x", "expected_category": "y", "started_at": NOW}
    results = [
        ScenarioResult(fault_type="connection_leak", outcome="pass", **base),
        ScenarioResult(fault_type="connection_leak", outcome="fail", **base),
        ScenarioResult(fault_type="connection_leak", outcome="no_alert", **base),
        ScenarioResult(fault_type="bad_config", outcome="pass", **base),
    ]
    assert pass_rates(results) == {"connection_leak": (1, 2), "bad_config": (1, 1)}


def alert(name: str, severity: str, active_at: str, state: str = "firing") -> dict[str, Any]:
    return {
        "labels": {"alertname": name, "severity": severity, "service": "checkout", "x": "drop me"},
        "annotations": {"summary": f"{name} fired"},
        "state": state,
        "activeAt": active_at,
        "value": "1e+00",
    }


def test_pick_alert_prefers_severity_then_time_and_skips_stale() -> None:
    not_before = datetime(2026, 12, 2, 16, 10, tzinfo=UTC)
    alerts = [
        alert("Old", "critical", "2026-12-02T15:00:00Z"),
        alert("Pending", "critical", "2026-12-02T16:11:00Z", state="pending"),
        alert("High", "high", "2026-12-02T16:11:00.123456789Z"),
        alert("Critical", "critical", "2026-12-02T16:12:00Z"),
    ]
    chosen = pick_alert(alerts, not_before)
    assert chosen is not None
    assert chosen["labels"]["alertname"] == "Critical"
    assert pick_alert(alerts[:2], not_before) is None


def test_incident_from_alert_carries_only_alert_facts(tmp_path: Path) -> None:
    counter = IncidentCounter(tmp_path / "counter.json")
    first, second = counter.next_id(NOW), counter.next_id(NOW)
    assert (first, second) == ("INC-2026-001", "INC-2026-002")

    incident = incident_from_alert(
        alert("CheckoutHighErrorRate", "critical", "2026-12-02T16:11:00.987654321Z"),
        first,
        {"checkout_error_ratio": 0.98},
    )
    assert incident.service == "checkout"
    assert incident.severity == Severity.CRITICAL
    assert incident.title == "CheckoutHighErrorRate fired"
    assert incident.started_at == parse_alert_time("2026-12-02T16:11:00.987654Z")
    assert incident.labels == {
        "alertname": "CheckoutHighErrorRate",
        "severity": "critical",
        "service": "checkout",
    }
    assert incident.metrics == {"checkout_error_ratio": 0.98}
