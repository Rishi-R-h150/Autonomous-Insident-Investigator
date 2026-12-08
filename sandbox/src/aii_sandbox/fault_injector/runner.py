"""Runs one fault at a time: apply, auto-revert after a duration, then check recovery."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aii_sandbox.fault_injector.catalog import FAULTS, FaultContext
from aii_sandbox.fault_injector.store import FaultInjection, utcnow

log = logging.getLogger("fault-injector")

HealthCheck = Callable[[], Awaitable[bool]]


class FaultError(Exception):
    pass


class UnknownFaultError(FaultError):
    pass


class FaultConflictError(FaultError):
    pass


class FaultNotFoundError(FaultError):
    pass


CHECKOUT_ERROR_RATIO = (
    '(sum(rate(http_requests_total{service="gateway",route="/checkout",status=~"5.."}[1m]))'
    " or vector(0))"
    ' / sum(rate(http_requests_total{service="gateway",route="/checkout"}[1m]))'
)
CHECKOUT_P99 = (
    "histogram_quantile(0.99, sum by (le) (rate("
    'http_request_duration_seconds_bucket{service="gateway",route="/checkout"}[1m])))'
)


class PrometheusHealth:
    """Healthy when checkout errors are under 2% and checkout p99 is under 1.5 s."""

    def __init__(self, url: str, client: httpx.AsyncClient | None = None) -> None:
        self.url = url.rstrip("/")
        self.client = client or httpx.AsyncClient(timeout=5.0)

    async def _scalar(self, query: str) -> float | None:
        response = await self.client.get(f"{self.url}/api/v1/query", params={"query": query})
        response.raise_for_status()
        result = response.json()["data"]["result"]
        if not result:
            return None
        value = float(result[0]["value"][1])
        return None if math.isnan(value) else value

    async def __call__(self) -> bool:
        errors = await self._scalar(CHECKOUT_ERROR_RATIO)
        p99 = await self._scalar(CHECKOUT_P99)
        if errors is None or p99 is None:
            return False  # no traffic yet
        return errors < 0.02 and p99 < 1.5


class FaultRunner:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        ctx: FaultContext,
        *,
        health: HealthCheck | None = None,
        recovery_timeout_s: float = 300.0,
        recovery_poll_s: float = 10.0,
    ) -> None:
        self.sessions = sessions
        self.ctx = ctx
        self.health = health
        self.recovery_timeout_s = recovery_timeout_s
        self.recovery_poll_s = recovery_poll_s
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self._timers: dict[str, asyncio.Task[None]] = {}

    def _spawn(self, coro: Awaitable[None]) -> asyncio.Task[None]:
        task: asyncio.Task[None] = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def get(self, fault_id: str) -> FaultInjection:
        async with self.sessions() as session:
            row = await session.get(FaultInjection, fault_id)
        if row is None:
            raise FaultNotFoundError(fault_id)
        return row

    async def list_recent(self, limit: int = 50) -> list[FaultInjection]:
        async with self.sessions() as session:
            rows = await session.scalars(
                select(FaultInjection).order_by(FaultInjection.started_at.desc()).limit(limit)
            )
            return list(rows.all())

    async def active(self) -> FaultInjection | None:
        async with self.sessions() as session:
            return await session.scalar(
                select(FaultInjection).where(FaultInjection.status == "active").limit(1)
            )

    async def start(self, fault_type: str, duration_s: int) -> FaultInjection:
        spec = FAULTS.get(fault_type)
        if spec is None:
            raise UnknownFaultError(fault_type)
        async with self._lock:
            current = await self.active()
            if current is not None:
                raise FaultConflictError(f"{current.fault_type} ({current.id}) is still active")
            row = FaultInjection(
                id=f"flt_{uuid.uuid4().hex[:12]}",
                fault_type=spec.fault_type,
                target_service=spec.target_service,
                status="applying",
                expected_root_cause=spec.expected_root_cause,
                duration_s=duration_s,
                started_at=utcnow(),
            )
            async with self.sessions() as session:
                session.add(row)
                await session.commit()
            try:
                details = await spec.apply(self.ctx, row.id)
            except Exception as exc:
                log.exception("applying %s failed", fault_type)
                await self._update(row.id, status="failed", ended_at=utcnow(), error=repr(exc))
                raise FaultError(f"could not apply {fault_type}: {exc}") from exc
            row = await self._update(row.id, status="active", details=details)
            log.info("fault started: %s %s for %ds", row.id, fault_type, duration_s)
            self._timers[row.id] = self._spawn(self._auto_revert(row.id, duration_s))
            return row

    async def revert(self, fault_id: str, *, reason: str = "manual") -> FaultInjection:
        async with self._lock:
            row = await self.get(fault_id)
            if row.status != "active":
                return row
            spec = FAULTS[row.fault_type]
            try:
                await spec.revert(self.ctx, row.id, row.details)
            except Exception as exc:
                log.exception("reverting %s failed", row.id)
                return await self._update(row.id, error=f"revert failed: {exc!r}")
            row = await self._update(
                row.id, status="reverted", ended_at=utcnow(), recovery_status="checking"
            )
            log.info("fault reverted (%s): %s %s", reason, row.id, row.fault_type)
        timer = self._timers.pop(fault_id, None)
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()
        self._spawn(self._check_recovery(fault_id))
        return row

    async def revert_orphans(self) -> int:
        """Revert faults left active by a previous process."""
        reverted = 0
        async with self.sessions() as session:
            rows = await session.scalars(
                select(FaultInjection).where(FaultInjection.status.in_(["active", "applying"]))
            )
            orphans = list(rows.all())
        for row in orphans:
            if row.status == "applying":
                await self._update(row.id, status="failed", ended_at=utcnow(), error="interrupted")
                continue
            await self.revert(row.id, reason="restart")
            reverted += 1
        return reverted

    async def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        for task in list(self.ctx.background.values()):
            task.cancel()
        await asyncio.gather(*self._tasks, *self.ctx.background.values(), return_exceptions=True)

    async def _auto_revert(self, fault_id: str, duration_s: int) -> None:
        await asyncio.sleep(duration_s)
        with contextlib.suppress(FaultNotFoundError):
            await self.revert(fault_id, reason="duration elapsed")

    async def _check_recovery(self, fault_id: str) -> None:
        if self.health is None:
            await self._update(fault_id, recovery_status="skipped")
            return
        deadline = utcnow() + timedelta(seconds=self.recovery_timeout_s)
        while utcnow() < deadline:
            await asyncio.sleep(self.recovery_poll_s)
            try:
                healthy = await self.health()
            except Exception as exc:
                log.warning("recovery check failed: %s", exc)
                continue
            if healthy:
                await self._update(fault_id, recovery_status="recovered", recovered_at=utcnow())
                log.info("system recovered after %s", fault_id)
                return
        await self._update(fault_id, recovery_status="not_recovered")
        log.warning("system did not recover within %ss after %s", self.recovery_timeout_s, fault_id)

    async def _update(self, fault_id: str, **values: object) -> FaultInjection:
        async with self.sessions() as session:
            row = await session.get(FaultInjection, fault_id)
            if row is None:
                raise FaultNotFoundError(fault_id)
            for key, value in values.items():
                setattr(row, key, value)
            await session.commit()
            await session.refresh(row)
            return row
