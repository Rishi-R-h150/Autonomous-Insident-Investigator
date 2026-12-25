"""Prometheus MCP server: four read-only tools over the shop's metrics.

Run over stdio with ``python -m aii_mcp.prometheus`` (the agent's bridge does this).
Reads ``PROMETHEUS_URL``. Every tool returns a ``ToolEnvelope``.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from aii_mcp.envelope import (
    TimeRange,
    ToolEnvelope,
    check_service,
    fmt_value,
    hhmmss,
    resolve_window,
    trim_summary,
    utcnow,
    window_text,
)

BASELINE = timedelta(minutes=30)
MAX_SERIES = 20
Clock = Callable[[], datetime]


class PromClient:
    """A thin async client for the Prometheus HTTP API."""

    def __init__(
        self, base_url: str, client: httpx.AsyncClient | None = None, timeout_s: float = 15.0
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    async def _get(self, path: str, params: dict[str, str]) -> Any:
        try:
            response = await self._client.get(f"{self.base_url}{path}", params=params)
        except httpx.HTTPError as exc:
            raise ToolError(f"Prometheus is unreachable: {exc!r}") from exc
        try:
            body = response.json()
        except ValueError as exc:
            raise ToolError(f"Prometheus returned HTTP {response.status_code}") from exc
        if body.get("status") != "success":
            raise ToolError(f"Prometheus rejected the query: {body.get('error', body)}")
        return body["data"]["result"]

    async def query(self, promql: str, at: datetime) -> list[dict[str, Any]]:
        return await self._get("/api/v1/query", {"query": promql, "time": f"{at.timestamp():.3f}"})

    async def query_range(
        self, promql: str, start: datetime, end: datetime, step_s: float
    ) -> list[dict[str, Any]]:
        return await self._get(
            "/api/v1/query_range",
            {
                "query": promql,
                "start": f"{start.timestamp():.3f}",
                "end": f"{end.timestamp():.3f}",
                "step": f"{step_s:g}",
            },
        )

    async def aclose(self) -> None:
        await self._client.aclose()


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) or math.isinf(number) else number


def _by(result: list[dict[str, Any]], label: str) -> dict[str, float]:
    """Map one label's value to the sample value of an instant-vector result."""
    out: dict[str, float] = {}
    for series in result:
        value = _num(series["value"][1])
        if value is not None:
            out[series["metric"].get(label, "")] = value
    return out


def _scalar(result: list[dict[str, Any]]) -> float | None:
    return _num(result[0]["value"][1]) if result else None


def _labels(metric: dict[str, str]) -> str:
    items = [f'{k}="{v}"' for k, v in sorted(metric.items()) if k not in ("__name__", "job")]
    return "{" + ", ".join(items) + "}"


def _dur(start: datetime, end: datetime) -> int:
    return max(60, int((end - start).total_seconds()))


def _step_for(start: datetime, end: datetime, wanted: float) -> float:
    span = (end - start).total_seconds()
    return max(wanted, math.ceil(span / 10_000))  # Prometheus caps a range query at 11k points


def _parse_step(step: str) -> float:
    units = {"s": 1, "m": 60, "h": 3600}
    try:
        return float(step[:-1]) * units[step[-1]] if step[-1] in units else float(step)
    except (ValueError, IndexError) as exc:
        raise ToolError(f"invalid step {step!r}: use e.g. 15s, 1m") from exc


def _series_stats(values: list[list[Any]]) -> dict[str, Any]:
    points = [(float(t), v) for t, raw in values if (v := _num(raw)) is not None]
    if not points:
        return {"points": 0}
    numbers = [v for _, v in points]
    first = numbers[0]
    first_change = None
    for ts, value in points:
        moved_up = value >= 2 * first if first > 0 else value > 0
        moved_down = first > 0 and value <= first / 2
        if moved_up or moved_down:
            first_change = datetime.fromtimestamp(ts, UTC).isoformat()
            break
    return {
        "points": len(points),
        "min": min(numbers),
        "mean": sum(numbers) / len(numbers),
        "max": max(numbers),
        "first": first,
        "last": numbers[-1],
        "first_2x_change_at": first_change,
    }


