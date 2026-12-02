"""Typed messages every module shares.

Agents never exchange free text. They exchange these objects, and they cite
raw data by ``evidence_id`` instead of copying it into a prompt.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Any

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from aii_core.ids import IdPrefix, is_valid_id, is_valid_incident_id, new_id


def _prefixed(prefix: IdPrefix) -> AfterValidator:
    def check(value: str) -> str:
        if not is_valid_id(value, prefix):
            raise ValueError(f"expected a '{prefix.value}_<ULID>' id, got {value!r}")
        return value

    return AfterValidator(check)


def _incident(value: str) -> str:
    if not is_valid_incident_id(value):
        raise ValueError(f"expected an 'INC-YYYY-NNN' id, got {value!r}")
    return value


IncidentId = Annotated[str, AfterValidator(_incident)]
InvestigationId = Annotated[str, _prefixed(IdPrefix.INVESTIGATION)]
TaskId = Annotated[str, _prefixed(IdPrefix.TASK)]
FindingId = Annotated[str, _prefixed(IdPrefix.FINDING)]
EvidenceId = Annotated[str, _prefixed(IdPrefix.EVIDENCE)]
Confidence = Annotated[float, Field(ge=0.0, le=1.0)]


def _now() -> datetime:
    return datetime.now(UTC)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class Incident(_Model):
    """A production problem, as received from an alert or a person."""

    incident_id: IncidentId
    service: str = Field(min_length=1)
    severity: Severity
    title: str = Field(min_length=1)
    started_at: datetime
    metrics: dict[str, float] = Field(default_factory=dict)
    labels: dict[str, str] = Field(default_factory=dict)


class EvidenceSource(StrEnum):
    METRICS = "metrics"
    LOGS = "logs"
    TRACES = "traces"
    DEPLOYMENTS = "deployments"
    KUBERNETES = "kubernetes"
    MEMORY = "memory"


class Evidence(_Model):
    """A pointer to a stored raw tool result. The payload itself lives in blob storage."""

    evidence_id: EvidenceId = Field(default_factory=lambda: new_id(IdPrefix.EVIDENCE))
    source: EvidenceSource
    query: str
    time_from: datetime
    time_to: datetime
    summary: str
    blob_uri: str | None = None
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    created_at: datetime = Field(default_factory=_now)


class AgentTask(_Model):
    """A typed assignment from the supervisor to one specialist agent."""

    task_id: TaskId = Field(default_factory=lambda: new_id(IdPrefix.TASK))
    investigation_id: InvestigationId
    agent_name: str
    question: str
    time_from: datetime
    time_to: datetime
    params: dict[str, Any] = Field(default_factory=dict)


class AgentFinding(_Model):
    """What a specialist agent found, with references to its evidence."""

    finding_id: FindingId = Field(default_factory=lambda: new_id(IdPrefix.FINDING))
    investigation_id: InvestigationId
    agent_name: str
    finding_type: str
    summary: str
    evidence_refs: list[EvidenceId] = Field(min_length=1)
    observed_at: datetime | None = None
    confidence: Confidence
    limitations: list[str] = Field(default_factory=list)
    recommended_next_actions: list[str] = Field(default_factory=list)


class Diagnosis(_Model):
    """The structured result of an investigation."""

    incident_id: IncidentId
    root_cause: str
    summary: str
    evidence_refs: list[EvidenceId] = Field(min_length=1)
    alternatives: list[str] = Field(default_factory=list)
    recommended_next_actions: list[str] = Field(default_factory=list)
