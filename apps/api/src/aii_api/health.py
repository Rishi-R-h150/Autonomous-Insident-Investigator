"""Dependency checks used by the readiness endpoint."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import asyncpg
import redis.asyncio as aioredis

CHECK_TIMEOUT_S = 2.0


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    ok: bool
    detail: str = "ok"


async def check_postgres(dsn: str) -> CheckResult:
    try:
        conn = await asyncio.wait_for(asyncpg.connect(dsn), CHECK_TIMEOUT_S)
        try:
            await asyncio.wait_for(conn.fetchval("SELECT 1"), CHECK_TIMEOUT_S)
        finally:
            await conn.close()
    except Exception as exc:
        return CheckResult("postgres", ok=False, detail=type(exc).__name__)
    return CheckResult("postgres", ok=True)


async def check_redis(url: str) -> CheckResult:
    client = aioredis.Redis.from_url(url, socket_connect_timeout=CHECK_TIMEOUT_S)
    try:
        await asyncio.wait_for(client.ping(), CHECK_TIMEOUT_S)
    except Exception as exc:
        return CheckResult("redis", ok=False, detail=type(exc).__name__)
    finally:
        await client.aclose()
    return CheckResult("redis", ok=True)
