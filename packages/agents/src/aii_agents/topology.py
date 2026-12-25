"""The shop's service topology, given to the agent so it needn't spend tool calls on it.

Phase 5 replaces this static text with the service catalog and the context builder.
"""

from __future__ import annotations

SERVICES: tuple[str, ...] = (
    "gateway",
    "auth",
    "cart",
    "orders",
    "inventory",
    "payments",
    "provider-mock",
)

DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "gateway": ("auth", "cart", "orders"),
    "auth": (),
    "cart": ("inventory", "redis (catalog cache)"),
    "orders": ("inventory", "payments", "postgres"),
    "inventory": (),
    "payments": ("provider-mock", "postgres"),
    "provider-mock": (),
}

TOPOLOGY_TEXT = """\
Services and what each calls (callers -> dependencies):
- gateway: public entry point; calls auth (token check), cart (cart + catalog), orders (checkout).
- auth: validates tokens. No dependencies.
- cart: carts in Redis; prices items from a Redis catalog cache, refilled from inventory on a miss.
- orders: creates orders; calls inventory (reserve stock) then payments (charge); writes to Postgres.
- inventory: product catalog and stock; lookups share a small worker pool.
- payments: charges orders; holds a pooled Postgres connection while calling provider-mock.
- provider-mock: the external payment provider (outside the shop's control).
Checkout path: gateway -> cart -> orders -> inventory + payments -> provider-mock.
An error or slowdown in a dependency shows up in every service above it, so the deepest
unhealthy service on the path is usually where the cause is."""
