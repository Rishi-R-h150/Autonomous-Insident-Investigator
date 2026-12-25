"""Turn a firing Prometheus alert into an ``Incident``, with no ground truth in it."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aii_core.ids import incident_id
from aii_schemas import Incident, Severity

_SEVERITY = {
    "critical": Severity.CRITICAL,
    "high": Severity.HIGH,
    "warning": Severity.MEDIUM,
    "medium": Severity.MEDIUM,
    "low": Severity.LOW,
}
SEVERITY_RANK = {"critical": 0, "high": 1, "warning": 2, "medium": 2, "low": 3}


class IncidentCounter:
    """Hands out INC-YYYY-NNN numbers, persisted in a small JSON file."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def next_id(self, now: datetime) -> str:
        counts: dict[str, int] = {}
        if self.path.exists():
            counts = json.loads(self.path.read_text())
        year = str(now.year)
        counts[year] = counts.get(year, 0) + 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(counts))
        return incident_id(now.year, counts[year])


def parse_alert_time(value: str) -> datetime:
    # Prometheus gives nanosecond precision; Python takes microseconds.
    text = value.replace("Z", "+00:00")
    head, dot, rest = text.partition(".")
    if dot:
        frac, sep, tz = rest.partition("+") if "+" in rest else rest.partition("-")
        text = f"{head}.{frac[:6]}{sep}{tz}"
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def pick_alert(alerts: list[dict[str, Any]], not_before: datetime) -> dict[str, Any] | None:
    """The most severe, then earliest, firing alert that started after ``not_before``."""
    firing = [
        a
        for a in alerts
        if a.get("state") == "firing" and parse_alert_time(a["activeAt"]) >= not_before
    ]
    if not firing:
        return None
    return min(
        firing,
        key=lambda a: (
            SEVERITY_RANK.get(a.get("labels", {}).get("severity", "low"), 9),
            parse_alert_time(a["activeAt"]),
        ),
    )


def incident_from_alert(
    alert: dict[str, Any], incident_number: str, metrics: dict[str, float]
) -> Incident:
    labels: dict[str, str] = alert.get("labels", {})
    annotations: dict[str, str] = alert.get("annotations", {})
    return Incident(
        incident_id=incident_number,
        service=labels.get("service", "unknown"),
        severity=_SEVERITY.get(labels.get("severity", ""), Severity.MEDIUM),
        title=annotations.get("summary") or labels.get("alertname", "Alert fired"),
        started_at=parse_alert_time(alert["activeAt"]),
        metrics=metrics,
        labels={k: v for k, v in labels.items() if k in ("alertname", "severity", "service")},
    )
