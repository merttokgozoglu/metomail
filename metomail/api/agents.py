"""Agent tokens: created, listed and revoked by the signed-in user only (agent
tokens themselves are refused here, see ``metomail.agents.ROUTES``)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from metomail.agents import TokenError
from metomail.api import client_address, ctx_of

router = APIRouter(tags=["agents"])
log = logging.getLogger("metomail.agents")


class TokenBody(BaseModel):
    name: str = Field(max_length=500)
    scopes: list[str] = Field(default_factory=list, max_length=10)
    expires_days: int | None  # required; null is "never"
    # The login password: a stolen session alone must not mint a token that
    # outlives it.
    password: str = Field(default="", max_length=1024)


@router.get("/agent-tokens")
def list_tokens(request: Request) -> dict[str, Any]:
    return {"tokens": [t.public() for t in ctx_of(request).agents.all()]}


@router.post("/agent-tokens", status_code=201)
async def create_token(body: TokenBody, request: Request) -> dict[str, Any]:
    ctx = ctx_of(request)
    if ctx.auth.enabled and ctx.auth.has_password:
        client = client_address(request)
        if not ctx.auth.begin_attempt(client):
            raise HTTPException(status_code=429, detail="Too many attempts; try again later")
        if not await asyncio.to_thread(ctx.auth.check_password, body.password):
            raise HTTPException(status_code=403, detail="The password is wrong")
        ctx.auth.succeeded(client)
    try:
        secret, token = ctx.agents.create(body.name, body.scopes, body.expires_days)
    except TokenError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    scopes = ",".join(token.public()["scopes"])
    log.info("Agent token %r (%s) created: %s", token.name, token.prefix, scopes)
    return {"token": secret, "info": token.public()}


@router.delete("/agent-tokens/{token_id}")
def revoke_token(token_id: str, request: Request) -> dict[str, Any]:
    if not ctx_of(request).agents.revoke(token_id):
        raise HTTPException(status_code=404, detail="No such token")
    log.info("Agent token %s revoked", token_id)
    return {"ok": True}
