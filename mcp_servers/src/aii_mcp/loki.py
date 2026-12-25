"""Loki MCP server: four read-only tools over the shop's logs.

Run over stdio with ``python -m aii_mcp.loki``. Reads ``LOKI_URL``.
Logs arrive in Loki via OTLP, so each line carries ``service_name``, ``severity_text``
and ``trace_id`` labels.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from collections import Counter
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
    hhmmss,
    mask_secrets,
    parse_time,
    resolve_window,
    trim_summary,
    utcnow,
    window_text,
)
from aii_mcp.patterns import LogEntry, Pattern, group_patterns

MAX_LINES = 10_000
PAGE = 5_000
LINE_CHARS = 240
Clock = Callable[[], datetime]


class LokiClient:
    def __init__(
        self, base_url: str, client: httpx.AsyncClient | None = None, timeout_s: float = 20.0
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    async def _get(self, path: str, params: dict[str, str]) -> Any:
        try:
            response = await self._client.get(f"{self.base_url}{path}", params=params)
        except httpx.HTTPError as exc:
            raise ToolError(f"Loki is unreachable: {exc!r}") from exc
        if response.status_code >= 400:
            raise ToolError(f"Loki rejected the query: {response.text.strip()[:500]}")
        return response.json()["data"]

    async def entries(
        self,
        logql: str,
        start: datetime,
        end: datetime,
        *,
        limit: int,
        direction: str = "backward",
    ) -> tuple[list[LogEntry], bool]:
        """Fetch up to ``limit`` entries, paging past Loki's per-query cap.

        Returns (entries, hit_limit). ``backward`` returns the newest first.
        """
        out: list[LogEntry] = []
        lo, hi = int(start.timestamp() * 1e9), int(end.timestamp() * 1e9)
        seen_boundary: set[tuple[int, str]] = set()
        while len(out) < limit:
            # Ask for extra rows to cover boundary lines repeated from the previous page.
            page = min(PAGE, limit - len(out) + len(seen_boundary))
            data = await self._get(
                "/loki/api/v1/query_range",
                {
                    "query": logql,
                    "start": str(lo),
                    "end": str(hi),
                    "limit": str(page),
                    "direction": direction,
                },
            )
            batch: list[tuple[int, LogEntry]] = []
            for stream in data.get("result", []):
                labels = stream.get("stream", {})
                for ts_ns, line in stream.get("values", []):
                    ts = int(ts_ns)
                    batch.append(
                        (
                            ts,
                            LogEntry(
                                ts=datetime.fromtimestamp(ts / 1e9, UTC),
                                service=labels.get("service_name", "?"),
                                level=labels.get("severity_text")
                                or labels.get("detected_level", "?").upper(),
                                message=line,
                                trace_id=labels.get("trace_id"),
                            ),
                        )
                    )
            batch.sort(key=lambda x: x[0], reverse=direction == "backward")
            fresh = [(ts, e) for ts, e in batch if (ts, e.message) not in seen_boundary]
            out.extend(e for _, e in fresh)
            if len(batch) < page or not fresh:
                return out[:limit], False
            # Next page: continue past the last timestamp, remembering boundary lines.
            edge = fresh[-1][0]
            seen_boundary = {(ts, e.message) for ts, e in fresh if ts == edge}
            if direction == "backward":
                hi = edge + 1
            else:
                lo = edge
        return out[:limit], True

    async def count(self, logql_selector: str, start: datetime, end: datetime) -> int | None:
        """Exact number of lines matching a selector, via a LogQL metric query."""
        seconds = max(1, int((end - start).total_seconds()))
        data = await self._get(
            "/loki/api/v1/query",
            {
                "query": f"sum(count_over_time({logql_selector} [{seconds}s]))",
                "time": str(int(end.timestamp() * 1e9)),
            },
        )
        result = data.get("result", [])
        return int(float(result[0]["value"][1])) if result else 0

    async def aclose(self) -> None:
        await self._client.aclose()


def _selector(service: str | None, errors_only: bool) -> str:
    base = (
        f'{{service_name="{check_service(service)}"}}' if service else '{service_namespace="shop"}'
    )
    return f'{base} | severity_text="ERROR"' if errors_only else base


def _line(entry: LogEntry) -> str:
    message = mask_secrets(entry.message)
    if len(message) > LINE_CHARS:
        message = message[:LINE_CHARS] + "..."
    trace = f" trace={entry.trace_id}" if entry.trace_id else ""
    return f"{hhmmss(entry.ts)} {entry.service} {entry.level}: {message}{trace}"


def _entry_dict(entry: LogEntry) -> dict[str, Any]:
    return {
        "ts": entry.ts.isoformat(),
        "service": entry.service,
        "level": entry.level,
        "message": entry.message,
        "trace_id": entry.trace_id,
    }


def _pattern_dict(p: Pattern) -> dict[str, Any]:
    return {
        "template": p.template,
        "count": p.count,
        "first_seen": p.first_seen.isoformat() if p.first_seen else None,
        "last_seen": p.last_seen.isoformat() if p.last_seen else None,
        "services": sorted(p.services),
        "example": p.example,
        "example_trace_id": p.example_trace_id,
    }


def _top_messages(entries: list[LogEntry], n: int = 10) -> list[tuple[str, int]]:
    return Counter(f"{e.service}: {e.message}" for e in entries).most_common(n)


def create_server(loki: LokiClient | None = None, clock: Clock = utcnow) -> MCPServer:
    client = loki or LokiClient(os.environ.get("LOKI_URL", "http://localhost:3100"))
    server = MCPServer("loki", instructions="Read-only access to the shop's logs in Loki.")

    @server.tool()
    async def group_error_patterns(
        service: str | None = None, start: str = "now-15m", end: str = "now"
    ) -> dict[str, Any]:
        """Cluster ERROR log lines into message templates (Drain3) with counts.

        Each pattern shows how often it occurred, when it was first and last seen, which
        services logged it, and an example line and trace_id. The best first look at logs:
        10,000 lines become a handful of patterns. Leave ``service`` empty for all services.
        """
        t0, t1 = resolve_window(start, end, clock())
        selector = _selector(service, errors_only=True)
        total, (recent, hit_limit) = await asyncio.gather(
            client.count(selector, t0, t1), client.entries(selector, t0, t1, limit=MAX_LINES)
        )
        entries = recent
        if hit_limit:
            earliest, _ = await client.entries(selector, t0, t1, limit=500, direction="forward")
            entries = recent + earliest  # so first_seen reflects the true first occurrence
        patterns = group_patterns(entries)
        scope = f"service {service}" if service else "all services"
        lines = [
            f"{total if total is not None else len(recent)} ERROR lines from {scope}, "
            f"{window_text(t0, t1)}; {len(patterns)} patterns."
        ]
        if hit_limit:
            lines.append(
                f"Counts are from the most recent {len(recent)} lines plus the earliest 500."
            )
        for p in patterns[:12]:
            trace = f", e.g. trace {p.example_trace_id}" if p.example_trace_id else ""
            first = hhmmss(p.first_seen) if p.first_seen else "?"
            last = hhmmss(p.last_seen) if p.last_seen else "?"
            lines.append(
                f"- [{p.count}x] {mask_secrets(p.template)} "
                f"(services: {', '.join(sorted(p.services))}; first {first}, last {last}{trace})"
            )
        if not patterns:
            lines.append("No ERROR lines in this window.")
        summary, trimmed = trim_summary("\n".join(lines))
        return ToolEnvelope(
            tool="group_error_patterns",
            source="logs",
            query=selector,
            time_range=TimeRange(start=t0, end=t1),
            summary=summary,
            data={
                "total_error_lines": total,
                "lines_analysed": len(entries),
                "patterns": [_pattern_dict(p) for p in patterns],
            },
            truncated=hit_limit or trimmed,
        ).to_result()

    @server.tool()
    async def get_error_logs(
        service: str | None = None, start: str = "now-15m", end: str = "now", limit: int = 200
    ) -> dict[str, Any]:
        """ERROR log lines: total count, first occurrence, the most frequent distinct messages,
        and the latest lines with their trace_ids. ``limit`` caps the lines kept (max 2000).
        """
        t0, t1 = resolve_window(start, end, clock())
        keep = max(1, min(limit, 2_000))
        selector = _selector(service, errors_only=True)
        total, (recent, hit_limit), (first, _) = await asyncio.gather(
            client.count(selector, t0, t1),
            client.entries(selector, t0, t1, limit=PAGE),
            client.entries(selector, t0, t1, limit=1, direction="forward"),
        )
        scope = f"service {service}" if service else "all services"
        lines = [f"{total} ERROR lines from {scope}, {window_text(t0, t1)}."]
        if first:
            lines.append(f"First error: {_line(first[0])}")
        if recent:
            lines.append("Most frequent messages:")
            for message, count in _top_messages(recent):
                lines.append(f"- [{count}x] {mask_secrets(message)[:LINE_CHARS]}")
            lines.append("Latest lines:")
            lines.extend(f"  {_line(e)}" for e in recent[:10])
        else:
            lines.append("No ERROR lines in this window.")
        summary, trimmed = trim_summary("\n".join(lines))
        return ToolEnvelope(
            tool="get_error_logs",
            source="logs",
            query=selector,
            time_range=TimeRange(start=t0, end=t1),
            summary=summary,
            data={
                "total_error_lines": total,
                "first_error": _entry_dict(first[0]) if first else None,
                "lines": [_entry_dict(e) for e in recent[:keep]],
            },
            truncated=hit_limit or len(recent) > keep or trimmed,
        ).to_result()

    @server.tool()
    async def get_logs_around_timestamp(
        service: str, timestamp: str, window_s: int = 60, limit: int = 300
    ) -> dict[str, Any]:
        """Every log line (all levels) from one service within ``window_s`` seconds either side
        of ``timestamp``, in time order. Use it to see what happened just before the first error.
        """
        now = clock()
        center = min(parse_time(timestamp, now), now)
        span = timedelta(seconds=max(1, min(window_s, 900)))
        t0, t1 = center - span, min(center + span, now)
        selector = _selector(service, errors_only=False)
        entries, hit_limit = await client.entries(
            selector, t0, t1, limit=max(1, min(limit, 2_000)), direction="forward"
        )
        levels = Counter(e.level for e in entries)
        lines = [
            f"{len(entries)} lines from {service} around {hhmmss(center)} "
            f"(+/- {span.seconds}s): "
            + ", ".join(f"{level} {count}" for level, count in levels.most_common()),
        ]
        shown = entries
        if len(entries) > 40:
            errors = [e for e in entries if e.level == "ERROR"]
            others = [e for e in entries if e.level != "ERROR"]
            shown = sorted(errors[:20] + others[:20], key=lambda e: e.ts)
            lines.append("Showing up to 20 errors and 20 other lines, in time order.")
        lines.extend(f"  {_line(e)}" for e in shown)
        summary, trimmed = trim_summary("\n".join(lines))
        return ToolEnvelope(
            tool="get_logs_around_timestamp",
            source="logs",
            query=selector,
            time_range=TimeRange(start=t0, end=t1),
            summary=summary,
            data={"lines": [_entry_dict(e) for e in entries]},
            truncated=hit_limit or trimmed,
        ).to_result()

    @server.tool()
    async def search_logs(
        logql: str, start: str = "now-15m", end: str = "now", limit: int = 500
    ) -> dict[str, Any]:
        """Run any LogQL log query, e.g. {service_name="payments"} |= "timeout".

        Labels: service_name, severity_text (ERROR, WARNING, INFO), trace_id.
        Returns the match count, most frequent messages and latest lines.
        """
        if not logql.strip().startswith("{"):
            raise ToolError(
                'LogQL must start with a stream selector, e.g. {service_name="payments"}'
            )
        t0, t1 = resolve_window(start, end, clock())
        entries, hit_limit = await client.entries(logql, t0, t1, limit=max(1, min(limit, PAGE)))
        lines = [
            f"{len(entries)}{'+' if hit_limit else ''} lines for {logql}, {window_text(t0, t1)}."
        ]
        patterns = group_patterns(entries)
        if entries:
            lines.append(f"Message patterns ({len(patterns)}):")
            for p in patterns[:10]:
                services = ", ".join(sorted(p.services))
                lines.append(f"- [{p.count}x] {services}: {mask_secrets(p.template)[:LINE_CHARS]}")
            lines.append("Latest lines:")
            lines.extend(f"  {_line(e)}" for e in entries[:10])
        summary, trimmed = trim_summary("\n".join(lines))
        return ToolEnvelope(
            tool="search_logs",
            source="logs",
            query=logql,
            time_range=TimeRange(start=t0, end=t1),
            summary=summary,
            data={
                "lines": [_entry_dict(e) for e in entries],
                "patterns": [_pattern_dict(p) for p in patterns],
            },
            truncated=hit_limit or trimmed,
        ).to_result()

    return server


def main() -> None:
    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)
    create_server().run("stdio")


if __name__ == "__main__":
    main()