def create_server(prom: PromClient | None = None, clock: Clock = utcnow) -> MCPServer:
    """Build the server. Tests pass a client backed by a mock transport."""
    client = prom or PromClient(os.environ.get("PROMETHEUS_URL", "http://localhost:9090"))
    server = MCPServer(
        "prometheus",
        instructions="Read-only access to the shop's Prometheus metrics.",
    )

    @server.tool()
    async def get_service_overview(start: str = "now-15m", end: str = "now") -> dict[str, Any]:
        """Rank every service by how much it changed in the window versus the 30 minutes before.

        Shows request rate, peak 5xx error ratio and peak p99 latency (1-minute resolution),
        each next to its baseline. Use this first to see which services are unhealthy.
        Times: ISO-8601 (2026-12-02T16:06:00Z) or relative (now-15m).
        """
        t0, t1 = resolve_window(start, end, clock())
        dur, base = _dur(t0, t1), int(BASELINE.total_seconds())
        queries = {
            "rps": f"sum by (service) (rate(http_requests_total[{dur}s]))",
            "err_peak": (
                'max_over_time((sum by (service) (rate(http_requests_total{status=~"5.."}[1m]))'
                f" / sum by (service) (rate(http_requests_total[1m])))[{dur}s:15s])"
            ),
            "p99_peak": (
                "max_over_time(histogram_quantile(0.99, sum by (le, service) "
                f"(rate(http_request_duration_seconds_bucket[1m])))[{dur}s:15s])"
            ),
        }
        baseline = {
            "rps": f"sum by (service) (rate(http_requests_total[{base}s]))",
            "err": (
                f'sum by (service) (rate(http_requests_total{{status=~"5.."}}[{base}s]))'
                f" / sum by (service) (rate(http_requests_total[{base}s]))"
            ),
            "p99": (
                "histogram_quantile(0.99, sum by (le, service) "
                f"(rate(http_request_duration_seconds_bucket[{base}s])))"
            ),
        }
        now_res = await asyncio.gather(*(client.query(q, t1) for q in queries.values()))
        base_res = await asyncio.gather(*(client.query(q, t0) for q in baseline.values()))
        now_vals = {k: _by(r, "service") for k, r in zip(queries, now_res, strict=True)}
        base_vals = {k: _by(r, "service") for k, r in zip(baseline, base_res, strict=True)}
        services = sorted(set(now_vals["rps"]) | set(base_vals["rps"]))
        rows = []
        for svc in services:
            err_peak = now_vals["err_peak"].get(svc, 0.0)
            err_base = base_vals["err"].get(svc, 0.0)
            p99_peak = now_vals["p99_peak"].get(svc)
            p99_base = base_vals["p99"].get(svc)
            ratio = (p99_peak or 0) / max(p99_base or 0, 0.005)
            score = max(err_peak - err_base, 0) * 100 + max(math.log2(max(ratio, 1)), 0) * 10
            rows.append(
                {
                    "service": svc,
                    "rps": now_vals["rps"].get(svc),
                    "error_ratio_peak": err_peak,
                    "error_ratio_baseline": err_base,
                    "p99_peak_s": p99_peak,
                    "p99_baseline_s": p99_base,
                    "change_score": round(score, 2),
                }
            )
        rows.sort(key=lambda r: r["change_score"], reverse=True)
        lines = [
            f"Window {window_text(t0, t1)}; baseline is the 30 minutes before. "
            "Ranked by change (biggest first).",
            f"{'service':<15}{'req/s':>8}  {'5xx peak (baseline)':<22}{'p99 peak (baseline)':<22}",
        ]
        for r in rows:
            err = f"{fmt_value(r['error_ratio_peak'], '%')} ({fmt_value(r['error_ratio_baseline'], '%')})"
            lat = f"{fmt_value(r['p99_peak_s'], 's')} ({fmt_value(r['p99_baseline_s'], 's')})"
            lines.append(f"{r['service']:<15}{fmt_value(r['rps']):>8}  {err:<22}{lat:<22}")
        if not rows:
            lines.append("No services reported metrics in this window.")
        summary, trimmed = trim_summary("\n".join(lines))
        return ToolEnvelope(
            tool="get_service_overview",
            source="metrics",
            query="; ".join(queries.values()),
            time_range=TimeRange(start=t0, end=t1),
            summary=summary,
            data={"services": rows, "baseline_window_s": base},
            truncated=trimmed,
        ).to_result()

    @server.tool()
    async def get_service_metrics(
        service: str, start: str = "now-15m", end: str = "now"
    ) -> dict[str, Any]:
        """Everything about one service in the window, each next to its 30-minute baseline.

        Includes: requests, 5xx ratio and p99 per route; outbound calls to other services
        by target and status; DB connection pool (size, in use, waiting, acquisition timeouts
        and wait time); cache hit ratio; memory; and running versions with when each appeared.
        """
        svc = check_service(service)
        t0, t1 = resolve_window(start, end, clock())
        dur, base = _dur(t0, t1), int(BASELINE.total_seconds())
        sel = f'service="{svc}"'
        q: dict[str, tuple[str, datetime]] = {
            "route_rps": (f"sum by (route) (rate(http_requests_total{{{sel}}}[{dur}s]))", t1),
            "route_err_peak": (
                f'max_over_time((sum by (route) (rate(http_requests_total{{{sel},status=~"5.."}}[1m]))'
                f" / sum by (route) (rate(http_requests_total{{{sel}}}[1m])))[{dur}s:15s])",
                t1,
            ),
            "route_p99_peak": (
                "max_over_time(histogram_quantile(0.99, sum by (le, route) "
                f"(rate(http_request_duration_seconds_bucket{{{sel}}}[1m])))[{dur}s:15s])",
                t1,
            ),
            "route_p99_base": (
                "histogram_quantile(0.99, sum by (le, route) "
                f"(rate(http_request_duration_seconds_bucket{{{sel}}}[{base}s])))",
                t0,
            ),
            "out_by_status": (
                f"sum by (target, status) (rate(http_client_requests_total{{{sel}}}[{dur}s]))",
                t1,
            ),
            "out_p99_peak": (
                "max_over_time(histogram_quantile(0.99, sum by (le, target) "
                f"(rate(http_client_request_duration_seconds_bucket{{{sel}}}[1m])))[{dur}s:15s])",
                t1,
            ),
            "pool_in_use_max": (f"max_over_time(db_pool_in_use{{{sel}}}[{dur}s])", t1),
            "pool_in_use_base": (f"avg_over_time(db_pool_in_use{{{sel}}}[{base}s])", t0),
            "pool_size_min": (f"min_over_time(db_pool_size{{{sel}}}[{dur}s])", t1),
            "pool_size_max": (f"max_over_time(db_pool_size{{{sel}}}[{dur}s])", t1),
            "pool_size_base": (f"avg_over_time(db_pool_size{{{sel}}}[{base}s])", t0),
            "pool_waiting_max": (f"max_over_time(db_pool_waiting{{{sel}}}[{dur}s])", t1),
            "pool_timeouts": (f"sum(increase(db_pool_timeouts_total{{{sel}}}[{dur}s]))", t1),
            "pool_acquire_p99": (
                "histogram_quantile(0.99, sum by (le) "
                f"(rate(db_pool_acquire_seconds_bucket{{{sel}}}[{dur}s])))",
                t1,
            ),
            "cache_hit": (
                f'sum(rate(cache_requests_total{{{sel},result="hit"}}[{dur}s]))'
                f" / sum(rate(cache_requests_total{{{sel}}}[{dur}s]))",
                t1,
            ),
            "cache_hit_base": (
                f'sum(rate(cache_requests_total{{{sel},result="hit"}}[{base}s]))'
                f" / sum(rate(cache_requests_total{{{sel}}}[{base}s]))",
                t0,
            ),
            "memory_max": (
                f'max_over_time(process_resident_memory_bytes{{job="shop",{sel}}}[{dur}s])',
                t1,
            ),
            "memory_base": (
                f'avg_over_time(process_resident_memory_bytes{{job="shop",{sel}}}[{base}s])',
                t0,
            ),
        }
        results = await asyncio.gather(
            *(client.query(expr, at) for expr, at in q.values()),
            client.query_range(
                f"service_info{{{sel}}}", t0 - BASELINE, t1, _step_for(t0 - BASELINE, t1, 15)
            ),
        )
        raw = dict(zip(q, results[:-1], strict=True))
        versions_raw = results[-1]

        lines = [f"Service {svc}, window {window_text(t0, t1)} (baseline: 30 minutes before)."]
        route_rps = _by(raw["route_rps"], "route")
        route_err = _by(raw["route_err_peak"], "route")
        route_p99 = _by(raw["route_p99_peak"], "route")
        route_p99_base = _by(raw["route_p99_base"], "route")
        if route_rps:
            lines.append("\nRoutes (req/s, peak 5xx ratio, peak p99 vs baseline p99):")
            for route in sorted(route_rps, key=lambda r: -route_rps[r]):
                lines.append(
                    f"  {route}: {fmt_value(route_rps[route], 'rps')}, "
                    f"5xx {fmt_value(route_err.get(route, 0.0), '%')}, "
                    f"p99 {fmt_value(route_p99.get(route), 's')} "
                    f"(baseline {fmt_value(route_p99_base.get(route), 's')})"
                )
        else:
            lines.append("\nNo request metrics for this service in the window.")

        outbound: dict[str, dict[str, float]] = {}
        for series in raw["out_by_status"]:
            value = _num(series["value"][1])
            if value:
                target = series["metric"].get("target", "?")
                outbound.setdefault(target, {})[series["metric"].get("status", "?")] = value
        out_p99 = _by(raw["out_p99_peak"], "target")
        if outbound:
            lines.append("\nOutbound calls (rate by status, peak p99):")
            for target, statuses in sorted(outbound.items()):
                parts = ", ".join(
                    f"{s}: {fmt_value(v, 'rps')}" for s, v in sorted(statuses.items())
                )
                lines.append(f"  -> {target}: {parts}; p99 {fmt_value(out_p99.get(target), 's')}")

        pool_size_max = _scalar(raw["pool_size_max"])
        if pool_size_max is not None:
            size_min = _scalar(raw["pool_size_min"])
            size_note = (
                f"{fmt_value(pool_size_max)}"
                if size_min == pool_size_max
                else f"changed: min {fmt_value(size_min)}, max {fmt_value(pool_size_max)}"
            )
            lines.append(
                "\nDB connection pool:"
                f"\n  size {size_note} (baseline {fmt_value(_scalar(raw['pool_size_base']))})"
                f"\n  in use: max {fmt_value(_scalar(raw['pool_in_use_max']))} "
                f"(baseline avg {fmt_value(_scalar(raw['pool_in_use_base']))})"
                f"\n  waiting for a connection: max {fmt_value(_scalar(raw['pool_waiting_max']))}"
                f"\n  acquisition timeouts in window: {fmt_value(_scalar(raw['pool_timeouts']) or 0)}"
                f"\n  acquisition wait p99: {fmt_value(_scalar(raw['pool_acquire_p99']), 's')}"
            )
        cache_hit = _scalar(raw["cache_hit"])
        if cache_hit is not None:
            lines.append(
                f"\nCache hit ratio: {fmt_value(cache_hit, '%')} "
                f"(baseline {fmt_value(_scalar(raw['cache_hit_base']), '%')})"
            )
        memory = _scalar(raw["memory_max"])
        if memory is not None:
            lines.append(
                f"\nMemory (RSS): max {fmt_value(memory, 'bytes')} "
                f"(baseline avg {fmt_value(_scalar(raw['memory_base']), 'bytes')})"
            )

        versions: list[dict[str, Any]] = []
        for series in versions_raw:
            points = [float(t) for t, v in series["values"] if _num(v)]
            if points:
                versions.append(
                    {
                        "version": series["metric"].get("version", "?"),
                        "first_seen": datetime.fromtimestamp(min(points), UTC),
                        "last_seen": datetime.fromtimestamp(max(points), UTC),
                    }
                )
        versions.sort(key=lambda v: v["first_seen"])
        if versions:
            lines.append("\nRunning versions (from service_info):")
            for v in versions:
                lines.append(
                    f"  {v['version']}: seen {hhmmss(v['first_seen'])} to {hhmmss(v['last_seen'])}"
                )
            if len(versions) > 1:
                lines.append(
                    f"  Version changed during the window: {versions[-2]['version']} -> "
                    f"{versions[-1]['version']} at about {hhmmss(versions[-1]['first_seen'])}."
                )

        summary, trimmed = trim_summary("\n".join(lines))
        data = {name: res for name, res in raw.items()}
        data["versions"] = [
            {
                **v,
                "first_seen": v["first_seen"].isoformat(),
                "last_seen": v["last_seen"].isoformat(),
            }
            for v in versions
        ]
        return ToolEnvelope(
            tool="get_service_metrics",
            source="metrics",
            query="; ".join(expr for expr, _ in q.values()),
            time_range=TimeRange(start=t0, end=t1),
            summary=summary,
            data=data,
            truncated=trimmed,
        ).to_result()

    @server.tool()
    async def query_range(
        promql: str, start: str = "now-15m", end: str = "now", step: str = "15s"
    ) -> dict[str, Any]:
        """Run any PromQL range query. Returns per series: min, mean, max, last value and the
        first time it moved more than 2x off its starting level. At most 20 series.

        Use it when the curated tools miss something. Metric names in this shop:
        http_requests_total, http_request_duration_seconds_bucket, http_client_requests_total,
        db_pool_in_use, db_pool_size, db_pool_waiting, db_pool_timeouts_total,
        cache_requests_total, service_info, process_resident_memory_bytes.
        """
        t0, t1 = resolve_window(start, end, clock())
        step_s = _step_for(t0, t1, _parse_step(step))
        result = await client.query_range(promql, t0, t1, step_s)
        truncated = len(result) > MAX_SERIES
        series = [
            {"labels": s["metric"], "stats": _series_stats(s["values"])}
            for s in result[:MAX_SERIES]
        ]
        lines = [
            f"{len(result)} series for {promql} over {window_text(t0, t1)} (step {step_s:g}s)."
        ]
        if truncated:
            lines.append(f"Showing the first {MAX_SERIES}; narrow the query to see the rest.")
        for s in series:
            st = s["stats"]
            if not st.get("points"):
                lines.append(f"  {_labels(s['labels'])}: no data")
                continue
            change = (
                f", first 2x change at {st['first_2x_change_at']}"
                if st["first_2x_change_at"]
                else ""
            )
            lines.append(
                f"  {_labels(s['labels'])}: min {fmt_value(st['min'])}, mean {fmt_value(st['mean'])}, "
                f"max {fmt_value(st['max'])}, last {fmt_value(st['last'])}{change}"
            )
        summary, trimmed = trim_summary("\n".join(lines))
        return ToolEnvelope(
            tool="query_range",
            source="metrics",
            query=promql,
            time_range=TimeRange(start=t0, end=t1),
            summary=summary,
            data={"step_s": step_s, "series": result[:MAX_SERIES], "series_total": len(result)},
            truncated=truncated or trimmed,
        ).to_result()

    @server.tool()
    async def compare_metric_windows(
        promql: str,
        incident_start: str,
        incident_end: str,
        baseline_start: str,
        baseline_end: str,
    ) -> dict[str, Any]:
        """Compare a PromQL expression between a baseline window and an incident window.

        Returns per series: baseline mean, incident mean and the change in percent.
        """
        now = clock()
        i0, i1 = resolve_window(incident_start, incident_end, now)
        b0, b1 = resolve_window(baseline_start, baseline_end, now)

        async def means(t0: datetime, t1: datetime) -> dict[str, tuple[dict[str, str], float]]:
            step = _step_for(t0, t1, max(15.0, (t1 - t0).total_seconds() / 60))
            out = {}
            for s in await client.query_range(promql, t0, t1, step):
                stats = _series_stats(s["values"])
                if stats.get("points"):
                    out[_labels(s["metric"])] = (s["metric"], stats["mean"])
            return out

        incident, baseline = await means(i0, i1), await means(b0, b1)
        keys = sorted(set(incident) | set(baseline))
        truncated = len(keys) > MAX_SERIES
        rows = []
        for key in keys[:MAX_SERIES]:
            before = baseline.get(key, ({}, None))[1]
            after = incident.get(key, ({}, None))[1]
            change = None
            if before not in (None, 0) and after is not None:
                change = (after - before) / abs(before) * 100
            rows.append(
                {
                    "series": key,
                    "baseline_mean": before,
                    "incident_mean": after,
                    "change_pct": change,
                }
            )
        lines = [
            f"{promql}: incident {window_text(i0, i1)} vs baseline {window_text(b0, b1)}.",
        ]
        for r in rows:
            change = (
                "new"
                if r["change_pct"] is None and r["incident_mean"] is not None
                else (f"{r['change_pct']:+.0f}%" if r["change_pct"] is not None else "gone")
            )
            lines.append(
                f"  {r['series']}: {fmt_value(r['baseline_mean'])} -> {fmt_value(r['incident_mean'])} ({change})"
            )
        summary, trimmed = trim_summary("\n".join(lines))
        return ToolEnvelope(
            tool="compare_metric_windows",
            source="metrics",
            query=promql,
            time_range=TimeRange(start=min(i0, b0), end=max(i1, b1)),
            summary=summary,
            data={"rows": rows, "series_total": len(keys)},
            truncated=truncated or trimmed,
        ).to_result()

    return server


def main() -> None:
    # stdout carries the MCP protocol; anything else must go to stderr.
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    create_server().run("stdio")


if __name__ == "__main__":
    main()
