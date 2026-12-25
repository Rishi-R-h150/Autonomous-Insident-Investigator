from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from aii_core.config import Settings
from aii_core.ids import IdPrefix, new_id
from aii_schemas import (
    AgentFinding,
    Diagnosis,
    FaultCategory,
    Incident,
    InvestigationRun,
    RunStatus,
    Severity,
)

NOW = datetime(2026, 11, 28, 10, 30, tzinfo=UTC)


def test_settings_read_env_and_hide_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    monkeypatch.setenv("LLM_MAX_RETRIES", "5")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "low")
    s = Settings(_env_file=None)  # type: ignore[call-arg]
    assert s.gemini_api_key is not None
    assert s.gemini_api_key.get_secret_value() == "test-key-not-real"
    assert "test-key-not-real" not in repr(s)
    assert s.llm_max_retries == 5
    assert s.llm_reasoning_effort == "low"


def test_settings_reject_invalid_values(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_REASONING_EFFORT", "extreme")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_incident_validates_id_format() -> None:
    incident = Incident(
        incident_id="INC-2026-001",
        service="checkout",
        severity=Severity.CRITICAL,
        title="Checkout error rate 28%",
        started_at=NOW,
        metrics={"error_rate": 28.4, "p99_latency_s": 4.8},
    )
    assert incident.severity == "critical"
    with pytest.raises(ValidationError):
        Incident(
            incident_id="INC-1",
            service="checkout",
            severity=Severity.CRITICAL,
            title="x",
            started_at=NOW,
        )


def test_finding_requires_evidence_and_valid_refs() -> None:
    inv = new_id(IdPrefix.INVESTIGATION)
    evd = new_id(IdPrefix.EVIDENCE)
    finding = AgentFinding(
        investigation_id=inv,
        agent_name="logs",
        finding_type="error_pattern",
        summary="Connection pool exhausted in payments",
        evidence_refs=[evd],
        confidence=0.8,
    )
    assert finding.finding_id.startswith("fnd_")

    with pytest.raises(ValidationError):  # no evidence
        AgentFinding(
            investigation_id=inv,
            agent_name="logs",
            finding_type="error_pattern",
            summary="x",
            evidence_refs=[],
            confidence=0.5,
        )
    with pytest.raises(ValidationError):  # evidence ref with the wrong prefix
        AgentFinding(
            investigation_id=inv,
            agent_name="logs",
            finding_type="error_pattern",
            summary="x",
            evidence_refs=[inv],
            confidence=0.5,
        )
    with pytest.raises(ValidationError):  # confidence out of range
        AgentFinding(
            investigation_id=inv,
            agent_name="logs",
            finding_type="error_pattern",
            summary="x",
            evidence_refs=[evd],
            confidence=1.5,
        )


def _diagnosis(**overrides: object) -> dict[str, object]:
    evd = new_id(IdPrefix.EVIDENCE)
    data: dict[str, object] = {
        "incident_id": "INC-2026-001",
        "suspected_service": "payments",
        "fault_category": "resource_exhaustion",
        "root_cause": "Payments leaks DB connections",
        "root_cause_refs": [evd],
        "summary": "Pool exhausted",
        "claims": [{"statement": "Pool at 50/50", "evidence_refs": [evd]}],
        "confidence_inputs": {
            "independent_sources": 2,
            "mechanism_observed": True,
            "alternatives_contradicted": False,
        },
    }
    data.update(overrides)
    return data


def test_diagnosis_v2_validates_and_lists_citations() -> None:
    d = Diagnosis.model_validate(_diagnosis())
    assert d.fault_category == FaultCategory.RESOURCE_EXHAUSTION
    assert d.cited_ids() == set(d.root_cause_refs)
    assert d.alternatives == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"made_up_field": 1},
        {"claims": []},
        {"root_cause_refs": []},
        {"fault_category": "gremlins"},
        {"claims": [{"statement": "x", "evidence_refs": ["evd_not-an-id"]}]},
        {"claims": [{"statement": "x", "evidence_refs": []}]},
    ],
)
def test_diagnosis_rejects_bad_input(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Diagnosis.model_validate(_diagnosis(**overrides))


def test_investigation_run_round_trips() -> None:
    incident = Incident(
        incident_id="INC-2026-001",
        service="checkout",
        severity=Severity.CRITICAL,
        title="t",
        started_at=NOW,
    )
    run = InvestigationRun(
        investigation_id=new_id(IdPrefix.INVESTIGATION),
        incident=incident,
        status=RunStatus.COMPLETED,
        stop_reason="model_finished",
        window_start=NOW,
        window_end=NOW,
        diagnosis=Diagnosis.model_validate(_diagnosis()),
        started_at=NOW,
        finished_at=NOW,
    )
    again = InvestigationRun.model_validate_json(run.model_dump_json())
    assert again == run
    assert again.duration_s == 0
