"""Fault injector and deploy registry API (the sandbox's control plane).

Run: ``uvicorn --factory aii_sandbox.fault_injector.app:create_app``. The CLI (``faults``) talks to it.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import async_sessionmaker

from aii_sandbox.fault_injector.catalog import FAULTS, PAYMENTS_BASELINE, FaultContext
from aii_sandbox.fault_injector.registry import SERVICES, DeployRegistry, ServiceDirectory
from aii_sandbox.fault_injector.runner import (
    FaultConflictError,
    FaultError,
    FaultNotFoundError,
    FaultRunner,
    PrometheusHealth,
    UnknownFaultError,
)
from aii_sandbox.fault_injector.store import create_schema, make_engine
from aii_sandbox.telemetry import setup_telemetry

BASELINE_VERSION = os.environ.get("SERVICE_VERSION", "v1.8.1")


class StartFault(BaseModel):
    fault_type: str
    duration_s: int = Field(default=180, ge=10, le=3600)


class DeployBody(BaseModel):
    service: str
    version: str = Field(min_length=1)
    config: dict[str, Any] | None = None
    git_sha: str | None = None
    deployed_by: str = "manual"
    reason: str | None = None


def service_urls() -> dict[str, str]:
    urls = {}
    for service in SERVICES:
        key = service.upper().replace("-", "_") + "_URL"
        urls[service] = os.environ.get(key, f"http://{service}:8000")
    return urls


def create_app(
    *,
    database_url: str | None = None,
    services: ServiceDirectory | None = None,
    prometheus_url: str | None = None,
    stampede_interval_s: float = 1.0,
) -> FastAPI:
    setup_telemetry("fault-injector", BASELINE_VERSION)
    db_url = database_url or os.environ.get(
        "CONTROL_DATABASE_URL", "postgresql+asyncpg://shop:shop@shop-db:5432/control"
    )
    engine = make_engine(db_url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    directory = services or ServiceDirectory(service_urls())
    registry = DeployRegistry(
        sessions, directory, default_git_sha=os.environ.get("SANDBOX_GIT_SHA") or None
    )
    prom = prometheus_url if prometheus_url is not None else os.environ.get("PROMETHEUS_URL")
    runner = FaultRunner(
        sessions,
        FaultContext(directory, registry, stampede_interval_s=stampede_interval_s),
        health=PrometheusHealth(prom) if prom else None,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await create_schema(engine)
        await registry.seed_baseline(
            {
                s: (BASELINE_VERSION, dict(PAYMENTS_BASELINE) if s == "payments" else {})
                for s in SERVICES
            }
        )
        await runner.revert_orphans()
        yield
        await runner.shutdown()
        await directory.aclose()
        await engine.dispose()

    app = FastAPI(title="Sandbox fault injector", lifespan=lifespan)
    app.state.runner = runner
    app.state.registry = registry

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/faults/types")
    async def fault_types() -> list[dict[str, str]]:
        return [spec.summary() for spec in FAULTS.values()]

    @app.post("/faults", status_code=201)
    async def start_fault(body: StartFault) -> dict[str, Any]:
        try:
            row = await runner.start(body.fault_type, body.duration_s)
        except UnknownFaultError as exc:
            raise HTTPException(404, f"unknown fault type: {exc}; see /faults/types") from exc
        except FaultConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
        except FaultError as exc:
            raise HTTPException(502, str(exc)) from exc
        return row.to_dict()

    @app.get("/faults")
    async def list_faults(limit: int = Query(default=20, ge=1, le=500)) -> list[dict[str, Any]]:
        return [row.to_dict() for row in await runner.list_recent(limit)]

    @app.get("/faults/{fault_id}")
    async def get_fault(fault_id: str) -> dict[str, Any]:
        try:
            return (await runner.get(fault_id)).to_dict()
        except FaultNotFoundError as exc:
            raise HTTPException(404, "fault not found") from exc

    @app.post("/faults/{fault_id}/revert")
    async def revert_fault(fault_id: str) -> dict[str, Any]:
        try:
            return (await runner.revert(fault_id)).to_dict()
        except FaultNotFoundError as exc:
            raise HTTPException(404, "fault not found") from exc

    @app.get("/deployments")
    async def deployments(
        service: str | None = None, limit: int = Query(default=50, ge=1, le=500)
    ) -> list[dict[str, Any]]:
        return [row.to_dict() for row in await registry.history(service, limit)]

    @app.post("/deployments", status_code=201)
    async def deploy(body: DeployBody) -> dict[str, Any]:
        try:
            row = await registry.deploy(
                body.service,
                body.version,
                body.config,
                git_sha=body.git_sha,
                deployed_by=body.deployed_by,
                reason=body.reason,
            )
        except ValueError as exc:
            raise HTTPException(404, str(exc)) from exc
        except httpx.HTTPStatusError as exc:
            raise HTTPException(502, f"{body.service} rejected the deploy: {exc}") from exc
        except httpx.TransportError as exc:
            raise HTTPException(502, f"{body.service} is unreachable: {exc!r}") from exc
        return row.to_dict()

    return app
