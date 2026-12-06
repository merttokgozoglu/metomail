"""HTTP API. Every route is under /api and, unless listed in
``metomail.app.PUBLIC_API``, requires a session."""

from __future__ import annotations

from fastapi import HTTPException, Request

from metomail.context import AppContext
from metomail.service import AccountService


def ctx_of(request: Request) -> AppContext:
    ctx: AppContext = request.app.state.ctx
    return ctx


def service_of(request: Request, account_id: str) -> AccountService:
    svc = ctx_of(request).service(account_id)
    if svc is None:
        raise HTTPException(status_code=404, detail="No such account")
    return svc


def client_address(request: Request) -> str:
    # uvicorn has already applied X-Forwarded-For from trusted proxies only
    # (METOMAIL_TRUSTED_PROXIES), so the socket peer is the client here.
    return request.client.host if request.client else "unknown"
