"""Group log lines into templates with Drain3, so 10,000 lines become a handful of patterns."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime

from drain3 import TemplateMiner
from drain3.template_miner_config import TemplateMinerConfig

logging.getLogger("drain3").setLevel(logging.WARNING)


@dataclass
class LogEntry:
    ts: datetime
    service: str
    level: str
    message: str
    trace_id: str | None = None


@dataclass
class Pattern:
    template: str
    count: int = 0
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    services: set[str] = field(default_factory=set)
    example: str = ""
    example_trace_id: str | None = None

    def add(self, entry: LogEntry) -> None:
        self.count += 1
        self.services.add(entry.service)
        if self.first_seen is None or entry.ts < self.first_seen:
            self.first_seen = entry.ts
            self.example = entry.message
            self.example_trace_id = entry.trace_id or self.example_trace_id
        if self.last_seen is None or entry.ts > self.last_seen:
            self.last_seen = entry.ts
        if self.example_trace_id is None and entry.trace_id:
            self.example_trace_id = entry.trace_id


def _miner(similarity: float, depth: int) -> TemplateMiner:
    config = TemplateMinerConfig()
    config.drain_sim_th = similarity
    config.drain_depth = depth
    config.profiling_enabled = False
    return TemplateMiner(config=config)


def group_patterns(
    entries: list[LogEntry], *, similarity: float = 0.4, depth: int = 4
) -> list[Pattern]:
    """Cluster entries into templates. Returns patterns sorted by count, largest first.

    Tokens containing digits (IDs, numbers, durations) become ``<*>``.
    """
    miner = _miner(similarity, depth)
    cluster_of: list[int] = []
    for entry in entries:
        result = miner.add_log_message(entry.message)
        cluster_of.append(int(result["cluster_id"]))
    templates = {c.cluster_id: c.get_template() for c in miner.drain.clusters}
    patterns: dict[int, Pattern] = {}
    for entry, cluster_id in zip(entries, cluster_of, strict=True):
        pattern = patterns.setdefault(cluster_id, Pattern(template=templates[cluster_id]))
        pattern.add(entry)
    return sorted(patterns.values(), key=lambda p: p.count, reverse=True)
