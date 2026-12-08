"""Builds a sandbox service with telemetry, metrics, faults and admin endpoints."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import Response
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from aii_sandbox.faults import (
    DeployHook,
    DeployRequest,
    DeployState,
    FaultMiddleware,
    FaultState,
    FaultUpdate,
    describe,
)
from aii_sandbox.metrics import (
    HTTP_CLIENT_DURATION,
    HTTP_CLIENT_REQUESTS,
    MetricsMiddleware,
    set_version,
)
from aii_sandbox.telemetry import setup_telemetry, telemetry_enabled


class DownstreamError(Exception):
    """A call to another service failed or timed out."""

    def __init__(self, target: str, status: int | None, detail: str) -> None:
        super().__init__(f"{target}: {detail}")
        self.target = target
        self.status = status
        self.detail = detail

    @property
    def timed_out(self) -> bool:
        return self.status is None and "timed out" in self.detail


class ServiceClient:
    """HTTP client for one downstream service, with client-side metrics."""

    def __init__(self, service: str, target: str, base_url: str, timeout_s: float) -> None:
        self.service = service
        self.target = target
        self._client = httpx.AsyncClient(base_url=base_url, timeout=timeout_s)

    async def request(self, method: str, path: str, **kwargs: Any) -> Any:
        started = time.perf_counter()
        status = "error"
        try:
            response = await self._client.request(method, path, **kwargs)
            status = str(response.status_code)
        except httpx.TimeoutException as exc:
            status = "timeout"
            raise DownstreamError(self.target, None, "request timed out") from exc
        except httpx.TransportError as exc:
            raise DownstreamError(self.target, None, f"connection failed: {exc!r}") from exc
        finally:
            HTTP_CLIENT_REQUESTS.labels(self.service, self.target, status).inc()
            HTTP_CLIENT_DURATION.labels(self.service, self.target).observe(
                time.perf_counter() - started
            )
        if response.status_code >= 400:
            raise DownstreamError(self.target, response.status_code, f"HTTP {response.status_code}")
        return response.json()

    async def aclose(self) -> None:
        await self._client.aclose()


@dataclass
class ServiceContext:
    name: str
    faults: FaultState
    deploy: DeployState
    log: logging.Logger
    clients: dict[str, ServiceClient] = field(default_factory=dict)

    def client(self, target: str) -> ServiceClient:
        return self.clients[target]


def env_url(target: str) -> str:
    key = target.upper().replace("-", "_") + "_URL"
    return os.environ.get(key, f"http://{target}:8000")


def create_service(
    name: str,
    *,
    default_config: dict[str, Any] | None = None,
    downstream: dict[str, float] | None = None,
    on_deploy: DeployHook | None = None,
    lifespan: Callable[[ServiceContext], AbstractAsyncContextManager[None]] | None = None,
) -> tuple[FastAPI, ServiceContext]:
    """Create a service app.

    ``downstream`` maps target service names to client timeouts in seconds.
    ``on_deploy`` runs when ``/admin/deploy`` changes the version or config.
    """
    version = os.environ.get("SERVICE_VERSION", "v1.8.1")
    setup_telemetry(name, version)
    ctx = ServiceContext(
        name=name,
        faults=FaultState(),
        deploy=DeployState(version=version, config=dict(default_config or {})),
        log=logging.getLogger(name),
    )
    set_version(name, version)

    @asynccontextmanager
    async def app_lifespan(_: FastAPI) -> AsyncIterator[None]:
        for target, timeout_s in (downstream or {}).items():
            ctx.clients[target] = ServiceClient(name, target, env_url(target), timeout_s)
        ctx.log.info("service started: version=%s config=%s", version, ctx.deploy.config)
        try:
            if lifespan is not None:
                async with lifespan(ctx):
                    yield
            else:
                yield
        finally:
            for client in ctx.clients.values():
                await client.aclose()

    app = FastAPI(title=f"shop-{name}", lifespan=app_lifespan)
    app.add_middleware(FaultMiddleware, state=ctx.faults)
    app.add_middleware(MetricsMiddleware, service=name, routes=app.router.routes)
    if telemetry_enabled():
        FastAPIInstrumentor.instrument_app(app, excluded_urls="metrics,healthz,admin")

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "service": name, "version": ctx.deploy.version}

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    app.include_router(_admin_router(ctx, on_deploy))
    return app, ctx


def _admin_router(ctx: ServiceContext, on_deploy: DeployHook | None) -> APIRouter:
    router = APIRouter(prefix="/admin", tags=["admin"])

    @router.get("/faults")
    async def get_faults() -> dict[str, Any]:
        return describe(ctx.faults)

    @router.put("/faults")
    async def set_faults(update: FaultUpdate) -> dict[str, Any]:
        ctx.faults.latency_ms = update.latency_ms
        ctx.faults.latency_jitter_ms = update.latency_jitter_ms
        ctx.faults.error_rate = update.error_rate
        ctx.faults.outage = update.outage
        return describe(ctx.faults)

    @router.delete("/faults")
    async def clear_faults() -> dict[str, Any]:
        ctx.faults.clear()
        return describe(ctx.faults)

    @router.get("/deploy")
    async def get_deploy() -> dict[str, Any]:
        return {"version": ctx.deploy.version, "config": ctx.deploy.config}

    @router.post("/deploy")
    async def deploy(request: DeployRequest) -> dict[str, Any]:
        new_state = DeployState(version=request.version, config=request.config)
        if on_deploy is not None:
            try:
                await on_deploy(new_state)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
        previous = ctx.deploy.version
        ctx.deploy = new_state
        set_version(ctx.name, request.version)
        ctx.log.info(
            "deployment applied: %s -> %s config=%s", previous, request.version, request.config
        )
        return {"version": ctx.deploy.version, "config": ctx.deploy.config}

    return router
