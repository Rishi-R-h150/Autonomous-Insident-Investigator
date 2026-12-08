"""Public entry point. Checkout runs gateway -> cart -> orders -> inventory + payments."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import Header, HTTPException

from aii_sandbox.service import DownstreamError, create_service

app, ctx = create_service("gateway", downstream={"auth": 2.0, "cart": 5.0, "orders": 10.0})


def _fail(action: str, exc: DownstreamError) -> HTTPException:
    if exc.status == 401:
        return HTTPException(status_code=401, detail="unauthorized")
    ctx.log.error("%s failed: %s", action, exc)
    return HTTPException(status_code=504 if exc.timed_out else 502, detail=f"{action} failed")


async def _authenticate(authorization: str | None) -> str:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="missing bearer token")
    try:
        result = await ctx.client("auth").request(
            "POST", "/verify", json={"token": authorization.removeprefix("Bearer ")}
        )
    except DownstreamError as exc:
        raise _fail("authentication", exc) from exc
    return str(result["user_id"])


@app.get("/products")
async def products() -> Any:
    try:
        return await ctx.client("cart").request("GET", "/catalog")
    except DownstreamError as exc:
        raise _fail("product listing", exc) from exc


@app.get("/cart")
async def cart(authorization: Annotated[str | None, Header()] = None) -> Any:
    user_id = await _authenticate(authorization)
    try:
        return await ctx.client("cart").request("GET", f"/cart/{user_id}")
    except DownstreamError as exc:
        raise _fail("cart lookup", exc) from exc


@app.post("/checkout")
async def checkout(authorization: Annotated[str | None, Header()] = None) -> Any:
    user_id = await _authenticate(authorization)
    try:
        user_cart = await ctx.client("cart").request("GET", f"/cart/{user_id}")
    except DownstreamError as exc:
        raise _fail("checkout cart lookup", exc) from exc
    if not user_cart["items"]:
        raise HTTPException(status_code=400, detail="cart is empty")
    try:
        return await ctx.client("orders").request(
            "POST",
            "/orders",
            json={
                "user_id": user_id,
                "items": user_cart["items"],
                "total_cents": user_cart["total_cents"],
            },
        )
    except DownstreamError as exc:
        raise _fail("checkout", exc) from exc
