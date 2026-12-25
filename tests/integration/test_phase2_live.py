"""Phase 2 against real services.

- Evidence store: Postgres (migrated) + the S3 store. Required in CI (AII_REQUIRE_SERVICES=1).
- MCP servers over stdio against Prometheus and Loki: needs the full sandbox stack
  (`make up`). Skips without it; set AII_REQUIRE_STACK=1 to make it fail instead.
"""

from __future__ import annotations

import os
import socket
from urllib.parse import urlparse

import pytest

from aii_agents.bridge import ToolBridge
from aii_core.config import Settings
from aii_core.ids import IdPrefix, new_id
from aii_evidence import EvidenceStore
from aii_llm.fake import tool_call
from tests.unit.conftest import envelope

pytestmark = pytest.mark.integration


def _reachable(url: str) -> bool:
    parsed = urlparse(url if "://" in url else f"tcp://{url}")
    try:
        with socket.create_connection((parsed.hostname or "localhost", parsed.port or 80), 1):
            return True
    except OSError:
        return False


def _need(url: str, env_flag: str) -> None:
    if _reachable(url):
        return
    message = f"{url} unreachable; run `make up`"
    if os.environ.get(env_flag) == "1":
        pytest.fail(message)
    pytest.skip(message)


@pytest.fixture
def settings() -> Settings:
    return Settings()


async def test_evidence_round_trip_on_postgres_and_s3(settings: Settings) -> None:
    _need(settings.s3_endpoint, "AII_REQUIRE_SERVICES")
    _need(settings.database_url.replace("postgresql://", "tcp://"), "AII_REQUIRE_SERVICES")
    store = EvidenceStore.from_settings(settings)
    try:
        await store.prepare()
        investigation_id = new_id(IdPrefix.INVESTIGATION)
        saved = await store.save(investigation_id, envelope(data={"lines": ["x"] * 1000}))
        record, payload = await store.get(saved.evidence_id)
        assert record.blob_uri.startswith(f"s3://{settings.evidence_bucket}/{investigation_id}/")
        assert len(payload["data"]["lines"]) == 1000
        assert [e.evidence_id for e in await store.list_for_investigation(investigation_id)] == [
            saved.evidence_id
        ]
    finally:
        await store.close()


async def test_mcp_servers_over_stdio_against_the_stack(settings: Settings) -> None:
    _need(settings.prometheus_url, "AII_REQUIRE_STACK")
    _need(settings.loki_url, "AII_REQUIRE_STACK")
    _need(settings.s3_endpoint, "AII_REQUIRE_STACK")
    store = EvidenceStore.from_settings(settings)
    try:
        await store.prepare()
        async with ToolBridge.from_settings(settings, store) as bridge:
            assert len(bridge.tool_specs()) == 8
            outcomes = await bridge.call_many(
                new_id(IdPrefix.INVESTIGATION),
                [
                    tool_call("get_service_overview", {"start": "now-10m", "end": "now"}),
                    tool_call("group_error_patterns", {"start": "now-10m", "end": "now"}),
                ],
                turn=1,
            )
        overview, patterns = outcomes
        assert overview.evidence is not None, overview.content
        assert "gateway" in overview.content["summary"]
        assert patterns.evidence is not None, patterns.content
        assert "ERROR lines" in patterns.content["summary"]
    finally:
        await store.close()
