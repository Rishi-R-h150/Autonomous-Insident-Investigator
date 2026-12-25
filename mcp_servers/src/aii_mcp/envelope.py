"""The result envelope every tool returns, plus shared helpers.

Every tool returns ``{tool, source, query, time_range, summary, data, truncated}``:
- ``summary`` is what the model reads: plain text, built by code from ``data``, capped.
- ``data`` is the full result. Only the evidence store keeps it; the model never sees it.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel

MAX_SUMMARY_CHARS = 6_000
MAX_WINDOW = timedelta(hours=6)

_RELATIVE = re.compile(r"^now(?:-(\d+)([smhd]))?$")
_UNITS = {"s": "seconds", "m": "minutes", "h": "hours", "d": "days"}
_SERVICE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class TimeRange(BaseModel):
    start: datetime
    end: datetime


class ToolEnvelope(BaseModel):
    tool: str
    source: Literal["metrics", "logs"]
    query: str
    time_range: TimeRange
    summary: str
    data: dict[str, Any]
    truncated: bool = False

    def to_result(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def utcnow() -> datetime:
    return datetime.now(UTC)


def parse_time(value: str, now: datetime) -> datetime:
    """Parse ISO-8601 (``2026-12-02T16:06:00Z``) or relative (``now``, ``now-15m``)."""
    text = value.strip()
    match = _RELATIVE.match(text)
    if match:
        amount, unit = match.groups()
        if amount is None:
            return now
        return now - timedelta(**{_UNITS[unit]: int(amount)})
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ToolError(
            f"cannot parse time {value!r}: use ISO-8601 like 2026-12-02T16:06:00Z or now-15m"
        ) from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def resolve_window(start: str, end: str, now: datetime) -> tuple[datetime, datetime]:
    """Parse a window, cap it at now and at six hours, and reject empty windows."""
    t0, t1 = parse_time(start, now), parse_time(end, now)
    t1 = min(t1, now)
    if t0 >= t1:
        raise ToolError(f"empty time window: start {t0:%Y-%m-%dT%H:%M:%SZ} is not before end")
    if t1 - t0 > MAX_WINDOW:
        t0 = t1 - MAX_WINDOW
    return t0, t1


def check_service(service: str) -> str:
    """Allow only plain service names, so they are safe to put inside a query."""
    if not _SERVICE.match(service):
        raise ToolError(f"invalid service name {service!r}")
    return service


def trim_summary(text: str) -> tuple[str, bool]:
    if len(text) <= MAX_SUMMARY_CHARS:
        return text, False
    return text[: MAX_SUMMARY_CHARS - 40].rstrip() + "\n... (summary trimmed)", True


_SECRET_PATTERNS = (
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [masked]"),
    (
        re.compile(r"(?i)\b(token|api[_-]?key|secret|password|passwd)(\s*[=:]\s*)[^\s,;\"']+"),
        r"\1\2[masked]",
    ),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[email]"),
)


def mask_secrets(text: str) -> str:
    """Mask things that look like credentials or email addresses."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def hhmmss(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%H:%M:%SZ")


def window_text(start: datetime, end: datetime) -> str:
    return f"{start.astimezone(UTC):%Y-%m-%d %H:%M:%S} to {end.astimezone(UTC):%H:%M:%S} UTC"


def fmt_value(value: float | None, unit: str = "") -> str:
    """Human-readable number: 0.283 with unit '%' -> '28.3%'; seconds -> '4.8s' or '250ms'."""
    if value is None:
        return "n/a"
    if unit == "%":
        return f"{value * 100:.1f}%"
    if unit == "s":
        return f"{value:.2f}s" if value >= 1 else f"{value * 1000:.0f}ms"
    if unit == "bytes":
        return f"{value / 1_048_576:.0f}MiB"
    if unit == "rps":
        return f"{value:.2f}/s"
    if abs(value) >= 100 or value == int(value):
        return f"{value:.0f}"
    return f"{value:.3g}"
