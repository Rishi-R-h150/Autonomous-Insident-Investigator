"""ToolBridge: the only way the agent reaches the outside world.

It connects to the MCP servers, runs the tool calls the model asks for, and saves every
result to the evidence store *before* returning anything. The model gets back only
``{evidence_id, summary, truncated}``, or ``{error}`` with no ID.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any

from mcp import Client, StdioServerParameters
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent

from aii_core.config import Settings
from aii_evidence import EvidenceStore
from aii_llm import ToolCall, ToolSpec
from aii_schemas import Evidence, ToolCallRecord

log = logging.getLogger("aii.bridge")

ServerTarget = MCPServer | StdioServerParameters


@dataclass(frozen=True)
class ToolOutcome:
    call: ToolCall
    content: dict[str, Any]
    """What the model receives for this call."""
    record: ToolCallRecord
    evidence: Evidence | None = None


def stdio_server(module: str, env: Mapping[str, str]) -> StdioServerParameters:
    """Run an MCP server module with this interpreter, so it has the same packages."""
    return StdioServerParameters(command=sys.executable, args=["-m", module], env=dict(env))


def default_servers(settings: Settings) -> dict[str, ServerTarget]:
    return {
        "prometheus": stdio_server(
            "aii_mcp.prometheus", {"PROMETHEUS_URL": settings.prometheus_url}
        ),
        "loki": stdio_server("aii_mcp.loki", {"LOKI_URL": settings.loki_url}),
    }


def _text(result: CallToolResult) -> str:
    return "\n".join(block.text for block in result.content if isinstance(block, TextContent))


def _envelope(result: CallToolResult) -> dict[str, Any] | None:
    data = result.structured_content
    if isinstance(data, dict) and set(data) == {"result"} and isinstance(data["result"], dict):
        data = data["result"]
    if not isinstance(data, dict):
        try:
            data = json.loads(_text(result))
        except ValueError:
            return None
    return data if isinstance(data, dict) and "summary" in data else None


class ToolBridge:
    def __init__(
        self,
        servers: Mapping[str, ServerTarget],
        store: EvidenceStore,
        *,
        tool_timeout_s: float = 20.0,
    ) -> None:
        self._servers = dict(servers)
        self.store = store
        self.tool_timeout_s = tool_timeout_s
        self._stack: AsyncExitStack | None = None
        self._tools: dict[str, tuple[Client, ToolSpec]] = {}

    @classmethod
    def from_settings(cls, settings: Settings, store: EvidenceStore) -> ToolBridge:
        return cls(default_servers(settings), store, tool_timeout_s=settings.tool_timeout_s)

    async def __aenter__(self) -> ToolBridge:
        stack = AsyncExitStack()
        try:
            for name, target in self._servers.items():
                client = await stack.enter_async_context(Client(target))
                listing = await client.list_tools()
                for tool in listing.tools:
                    if tool.name in self._tools:
                        raise ValueError(f"tool {tool.name!r} is offered by two servers")
                    spec = ToolSpec(
                        name=tool.name,
                        description=tool.description or "",
                        parameters=tool.input_schema,
                    )
                    self._tools[tool.name] = (client, spec)
                log.info("connected to MCP server %s with %d tools", name, len(listing.tools))
        except BaseException:
            await stack.aclose()
            raise
        self._stack = stack
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._stack is not None:
            await self._stack.aclose()
            self._stack = None
        self._tools.clear()

    def tool_specs(self) -> list[ToolSpec]:
        return [spec for _, spec in self._tools.values()]

    async def call(self, investigation_id: str, call: ToolCall, *, turn: int) -> ToolOutcome:
        started = time.perf_counter()
        evidence: Evidence | None = None
        error: str | None = None
        entry = self._tools.get(call.name)
        if entry is None:
            error = f"unknown tool {call.name!r}; available: {', '.join(sorted(self._tools))}"
        else:
            client, _ = entry
            try:
                async with asyncio.timeout(self.tool_timeout_s):
                    result = await client.call_tool(call.name, call.args)
            except TimeoutError:
                error = f"tool timed out after {self.tool_timeout_s:g}s"
            except Exception as exc:
                error = f"tool call failed: {type(exc).__name__}: {exc}"
            else:
                if result.is_error:
                    error = _text(result) or "tool reported an error"
                else:
                    envelope = _envelope(result)
                    if envelope is None:
                        error = "tool returned an unexpected result shape"
                    else:
                        try:
                            evidence = await self.store.save(
                                investigation_id, envelope, args=call.args
                            )
                        except Exception as exc:
                            error = f"could not store the result: {type(exc).__name__}: {exc}"
        duration_ms = (time.perf_counter() - started) * 1000
        if evidence is not None:
            content: dict[str, Any] = {
                "evidence_id": evidence.evidence_id,
                "summary": evidence.summary,
                "truncated": evidence.truncated,
            }
        else:
            content = {"error": error or "unknown error"}
        record = ToolCallRecord(
            turn=turn,
            name=call.name,
            args=dict(call.args),
            evidence_id=evidence.evidence_id if evidence else None,
            summary=evidence.summary if evidence else None,
            error=None if evidence else content["error"],
            truncated=evidence.truncated if evidence else False,
            duration_ms=duration_ms,
        )
        log.info(
            "tool.call name=%s evidence_id=%s duration_ms=%.0f error=%s",
            call.name,
            record.evidence_id,
            duration_ms,
            record.error,
        )
        return ToolOutcome(call=call, content=content, record=record, evidence=evidence)

    async def call_many(
        self, investigation_id: str, calls: Sequence[ToolCall], *, turn: int
    ) -> list[ToolOutcome]:
        """Run one turn's calls concurrently. Results keep the order of ``calls``."""
        return list(
            await asyncio.gather(*(self.call(investigation_id, c, turn=turn) for c in calls))
        )
