from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from aii_evidence import EvidenceStore, LocalBlobStore
from aii_evidence.tables import metadata


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[EvidenceStore]:
    """An evidence store on SQLite and a local folder: no Docker needed."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'evidence.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(metadata.create_all)
    evidence_store = EvidenceStore(engine, LocalBlobStore(tmp_path / "blobs"))
    yield evidence_store
    await evidence_store.close()


def envelope(
    tool: str = "get_error_logs",
    summary: str = "12 ERROR lines from payments",
    data: dict[str, Any] | None = None,
    source: str = "logs",
    truncated: bool = False,
) -> dict[str, Any]:
    return {
        "tool": tool,
        "source": source,
        "query": '{service_name="payments"} | severity_text="ERROR"',
        "time_range": {
            "start": datetime(2026, 12, 2, 16, 0, tzinfo=UTC).isoformat(),
            "end": datetime(2026, 12, 2, 16, 15, tzinfo=UTC).isoformat(),
        },
        "summary": summary,
        "data": data if data is not None else {"lines": ["a", "b"]},
        "truncated": truncated,
    }
