"""Creates orders: reserves stock in inventory, charges payments, stores the order."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import text

from aii_sandbox.db import PooledDatabase, PoolExhaustedError
from aii_sandbox.service import DownstreamError, ServiceContext, create_service

_db: PooledDatabase | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (
    id BIGSERIAL PRIMARY KEY,
    order_ref TEXT NOT NULL UNIQUE,
    user_id TEXT NOT NULL,
    total_cents INTEGER NOT NULL,
    status TEXT NOT NULL,
    failure_reason TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""


def db() -> PooledDatabase:
    if _db is None:
        raise RuntimeError("database not initialised")
    return _db


@asynccontextmanager
async def _lifespan(ctx: ServiceContext) -> AsyncIterator[None]:
    global _db
    _db = PooledDatabase(
        "orders",
        os.environ.get("SHOP_DATABASE_URL", "postgresql+asyncpg://shop:shop@shop-db:5432/shop"),
        pool_size=20,
    )
    await _db.wait_until_ready()
    async with _db.connection() as conn:
        await conn.execute(text(SCHEMA))
        await conn.commit()
    try:
        yield
    finally:
        await _db.dispose()


app, ctx = create_service(
    "orders", downstream={"inventory": 3.0, "payments": 8.0}, lifespan=_lifespan
)


class OrderItem(BaseModel):
    product_id: int
    quantity: int = Field(gt=0)
    price_cents: int = Field(gt=0)


class CreateOrder(BaseModel):
    user_id: str
    items: list[OrderItem] = Field(min_length=1)
    total_cents: int = Field(gt=0)


async def _record(order_ref: str, body: CreateOrder, status: str, reason: str | None) -> None:
    try:
        async with db().connection() as conn:
            await conn.execute(
                text(
                    "INSERT INTO orders (order_ref, user_id, total_cents, status, failure_reason) "
                    "VALUES (:ref, :user, :total, :status, :reason)"
                ),
                {
                    "ref": order_ref,
                    "user": body.user_id,
                    "total": body.total_cents,
                    "status": status,
                    "reason": reason,
                },
            )
            await conn.commit()
    except PoolExhaustedError:
        ctx.log.error("could not record order %s: orders pool exhausted", order_ref)


@app.post("/orders")
async def create_order(body: CreateOrder) -> dict[str, Any]:
    order_ref = f"ord_{uuid.uuid4().hex[:12]}"
    try:
        await ctx.client("inventory").request(
            "POST",
            "/reserve",
            json={
                "order_ref": order_ref,
                "items": [i.model_dump(include={"product_id", "quantity"}) for i in body.items],
            },
        )
    except DownstreamError as exc:
        ctx.log.error("Inventory reservation failed for %s: %s", order_ref, exc)
        await _record(order_ref, body, "failed", f"inventory: {exc.detail}")
        raise HTTPException(status_code=503, detail="inventory unavailable") from exc

    try:
        payment = await ctx.client("payments").request(
            "POST",
            "/charge",
            json={
                "order_ref": order_ref,
                "user_id": body.user_id,
                "amount_cents": body.total_cents,
            },
        )
    except DownstreamError as exc:
        if exc.timed_out:
            ctx.log.error("Payment service request timed out for %s", order_ref)
        else:
            ctx.log.error("Payment request failed for %s: %s", order_ref, exc)
        await _record(order_ref, body, "failed", f"payments: {exc.detail}")
        raise HTTPException(
            status_code=504 if exc.timed_out else 502, detail="payment failed"
        ) from exc

    await _record(order_ref, body, "paid", None)
    return {
        "order_ref": order_ref,
        "status": "paid",
        "charge_id": payment["charge_id"],
        "total_cents": body.total_cents,
    }
