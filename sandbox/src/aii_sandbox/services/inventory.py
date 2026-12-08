"""Product catalog and stock. Lookups share a small worker pool, like a real DB."""

from __future__ import annotations

import asyncio
import random

from fastapi import HTTPException
from pydantic import BaseModel, Field

from aii_sandbox.inventory_catalog import PRODUCT_IDS
from aii_sandbox.service import create_service

app, ctx = create_service("inventory")

_rng = random.Random(7)  # noqa: S311 - deterministic catalog
PRODUCTS: dict[int, dict[str, int | str]] = {
    pid: {"product_id": pid, "name": f"Product {pid}", "price_cents": _rng.randint(500, 15000)}
    for pid in PRODUCT_IDS
}
STOCK: dict[int, int] = dict.fromkeys(PRODUCTS, 10_000)
# Lookups are capacity-limited, so a cache stampede shows up as queueing latency.
_lookup_slots = asyncio.Semaphore(4)
_jitter = random.Random()  # noqa: S311 - simulation


class ReserveItem(BaseModel):
    product_id: int
    quantity: int = Field(gt=0)


class ReserveRequest(BaseModel):
    order_ref: str
    items: list[ReserveItem] = Field(min_length=1)


@app.get("/products")
async def list_products() -> list[dict[str, int | str]]:
    async with _lookup_slots:
        await asyncio.sleep(_jitter.uniform(0.02, 0.04))
    return list(PRODUCTS.values())


@app.get("/products/{product_id}")
async def get_product(product_id: int) -> dict[str, int | str]:
    product = PRODUCTS.get(product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="unknown product")
    async with _lookup_slots:
        await asyncio.sleep(_jitter.uniform(0.04, 0.06))
    return product


@app.post("/reserve")
async def reserve(request: ReserveRequest) -> dict[str, str | int]:
    await asyncio.sleep(_jitter.uniform(0.005, 0.015))
    for item in request.items:
        if item.product_id not in STOCK:
            raise HTTPException(status_code=404, detail=f"unknown product {item.product_id}")
        if STOCK[item.product_id] < item.quantity:
            STOCK[item.product_id] += 10_000  # restock: the sandbox never runs out
        STOCK[item.product_id] -= item.quantity
    return {"order_ref": request.order_ref, "status": "reserved", "lines": len(request.items)}
