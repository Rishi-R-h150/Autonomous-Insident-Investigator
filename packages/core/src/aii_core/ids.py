"""ID conventions.

- Incidents use a human-friendly ID: ``INC-YYYY-NNN`` (for example ``INC-2026-001``).
- Everything else uses a prefixed ULID: ``inv_01JD3...``. ULIDs sort by creation
  time, which keeps timelines and log searches in order.
"""

from __future__ import annotations

import re
from enum import StrEnum

from ulid import ULID


class IdPrefix(StrEnum):
    INVESTIGATION = "inv"
    AGENT_RUN = "run"
    TASK = "tsk"
    FINDING = "fnd"
    EVIDENCE = "evd"
    HYPOTHESIS = "hyp"


_INCIDENT_RE = re.compile(r"^INC-(?P<year>\d{4})-(?P<seq>\d{3,})$")
_ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


def new_id(prefix: IdPrefix) -> str:
    """Return a new prefixed ULID, e.g. ``fnd_01JD3Q7K8Z6X2V0M4N5P9R1S2T``."""
    return f"{prefix.value}_{ULID()}"


def is_valid_id(value: str, prefix: IdPrefix) -> bool:
    """Check that ``value`` is a well-formed ID with the given prefix."""
    head, sep, tail = value.partition("_")
    return bool(sep) and head == prefix.value and bool(_ULID_RE.match(tail))


def incident_id(year: int, seq: int) -> str:
    """Format an incident ID. The sequence comes from the database later."""
    if not 1970 <= year <= 9999:
        raise ValueError(f"year out of range: {year}")
    if seq < 1:
        raise ValueError(f"sequence must be >= 1: {seq}")
    return f"INC-{year:04d}-{seq:03d}"


def parse_incident_id(value: str) -> tuple[int, int]:
    """Return ``(year, seq)`` from an incident ID, or raise ``ValueError``."""
    match = _INCIDENT_RE.match(value)
    if match is None:
        raise ValueError(f"not an incident id: {value!r}")
    return int(match["year"]), int(match["seq"])


def is_valid_incident_id(value: str) -> bool:
    return _INCIDENT_RE.match(value) is not None
