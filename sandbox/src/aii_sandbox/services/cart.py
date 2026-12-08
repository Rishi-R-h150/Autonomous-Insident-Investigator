"""Shopping carts in Redis, priced from a Redis-cached product catalog.

Each product is cached under ``catalog:product:{id}``. A miss fetches the
product from inventory, so flushing the cache under load causes a stampede.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

import redis.asyncio as aioredis
from fastapi import HTTPException

from aii_sandbox.inventory_catalog import PRODUCT_IDS
from aii_sandbox.metrics import CACHE_REQUESTS
from aii_sandbox.service import DownstreamError, ServiceContext, create_service

CACHE_PREFIX = "catalog:product:"
CACHE_TTL_S = int(os.environ.get("CATALOG_CACHE_TTL_S", "300"))
_redis: aioredis.Redis | None = None


@asynccontextmanager
async def _lifespan(ctx: ServiceContext) -> AsyncIterator[None]:
    global _redis
    _redis = aioredis.Redis.from_url(
        os.environ.get("CART_REDIS_URL", "redis://shop-redis:6379/0"), decode_responses=True
    )
    try:
        yield
    finally:
        await _redis.aclose()


app, ctx = create_service("cart", downstream={"inventory": 5.0}, lifespan=_lifespan)


def redis_client() -> aioredis.Redis:
    if _redis is None:
        raise RuntimeError("redis not initialised")
    return _redis


async def _fetch_product(product_id: int) -> dict[str, Any]:
    product = await ctx.client("inventory").request("GET", f"/products/{product_id}")
    await redis_client().set(f"{CACHE_PREFIX}{product_id}", json.dumps(product), ex=CACHE_TTL_S)
    return product


async def get_products(product_ids: list[int]) -> dict[int, dict[str, Any]]:
    """Read products through the cache, fetching misses from inventory in parallel."""
    cached = await redis_client().mget([f"{CACHE_PREFIX}{pid}" for pid in product_ids])
    found: dict[int, dict[str, Any]] = {}
    misses: list[int] = []
    for pid, raw in zip(product_ids, cached, strict=True):
        if raw is None:
            misses.append(pid)
        else:
            found[pid] = json.loads(raw)
    CACHE_REQUESTS.labels("cart", "catalog", "hit").inc(len(found))
    CACHE_REQUESTS.labels("cart", "catalog", "miss").inc(len(misses))
    if misses:
        fetched = await asyncio.gather(*(_fetch_product(pid) for pid in misses))
        found.update({int(p["product_id"]): p for p in fetched})
    return found


def _upstream_failure(exc: DownstreamError) -> HTTPException:
    ctx.log.error("catalog lookup failed: %s", exc)
    return HTTPException(status_code=504 if exc.timed_out else 502, detail=str(exc))


@app.get("/catalog")
async def catalog() -> list[dict[str, Any]]:
    try:
        products = await get_products(PRODUCT_IDS)
    except DownstreamError as exc:
        raise _upstream_failure(exc) from exc
    return [products[pid] for pid in PRODUCT_IDS]


@app.get("/cart/{user_id}")
async def get_cart(user_id: str) -> dict[str, Any]:
    key = f"cart:{user_id}"
    r = redis_client()
    lines = cast("dict[str, str]", await r.hgetall(key))  # pyright: ignore[reportGeneralTypeIssues]
    if not lines:
        rng = random.Random(user_id)  # noqa: S311 - stable demo carts per user
        picks = rng.sample(PRODUCT_IDS, k=rng.randint(1, 3))
        lines = {str(pid): str(rng.randint(1, 3)) for pid in picks}
        await r.hset(key, mapping=dict[Any, Any](lines))  # pyright: ignore[reportGeneralTypeIssues]
        await r.expire(key, 3600)
    quantities = {int(pid): int(qty) for pid, qty in lines.items()}
    try:
        products = await get_products(sorted(quantities))
    except DownstreamError as exc:
        raise _upstream_failure(exc) from exc
    items = [
        {
            "product_id": pid,
            "quantity": qty,
            "price_cents": int(products[pid]["price_cents"]),
        }
        for pid, qty in sorted(quantities.items())
    ]
    total = sum(i["price_cents"] * i["quantity"] for i in items)
    return {"user_id": user_id, "items": items, "total_cents": total}


@app.post("/admin/cache/flush", tags=["admin"])
async def flush_cache() -> dict[str, int]:
    """Delete every cached catalog entry. Used by the cache-stampede fault."""
    r = redis_client()
    keys = [key async for key in r.scan_iter(match=f"{CACHE_PREFIX}*", count=500)]
    deleted = await r.delete(*keys) if keys else 0
    return {"deleted": int(deleted)}
