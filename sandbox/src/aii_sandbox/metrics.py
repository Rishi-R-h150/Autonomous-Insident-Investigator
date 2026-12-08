"""Prometheus metrics shared by every sandbox service.

Prometheus scrapes each service's ``/metrics`` endpoint directly, so metric
names are fixed and easy to query:

- ``http_requests_total{service,route,method,status}``
- ``http_request_duration_seconds{service,route,method}`` (histogram)
- ``http_client_requests_total{service,target,status}`` and duration
- ``db_pool_size``, ``db_pool_in_use``, ``db_pool_waiting``, ``db_pool_acquire_seconds``,
  ``db_pool_timeouts_total``
- ``cache_requests_total{service,cache,result}``
- ``service_info{service,version}`` (always 1; the version label changes on deploy)
- ``process_resident_memory_bytes`` and friends from the default process collector
"""

from __future__ import annotations

import time

from prometheus_client import Counter, Gauge, Histogram
from starlette.routing import BaseRoute, Match
from starlette.types import ASGIApp, Message, Receive, Scope, Send

LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 3, 4, 5, 6, 8, 10, 15)

HTTP_REQUESTS = Counter(
    "http_requests",
    "HTTP requests served",
    ["service", "route", "method", "status"],
)
HTTP_DURATION = Histogram(
    "http_request_duration_seconds",
    "HTTP request duration",
    ["service", "route", "method"],
    buckets=LATENCY_BUCKETS,
)
HTTP_CLIENT_REQUESTS = Counter(
    "http_client_requests",
    "Outbound HTTP requests to other services",
    ["service", "target", "status"],
)
HTTP_CLIENT_DURATION = Histogram(
    "http_client_request_duration_seconds",
    "Outbound HTTP request duration",
    ["service", "target"],
    buckets=LATENCY_BUCKETS,
)
DB_POOL_SIZE = Gauge("db_pool_size", "Configured connection pool size", ["service"])
DB_POOL_IN_USE = Gauge("db_pool_in_use", "Connections checked out of the pool", ["service"])
DB_POOL_WAITING = Gauge("db_pool_waiting", "Requests waiting for a pool connection", ["service"])
DB_POOL_ACQUIRE = Histogram(
    "db_pool_acquire_seconds",
    "Time spent waiting to acquire a pool connection",
    ["service"],
    buckets=LATENCY_BUCKETS,
)
DB_POOL_TIMEOUTS = Counter(
    "db_pool_timeouts", "Connection acquisitions that timed out", ["service"]
)
CACHE_REQUESTS = Counter(
    "cache_requests", "Cache lookups by result", ["service", "cache", "result"]
)
SERVICE_INFO = Gauge("service_info", "Running service version", ["service", "version"])

UNTRACKED_PATHS = ("/metrics", "/healthz", "/admin")


class MetricsMiddleware:
    """Records RED metrics per route template (``/cart/{user_id}``, not raw paths)."""

    def __init__(self, app: ASGIApp, service: str, routes: list[BaseRoute] | None = None) -> None:
        self.app = app
        self.service = service
        self.routes = routes if routes is not None else []

    def _template(self, scope: Scope) -> str:
        route = scope.get("route")
        if route is not None and getattr(route, "path", None):
            return route.path
        # Faults can short-circuit before routing runs; match the route ourselves.
        for candidate in self.routes:
            match, _ = candidate.matches(scope)
            path = getattr(candidate, "path", None)
            if match == Match.FULL and isinstance(path, str):
                return path
        return "unmatched"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith(UNTRACKED_PATHS):
            await self.app(scope, receive, send)
            return

        status = 500
        started = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            template = self._template(scope)
            method = scope["method"]
            HTTP_REQUESTS.labels(self.service, template, method, str(status)).inc()
            HTTP_DURATION.labels(self.service, template, method).observe(
                time.perf_counter() - started
            )


def set_version(service: str, version: str) -> None:
    """Expose exactly one ``service_info`` series for the running version."""
    for labels in list(SERVICE_INFO._metrics):
        if labels[0] == service:
            SERVICE_INFO.remove(*labels)
    SERVICE_INFO.labels(service, version).set(1)
