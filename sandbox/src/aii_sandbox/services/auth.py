"""Validates bearer tokens. Tokens look like ``user-42``."""

from __future__ import annotations

import asyncio
import re

from fastapi import HTTPException
from pydantic import BaseModel

from aii_sandbox.service import create_service

app, ctx = create_service("auth")
_TOKEN = re.compile(r"^user-(\d{1,6})$")


class VerifyRequest(BaseModel):
    token: str


@app.post("/verify")
async def verify(request: VerifyRequest) -> dict[str, str]:
    await asyncio.sleep(0.003)
    match = _TOKEN.match(request.token)
    if match is None:
        ctx.log.warning("rejected invalid token")
        raise HTTPException(status_code=401, detail="invalid token")
    return {"user_id": f"user-{match.group(1)}"}
