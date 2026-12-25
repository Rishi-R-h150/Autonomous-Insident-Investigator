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
    investigation_id: InvestigationId
    source: EvidenceSource
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    query: str
    time_from: datetime
    time_to: datetime
    summary: str
    blob_uri: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0)
    truncated: bool = False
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


class FaultCategory(StrEnum):
    """What kind of failure the root cause is. The harness scores against this."""

    DEPENDENCY_LATENCY = "dependency_latency"
    """A downstream or external dependency got slow."""
    SERVICE_OUTAGE = "service_outage"
    """A service is down or failing every request."""
    RESOURCE_EXHAUSTION = "resource_exhaustion"
    """A pool, connections or memory got used up."""
    CACHE_FAILURE = "cache_failure"
    """Cache misses or a cache stampede."""
    CONFIGURATION = "configuration"
    """A bad configuration change."""
    UNKNOWN = "unknown"


class Claim(_Model):
    statement: str = Field(min_length=1)
    evidence_refs: list[EvidenceId] = Field(min_length=1)


class Alternative(_Model):
    hypothesis: str = Field(min_length=1)
    why_less_likely: str
    evidence_refs: list[EvidenceId] = Field(default_factory=list)


class ConfidenceInputs(_Model):
    """Inputs to the evidence-based confidence rubric. Recorded now, scored in Phase 4."""

    first_signal_at: datetime | None = None
    independent_sources: int = Field(ge=0, le=10)
    mechanism_observed: bool
    alternatives_contradicted: bool


class Diagnosis(_Model):
    """The structured result of an investigation. Every claim cites stored evidence."""

    incident_id: IncidentId
    suspected_service: str = Field(min_length=1)
    fault_category: FaultCategory
    root_cause: str = Field(min_length=1)
    root_cause_refs: list[EvidenceId] = Field(min_length=1)
    summary: str
    claims: list[Claim] = Field(min_length=1)
    alternatives: list[Alternative] = Field(default_factory=list)
    confidence_inputs: ConfidenceInputs
    limitations: list[str] = Field(default_factory=list)
    recommended_next_actions: list[str] = Field(default_factory=list)

    def cited_ids(self) -> set[str]:
        """Every evidence ID the diagnosis references."""
        ids = set(self.root_cause_refs)
        for claim in self.claims:
            ids.update(claim.evidence_refs)
        for alternative in self.alternatives:
            ids.update(alternative.evidence_refs)
        return ids


class RunStatus(StrEnum):
    COMPLETED = "completed"
    BUDGET_EXHAUSTED = "budget_exhausted"
    INVALID_CITATIONS = "invalid_citations"
    FAILED = "failed"


class ToolCallRecord(_Model):
    """One tool call the agent made, and what came back."""

    turn: int = Field(ge=1)
    name: str
    args: dict[str, Any] = Field(default_factory=dict)
    evidence_id: EvidenceId | None = None
    summary: str | None = None
    error: str | None = None
    truncated: bool = False
    duration_ms: float = Field(ge=0)


class RunUsage(_Model):
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    thinking_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    max_prompt_tokens: int = 0
    """The largest single prompt sent to the model during the run."""


class InvestigationRun(_Model):
    """The full record of one investigation: what it did, what it found, what it cost."""

    investigation_id: InvestigationId
    incident: Incident
    status: RunStatus
    stop_reason: str
    window_start: datetime
    window_end: datetime
    diagnosis: Diagnosis | None = None
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    evidence_ids: list[EvidenceId] = Field(default_factory=list)
    citation_errors: list[str] = Field(default_factory=list)
    notes: str | None = None
    """The agent's last free-text message before finalizing."""
    error: str | None = None
    usage: RunUsage = Field(default_factory=RunUsage)
    model: str | None = None
    started_at: datetime
    finished_at: datetime

    @property
    def duration_s(self) -> float:
        return (self.finished_at - self.started_at).total_seconds()
