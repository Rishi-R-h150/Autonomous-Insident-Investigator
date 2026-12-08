"""External payment provider stand-in. Normally answers in 60-180 ms."""

from __future__ import annotations

import asyncio
import random
import uuid

from pydantic import BaseModel, Field

from aii_sandbox.service import create_service

app, ctx = create_service("provider-mock")
_rng = random.Random()  # noqa: S311 - simulation


class ChargeRequest(BaseModel):
    amount_cents: int = Field(gt=0)
    currency: str = "USD"
    reference: str


@app.post("/v1/charges")
async def create_charge(request: ChargeRequest) -> dict[str, str | int]:
    await asyncio.sleep(_rng.uniform(0.06, 0.18))
    return {
        "id": f"ch_{uuid.uuid4().hex[:16]}",
        "status": "succeeded",
        "amount_cents": request.amount_cents,
        "reference": request.reference,
    }
