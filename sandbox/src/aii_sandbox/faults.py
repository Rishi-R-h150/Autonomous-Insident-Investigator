"""Runtime fault switches and the simulated deploy hook every service exposes.

The fault injector flips these through ``/admin/*`` endpoints. Faults apply to
every route except ``/metrics``, ``/healthz`` and ``/admin``.
"""

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from pydantic import BaseModel, Field
from starlette.types import ASGIApp, Receive, Scope, Send

EXEMPT_PATHS = ("/metrics", "/healthz", "/admin")


@dataclass
class FaultState:
    latency_ms: int = 0
    latency_jitter_ms: int = 0
    error_rate: float = 0.0
    outage: bool = False

    def clear(self) -> None:
        self.latency_ms = 0
        self.latency_jitter_ms = 0
        self.error_rate = 0.0
        self.outage = False

    @property
    def active(self) -> bool:
        return bool(self.latency_ms or self.error_rate or self.outage)


@dataclass
class DeployState:
    version: str
    config: dict[str, Any] = field(default_factory=dict)


class FaultUpdate(BaseModel):
    latency_ms: int = Field(default=0, ge=0, le=60_000)
    latency_jitter_ms: int = Field(default=0, ge=0, le=10_000)
    error_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    outage: bool = False


class DeployRequest(BaseModel):
    version: str = Field(min_length=1)
    config: dict[str, Any] = Field(default_factory=dict)


DeployHook = Callable[[DeployState], Awaitable[None]]


class FaultMiddleware:
    """Applies the current fault state before the request reaches the handler."""

    def __init__(self, app: ASGIApp, state: FaultState, rng: random.Random | None = None) -> None:
        self.app = app
        self.state = state
        self.rng = rng or random.Random()  # noqa: S311 - simulation, not crypto

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(EXEMPT_PATHS):
            await self.app(scope, receive, send)
            return
        state = self.state
        if state.outage:
            await _send_json(send, 503, {"detail": "service unavailable"})
            return
        if state.latency_ms:
            jitter = self.rng.uniform(0, state.latency_jitter_ms) if state.latency_jitter_ms else 0
            await asyncio.sleep((state.latency_ms + jitter) / 1000)
        if state.error_rate and self.rng.random() < state.error_rate:
            await _send_json(send, 500, {"detail": "internal error"})
            return
        await self.app(scope, receive, send)


async def _send_json(send: Send, status: int, body: dict[str, Any]) -> None:
    data = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": data})


def describe(state: FaultState) -> dict[str, Any]:
    return {**asdict(state), "active": state.active}
