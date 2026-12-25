"""The Prometheus and Loki MCP servers, called through a real MCP client in-process.

Backends are mocked with httpx.MockTransport, so no Prometheus or Loki is needed.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from aii_mcp import envelope as env
from aii_mcp.loki import LokiClient
from aii_mcp.loki import create_server as create_loki
from aii_mcp.prometheus import PromClient, _series_stats
from aii_mcp.prometheus import create_server as create_prom

NOW = datetime(2026, 12, 2, 16, 15, tzinfo=UTC)


def clock() -> datetime:
    return NOW


def vector(rows: dict[str, float], label: str = "service") -> dict[str, Any]:
    return {
        "status": "success",
        "data": {
            "resultType": "vector",
            "result": [{"metric": {label: k}, "value": [0, str(v)]} for k, v in rows.items()],
        },
    }


def prom_backend(rules: list[tuple[str, dict[str, Any]]]) -> PromClient:
    """Answer each query with the first rule whose substring matches; else an empty vector."""

    def handler(request: httpx.Request) -> httpx.Response:
        query = request.url.params.get("query", "")
        if query == "up{":
            return httpx.Response(
                400, json={"status": "error", "error": "parse error: unexpected end of input"}
            )
        for needle, body in rules:
            if needle in query:
                return httpx.Response(200, json=body)
        return httpx.Response(200, json={"status": "success", "data": {"result": []}})

    return PromClient("http://prom", httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def call(server: Any, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    async with Client(server) as client:
        result = await client.call_tool(tool, args)
    if result.is_error:
        return {"error": result.content[0].text}  # type: ignore[union-attr]
    assert isinstance(result.structured_content, dict)
    return result.structured_content


# --- shared helpers -----------------------------------------------------------


def test_time_parsing_and_windows() -> None:
    assert env.parse_time("now-15m", NOW) == NOW - timedelta(minutes=15)
    assert env.parse_time("2026-12-02T16:00:00Z", NOW) == datetime(2026, 12, 2, 16, tzinfo=UTC)
    start, end = env.resolve_window("now-10h", "now+0m" if False else "now", NOW)
    assert end - start == env.MAX_WINDOW  # clamped to six hours
    with pytest.raises(ToolError):
        env.resolve_window("now", "now-5m", NOW)
    with pytest.raises(ToolError):
        env.parse_time("yesterday", NOW)
    with pytest.raises(ToolError):
        env.check_service('payments"} or vector(1) #')


def test_secret_masking_and_trimming() -> None:
    text = "auth failed for Bearer abc.def-123 token=s3cr3t user bob@example.com"
    masked = env.mask_secrets(text)
    assert "abc.def" not in masked
    assert "s3cr3t" not in masked
    assert "bob@" not in masked
    trimmed, cut = env.trim_summary("x" * 10_000)
    assert cut
    assert len(trimmed) <= env.MAX_SUMMARY_CHARS


def test_series_stats_finds_first_2x_change() -> None:
    stats = _series_stats([[100, "10"], [115, "11"], [130, "25"], [145, "50"]])
    assert (stats["min"], stats["max"], stats["last"]) == (10, 50, 50)
    assert stats["first_2x_change_at"].startswith("1970-01-01T00:02:10")


# --- Prometheus ---------------------------------------------------------------


async def test_service_overview_ranks_the_most_changed_service_first() -> None:
    backend = prom_backend(
        [
            ("max_over_time((sum by (service)", vector({"payments": 1.0, "gateway": 0.4})),
            ("max_over_time(histogram_quantile", vector({"payments": 2.99, "gateway": 3.1})),
            ("[1800s])) / sum by", vector({"payments": 0.0, "gateway": 0.0})),
            ("_bucket[1800s]", vector({"payments": 0.25, "gateway": 0.28})),
            ("rate(http_requests_total[", vector({"payments": 6.0, "gateway": 20.0, "auth": 9.0})),
        ]
    )
    out = await call(
        create_prom(backend, clock),
        "get_service_overview",
        {"start": "now-10m", "end": "now"},
    )
    assert out["tool"] == "get_service_overview"
    assert out["source"] == "metrics"
    services = [row["service"] for row in out["data"]["services"]]
    assert services[0] == "payments"
    assert services[-1] == "auth"
    assert "payments" in out["summary"].splitlines()[2]
    assert "100.0% (0.0%)" in out["summary"]


async def test_service_metrics_reports_pool_and_version_change() -> None:
    versions = {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [
                {"metric": {"version": "v1.8.1"}, "values": [[1764690000, "1"], [1764691200, "1"]]},
                {"metric": {"version": "v1.9.0"}, "values": [[1764691260, "1"], [1764691500, "1"]]},
            ],
        },
    }
    backend = prom_backend(
        [
            ("service_info", versions),
            ("max_over_time(db_pool_in_use", vector({"": 50})),
            ("min_over_time(db_pool_size", vector({"": 50})),
            ("max_over_time(db_pool_size", vector({"": 50})),
            ("db_pool_timeouts_total", vector({"": 540})),
        ]
    )
    out = await call(create_prom(backend, clock), "get_service_metrics", {"service": "payments"})
    summary = out["summary"]
    assert "in use: max 50" in summary
    assert "acquisition timeouts in window: 540" in summary
    assert "v1.8.1 -> v1.9.0" in summary
    assert [v["version"] for v in out["data"]["versions"]] == ["v1.8.1", "v1.9.0"]


async def test_bad_promql_comes_back_as_a_tool_error() -> None:
    out = await call(create_prom(prom_backend([]), clock), "query_range", {"promql": "up{"})
    assert "Prometheus rejected the query" in out["error"]
    assert "parse error" in out["error"]


async def test_invalid_service_name_is_rejected() -> None:
    out = await call(
        create_prom(prom_backend([]), clock), "get_service_metrics", {"service": "pay ments"}
    )
    assert "invalid service name" in out["error"]


# --- Loki ---------------------------------------------------------------------

TEMPLATES = [
    "Connection pool exhausted: in_use={n} size=50",
    "Connection acquisition timeout after 2000ms (pool size 50, timeout {n}.0s)",
    "Payment request failed for ord_{n}ab: payments: HTTP 503",
    "checkout failed: orders: HTTP 502 attempt {n}",
    "catalog lookup failed: inventory: request {n} timed out",
]


def loki_backend(total: int) -> tuple[LokiClient, list[int]]:
    """``total`` error lines from 5 templates, one per 10 ms, honoring limit/end/direction."""
    base = int(datetime(2026, 12, 2, 16, 11, tzinfo=UTC).timestamp() * 1e9)
    lines = [
        (base + i * 10_000_000, TEMPLATES[i % 5].format(n=i), f"{i:032x}") for i in range(total)
    ]
    requests: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if request.url.path.endswith("/query"):
            body = {"data": {"result": [{"metric": {}, "value": [0, str(total)]}]}}
            return httpx.Response(200, json=body)
        lo, hi, limit = int(params["start"]), int(params["end"]), int(params["limit"])
        backward = params.get("direction") == "backward"
        selected = [x for x in lines if lo <= x[0] < hi]
        selected = sorted(selected, key=lambda x: x[0], reverse=backward)[:limit]
        requests.append(len(selected))
        streams = [
            {
                "stream": {"service_name": "payments", "severity_text": "ERROR", "trace_id": t},
                "values": [[str(ts), msg]],
            }
            for ts, msg, t in selected
        ]
        return httpx.Response(200, json={"data": {"result": streams}})

    client = LokiClient("http://loki", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return client, requests


async def test_ten_thousand_lines_become_five_patterns() -> None:
    client, requests = loki_backend(10_000)
    out = await call(
        create_loki(client, clock),
        "group_error_patterns",
        {"service": "payments", "start": "now-10m", "end": "now"},
    )
    patterns = out["data"]["patterns"]
    assert len(patterns) == 5
    assert sum(p["count"] for p in patterns) >= 10_000
    assert out["data"]["total_error_lines"] == 10_000
    assert requests[:2] == [5_000, 5_000]  # paged past Loki's 5k cap
    assert "Connection pool exhausted: <*> size=50" in out["summary"]
    assert len(out["summary"]) < env.MAX_SUMMARY_CHARS
    assert patterns[0]["example_trace_id"]


async def test_error_logs_and_logs_around_a_timestamp() -> None:
    client, _ = loki_backend(300)
    server = create_loki(client, clock)
    errors = await call(server, "get_error_logs", {"service": "payments", "limit": 50})
    assert errors["data"]["total_error_lines"] == 300
    assert len(errors["data"]["lines"]) == 50
    assert errors["data"]["first_error"]["message"].startswith("Connection pool exhausted")
    assert "First error: 16:11:00Z" in errors["summary"]

    around = await call(
        server,
        "get_logs_around_timestamp",
        {"service": "payments", "timestamp": "2026-12-02T16:11:01Z", "window_s": 1},
    )
    assert "ERROR" in around["summary"]
    assert len(around["data"]["lines"]) == 200  # 2 s of lines, one per 10 ms


async def test_search_logs_requires_a_stream_selector() -> None:
    client, _ = loki_backend(10)
    out = await call(create_loki(client, clock), "search_logs", {"logql": "timeout"})
    assert "stream selector" in out["error"]


def test_envelope_is_json_serialisable() -> None:
    e = env.ToolEnvelope(
        tool="t",
        source="logs",
        query="q",
        time_range=env.TimeRange(start=NOW, end=NOW),
        summary="s",
        data={"when": NOW.isoformat()},
    )
    assert json.loads(json.dumps(e.to_result()))["time_range"]["start"].startswith("2026-12-02")


Factory = Callable[..., Any]
