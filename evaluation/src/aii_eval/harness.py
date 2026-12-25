"""Run one evaluation scenario: inject a fault, wait for an alert, investigate, score.

Ground truth (the fault record) is read only after the investigation has finished.
The fault is always reverted, even if the agent crashes or you press Ctrl+C.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from aii_eval.incidents import IncidentCounter, incident_from_alert, pick_alert
from aii_eval.scoring import EXPECTED, ScenarioResult, score
from aii_schemas import Incident, InvestigationRun

log = logging.getLogger("aii.eval")

CHECKOUT_ERRORS = (
    '(sum(rate(http_requests_total{service="gateway",route="/checkout",status=~"5.."}[1m]))'
    ' or vector(0)) / sum(rate(http_requests_total{service="gateway",route="/checkout"}[1m]))'
)
CHECKOUT_P99 = (
    "histogram_quantile(0.99, sum by (le) (rate("
    'http_request_duration_seconds_bucket{service="gateway",route="/checkout"}[1m])))'
)

Investigate = Callable[[Incident], Awaitable[InvestigationRun]]


class HarnessError(Exception):
    pass


class Harness:
    def __init__(
        self,
        *,
        injector_url: str,
        prometheus_url: str,
        investigate: Investigate,
        state_dir: Path,
        alert_timeout_s: float = 240,
        recovery_timeout_s: float = 330,
        poll_s: float = 5,
    ) -> None:
        self.injector_url = injector_url.rstrip("/")
        self.prometheus_url = prometheus_url.rstrip("/")
        self.investigate = investigate
        self.counter = IncidentCounter(state_dir / "incident_counter.json")
        self.alert_timeout_s = alert_timeout_s
        self.recovery_timeout_s = recovery_timeout_s
        self.poll_s = poll_s
        self.http = httpx.AsyncClient(timeout=30)

    async def aclose(self) -> None:
        await self.http.aclose()

    async def _prom(self, query: str) -> float | None:
        r = await self.http.get(f"{self.prometheus_url}/api/v1/query", params={"query": query})
        r.raise_for_status()
        result = r.json()["data"]["result"]
        if not result:
            return None
        value = float(result[0]["value"][1])
        return None if math.isnan(value) else value

    async def checkout_snapshot(self) -> dict[str, float]:
        errors, p99 = await self._prom(CHECKOUT_ERRORS), await self._prom(CHECKOUT_P99)
        snapshot = {}
        if errors is not None:
            snapshot["checkout_error_ratio"] = round(errors, 4)
        if p99 is not None:
            snapshot["checkout_p99_seconds"] = round(p99, 3)
        return snapshot

    async def wait_healthy(self, timeout_s: float = 300) -> None:
        deadline = asyncio.get_running_loop().time() + timeout_s
        while True:
            faults = (
                await self.http.get(f"{self.injector_url}/faults", params={"limit": 5})
            ).json()
            active = [f for f in faults if f["status"] in ("active", "applying")]
            snap = await self.checkout_snapshot()
            healthy = (
                not active
                and snap.get("checkout_error_ratio", 1) < 0.02
                and snap.get("checkout_p99_seconds", 99) < 1.5
            )
            if healthy:
                return
            if asyncio.get_running_loop().time() > deadline:
                raise HarnessError(f"shop not healthy before the scenario: {snap}, active={active}")
            await asyncio.sleep(self.poll_s)

    async def wait_alert(self, not_before: datetime) -> dict[str, Any] | None:
        deadline = asyncio.get_running_loop().time() + self.alert_timeout_s
        while asyncio.get_running_loop().time() < deadline:
            r = await self.http.get(f"{self.prometheus_url}/api/v1/alerts")
            alert = pick_alert(r.json()["data"]["alerts"], not_before)
            if alert is not None:
                return alert
            await asyncio.sleep(self.poll_s)
        return None

    async def revert_and_recover(self, fault_id: str) -> dict[str, Any]:
        await self.http.post(f"{self.injector_url}/faults/{fault_id}/revert")
        deadline = asyncio.get_running_loop().time() + self.recovery_timeout_s
        record: dict[str, Any] = {}
        while asyncio.get_running_loop().time() < deadline:
            record = (await self.http.get(f"{self.injector_url}/faults/{fault_id}")).json()
            if record.get("recovery_status") in ("recovered", "not_recovered", "skipped"):
                break
            await asyncio.sleep(self.poll_s)
        return record

    async def run_scenario(self, fault_type: str, duration_s: int = 240) -> ScenarioResult:
        if fault_type not in EXPECTED:
            raise HarnessError(f"no ground-truth mapping for {fault_type!r}")
        expected = EXPECTED[fault_type]
        started = datetime.now(UTC)
        base = {
            "fault_type": fault_type,
            "expected_service": expected.service,
            "expected_category": expected.category.value,
            "started_at": started,
        }
        await self.wait_healthy()
        r = await self.http.post(
            f"{self.injector_url}/faults", json={"fault_type": fault_type, "duration_s": duration_s}
        )
        if r.status_code != 201:
            raise HarnessError(f"could not start {fault_type}: {r.status_code} {r.text}")
        fault = r.json()
        fault_id = fault["id"]
        log.info("scenario %s: fault %s started", fault_type, fault_id)
        try:
            not_before = datetime.fromisoformat(fault["started_at"]) - timedelta(seconds=5)
            alert = await self.wait_alert(not_before)
            if alert is None:
                return ScenarioResult(outcome="no_alert", fault_id=fault_id, **base)
            incident = incident_from_alert(
                alert, self.counter.next_id(started), await self.checkout_snapshot()
            )
            log.info(
                "scenario %s: alert %s -> incident %s",
                fault_type,
                alert["labels"].get("alertname"),
                incident.incident_id,
            )
            try:
                run = await self.investigate(incident)
            except Exception as exc:
                log.exception("investigation crashed")
                return ScenarioResult(
                    outcome="error",
                    fault_id=fault_id,
                    incident_id=incident.incident_id,
                    alert=alert["labels"].get("alertname"),
                    error=f"{type(exc).__name__}: {exc}",
                    **base,
                )
        finally:
            await self.revert_and_recover(fault_id)
        return score(run, fault_type, fault_id=fault_id, alert=alert["labels"].get("alertname"))
