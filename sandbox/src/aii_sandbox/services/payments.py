"""Charges orders through the external provider and records payments in Postgres.

It holds a pooled DB connection across the provider call, which is a common
real-world pattern and makes pool size and provider latency interact.

Deploy config:
- ``pool_size`` (default 50): connection pool size. The bad-config fault sets 5.
- ``leak_connections`` (default false): the v1.9.0 bug. Each charge opens an
  extra connection for an "idempotency check" and never returns it.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text

from aii_sandbox.db import PooledDatabase, PoolExhaustedError
from aii_sandbox.faults import DeployState
from aii_sandbox.service import DownstreamError, ServiceContext, create_service

DEFAULT_CONFIG: dict[str, Any] = {"pool_size": 50, "leak_connections": False}
# A fraud/risk score lookup run inside the charge transaction (simulated with pg_sleep).
RISK_CHECK_S = float(os.environ.get("RISK_CHECK_S", "0.2"))
_db: PooledDatabase | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS payments (
    id BIGSERIAL PRIMARY KEY,
    order_ref TEXT NOT NULL,
    user_id TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    status TEXT NOT NULL,
    provider_charge_id TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


def db() -> PooledDatabase:
    if _db is None:
        raise RuntimeError("database not initialised")
    return _db


def _pool_size(config: dict[str, Any]) -> int:
    size = config.get("pool_size", DEFAULT_CONFIG["pool_size"])
    if not isinstance(size, int) or not 1 <= size <= 200:
        raise ValueError("pool_size must be an integer between 1 and 200")
    return size


@asynccontextmanager
async def _lifespan(ctx: ServiceContext) -> AsyncIterator[None]:
    global _db
    _db = PooledDatabase(
        "payments",
        os.environ.get("SHOP_DATABASE_URL", "postgresql+asyncpg://shop:shop@shop-db:5432/shop"),
        pool_size=_pool_size(ctx.deploy.config),
        pool_timeout_s=float(os.environ.get("DB_POOL_TIMEOUT_S", "2")),
    )
    await _db.wait_until_ready()
    async with _db.connection() as conn:
        await conn.execute(text(SCHEMA))
        await conn.commit()
    try:
        yield
    finally:
        await _db.dispose()


async def _on_deploy(state: DeployState) -> None:
    unknown = set(state.config) - set(DEFAULT_CONFIG)
    if unknown:
        raise ValueError(f"unknown config keys: {sorted(unknown)}")
    await db().reconfigure(_pool_size(state.config))


app, ctx = create_service(
    "payments",
    default_config=DEFAULT_CONFIG,
    downstream={"provider-mock": 6.0},
    on_deploy=_on_deploy,
    lifespan=_lifespan,
)


class ChargeRequest(BaseModel):
    order_ref: str
    user_id: str
    amount_cents: int = Field(gt=0)


def _pool_exhausted(exc: PoolExhaustedError) -> HTTPException:
    database = db()
    ctx.log.error(
        "Connection acquisition timeout after %dms (%s)", int(database.pool_timeout_s * 1000), exc
    )
    ctx.log.error(
        "Connection pool exhausted: in_use=%d size=%d", database._in_use(), database.pool_size
    )
    return HTTPException(status_code=503, detail="connection pool exhausted")


@app.post("/charge")
async def charge(request: ChargeRequest) -> dict[str, Any]:
    database = db()
    if ctx.deploy.config.get("leak_connections"):
        try:
            await database.leak_connection()
        except PoolExhaustedError as exc:
            raise _pool_exhausted(exc) from exc
    try:
        async with database.connection() as conn:
            payment_id = await conn.scalar(
                text(
                    "INSERT INTO payments (order_ref, user_id, amount_cents, status) "
                    "VALUES (:ref, :user, :amount, 'pending') RETURNING id"
                ),
                {"ref": request.order_ref, "user": request.user_id, "amount": request.amount_cents},
            )
            await conn.execute(text("SELECT pg_sleep(:seconds)"), {"seconds": RISK_CHECK_S})
            try:
                result = await ctx.client("provider-mock").request(
                    "POST",
                    "/v1/charges",
                    json={"amount_cents": request.amount_cents, "reference": request.order_ref},
                )
            except DownstreamError as exc:
                if exc.timed_out:
                    ctx.log.error("Payment provider request timed out for %s", request.order_ref)
                else:
                    ctx.log.error("Payment provider error for %s: %s", request.order_ref, exc)
                await conn.execute(
                    text("UPDATE payments SET status = 'failed' WHERE id = :id"),
                    {"id": payment_id},
                )
                await conn.commit()
                raise HTTPException(
                    status_code=504 if exc.timed_out else 502, detail=str(exc)
                ) from exc
            await conn.execute(
                text(
                    "UPDATE payments SET status = 'succeeded', provider_charge_id = :charge "
                    "WHERE id = :id"
                ),
                {"charge": result["id"], "id": payment_id},
            )
            await conn.commit()
    except PoolExhaustedError as exc:
        raise _pool_exhausted(exc) from exc
    return {"payment_id": payment_id, "status": "succeeded", "charge_id": result["id"]}
