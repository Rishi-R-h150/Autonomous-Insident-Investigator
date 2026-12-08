"""FastAPI gateway. In Phase 0 it only exposes health checks."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from importlib.metadata import version
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from aii_api.health import CheckResult, check_postgres, check_redis
from aii_core import configure_logging, get_logger, get_settings

Check = Callable[[], Awaitable[CheckResult]]


def create_app(checks: list[Check] | None = None) -> FastAPI:
    settings = get_settings()
    log = get_logger("api")
    dependency_checks: list[Check] = checks or [
        lambda: check_postgres(settings.database_url),
        lambda: check_redis(settings.redis_url),
    ]

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        configure_logging(settings.log_level, json=settings.log_json)
        log.info("api.start", env=settings.app_env)
        yield
        log.info("api.stop")

    app = FastAPI(
        title="Autonomous Incident Investigator",
        version=version("aii-api"),
        lifespan=lifespan,
    )

    @app.get("/healthz", tags=["health"])
    async def healthz() -> dict[str, str]:
        """Liveness: the process is up."""
        return {"status": "ok"}

    @app.get("/readyz", tags=["health"])
    async def readyz() -> JSONResponse:
        """Readiness: every dependency answers."""
        results = await asyncio.gather(*(check() for check in dependency_checks))
        ready = all(r.ok for r in results)
        body = {
            "status": "ok" if ready else "unavailable",
            "checks": {r.name: r.detail for r in results},
        }
        if not ready:
            log.warning("api.not_ready", checks=body["checks"])
        return JSONResponse(body, status_code=200 if ready else 503)

    @app.post("/api/v1/alerts/prometheus", status_code=202, tags=["alerts"])
    async def prometheus_alerts(payload: dict[str, Any]) -> dict[str, Any]:
        """Alertmanager webhook. Phase 1 stub: logs alerts; Phase 3 creates incidents."""
        alerts = payload.get("alerts") or []
        for alert in alerts:
            labels = alert.get("labels", {})
            log.info(
                "alert.received",
                alertname=labels.get("alertname"),
                service=labels.get("service"),
                severity=labels.get("severity"),
                status=alert.get("status"),
                starts_at=alert.get("startsAt"),
                fingerprint=alert.get("fingerprint"),
            )
        return {"received": len(alerts)}

    return app


app = create_app()
