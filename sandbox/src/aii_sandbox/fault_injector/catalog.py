"""The five starter faults, with how to apply and revert each, and their ground truth."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from aii_sandbox.fault_injector.registry import DeployRegistry, ServiceDirectory

log = logging.getLogger("fault-injector")

PAYMENTS_BASELINE: dict[str, Any] = {"pool_size": 50, "leak_connections": False}


@dataclass
class FaultContext:
    services: ServiceDirectory
    registry: DeployRegistry
    background: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    stampede_interval_s: float = 1.0


Apply = Callable[[FaultContext, str], Awaitable[dict[str, Any]]]
Revert = Callable[[FaultContext, str, dict[str, Any]], Awaitable[None]]


@dataclass(frozen=True)
class FaultSpec:
    fault_type: str
    target_service: str
    description: str
    expected_root_cause: str
    apply: Apply
    revert: Revert

    def summary(self) -> dict[str, str]:
        return {
            "fault_type": self.fault_type,
            "target_service": self.target_service,
            "description": self.description,
        }


# --- slow dependency ---------------------------------------------------------


async def _slow_apply(ctx: FaultContext, _: str) -> dict[str, Any]:
    await ctx.services.admin(
        "provider-mock", "PUT", "/faults", {"latency_ms": 4000, "latency_jitter_ms": 500}
    )
    return {"latency_ms": 4000, "latency_jitter_ms": 500}


async def _slow_revert(ctx: FaultContext, _: str, __: dict[str, Any]) -> None:
    await ctx.services.admin("provider-mock", "DELETE", "/faults")


# --- service outage ----------------------------------------------------------


async def _outage_apply(ctx: FaultContext, _: str) -> dict[str, Any]:
    await ctx.services.admin("inventory", "PUT", "/faults", {"outage": True})
    return {"outage": True}


async def _outage_revert(ctx: FaultContext, _: str, __: dict[str, Any]) -> None:
    await ctx.services.admin("inventory", "DELETE", "/faults")


# --- payments deploys (connection leak, bad config) ----------------------------


async def _payments_deploy(
    ctx: FaultContext, version: str, changes: dict[str, Any], reason: str
) -> dict[str, Any]:
    previous = await ctx.registry.latest("payments")
    base_version = previous.version if previous else "v1.8.1"
    base_config = dict(previous.config) if previous else dict(PAYMENTS_BASELINE)
    deployment = await ctx.registry.deploy(
        "payments",
        version,
        {**base_config, **changes},
        deployed_by="ci-pipeline",
        reason=reason,
    )
    return {
        "deployment_id": deployment.id,
        "deployed_version": version,
        "config_diff": deployment.config_diff,
        "rollback_to": {"version": base_version, "config": base_config},
    }


async def _payments_rollback(ctx: FaultContext, _: str, details: dict[str, Any]) -> None:
    target = details["rollback_to"]
    await ctx.registry.deploy(
        "payments",
        target["version"],
        target["config"],
        deployed_by="oncall",
        reason=f"Rollback {details['deployed_version']}",
    )


async def _leak_apply(ctx: FaultContext, _: str) -> dict[str, Any]:
    return await _payments_deploy(
        ctx,
        "v1.9.0",
        {"leak_connections": True},
        "Release 1.9.0: refactor payment session handling",
    )


async def _bad_config_apply(ctx: FaultContext, _: str) -> dict[str, Any]:
    return await _payments_deploy(
        ctx,
        "v1.8.2",
        {"pool_size": 2},
        "Lower payments DB pool size to reduce Postgres connection usage",
    )


# --- cache stampede ----------------------------------------------------------


async def _flush_loop(ctx: FaultContext) -> None:
    while True:
        try:
            await ctx.services.admin("cart", "POST", "/cache/flush")
        except Exception as exc:
            log.warning("cache flush failed: %s", exc)
        await asyncio.sleep(ctx.stampede_interval_s)


async def _stampede_apply(ctx: FaultContext, fault_id: str) -> dict[str, Any]:
    ctx.background[fault_id] = asyncio.create_task(_flush_loop(ctx))
    return {"flush_interval_s": ctx.stampede_interval_s}


async def _stampede_revert(ctx: FaultContext, fault_id: str, _: dict[str, Any]) -> None:
    task = ctx.background.pop(fault_id, None)
    if task is not None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


FAULTS: dict[str, FaultSpec] = {
    spec.fault_type: spec
    for spec in [
        FaultSpec(
            "slow_dependency",
            "provider-mock",
            "The external payment provider answers ~4 s slower.",
            "The external payment provider (provider-mock) slowed to ~4 s per charge. Payments "
            "waits on it, so payment and checkout latency rise. No deploy is involved.",
            _slow_apply,
            _slow_revert,
        ),
        FaultSpec(
            "service_outage",
            "inventory",
            "Inventory returns 503 for every request.",
            "The inventory service is down and returns 503. Orders cannot reserve stock, so "
            "checkouts fail, and the cart cannot refill its catalog cache.",
            _outage_apply,
            _outage_revert,
        ),
        FaultSpec(
            "connection_leak",
            "payments",
            "Deploys payments v1.9.0, which never returns a DB connection per charge.",
            "Payments deploy v1.9.0 leaks database connections. The pool (50) is exhausted, "
            "charges time out acquiring a connection, and checkouts fail. Fix: roll back.",
            _leak_apply,
            _payments_rollback,
        ),
        FaultSpec(
            "cache_stampede",
            "cart",
            "Flushes the cart's Redis catalog cache every second under load.",
            "Cart's Redis catalog cache is flushed repeatedly. Every request misses and fetches "
            "from inventory, whose limited lookup capacity queues, so cart and checkout slow down.",
            _stampede_apply,
            _stampede_revert,
        ),
        FaultSpec(
            "bad_config",
            "payments",
            "Deploys payments v1.8.2 with the DB pool cut from 50 to 2.",
            "Payments deploy v1.8.2 cut the DB pool size from 50 to 2. Under load, charges queue "
            "for a connection, so payment and checkout latency rise about 4x. Fix: roll back or "
            "restore pool_size=50.",
            _bad_config_apply,
            _payments_rollback,
        ),
    ]
}
