from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from metomail.api import client_address, ctx_of
from metomail.auth import SESSION_COOKIE, SESSION_MAX_AGE, Auth

router = APIRouter(tags=["auth"])


class LoginBody(BaseModel):
    password: str


class SetupBody(BaseModel):
    token: str
    password: str


class PasswordBody(BaseModel):
    current: str
    new: str


def _too_many(auth: Auth, client: str) -> HTTPException:
    wait = auth.retry_after(client)
    minutes = max(1, -(-wait // 60))
    return HTTPException(
        status_code=429,
        detail=f"Too many attempts. Try again in {minutes} minute{'s' if minutes > 1 else ''}.",
        headers={"Retry-After": str(max(1, wait))},
    )


def _start_session(request: Request, response: Response) -> dict[str, object]:
    ctx = ctx_of(request)
    token, csrf = ctx.auth.create_session()
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        path="/",
    )
    return {"ok": True, "csrf_token": csrf}


@router.get("/auth/status")
def status(request: Request) -> dict[str, object]:
    ctx = ctx_of(request)
    if not ctx.auth.enabled:
        return {
            "auth_required": False,
            "authenticated": True,
            "setup_required": False,
            "csrf_token": None,
        }
    session = ctx.auth.get_session(request.cookies.get(SESSION_COOKIE))
    return {
        "auth_required": True,
        "authenticated": session is not None,
        "setup_required": not ctx.auth.has_password,
        "csrf_token": session.csrf_token if session else None,
    }


@router.post("/auth/setup")
async def setup(body: SetupBody, request: Request, response: Response) -> dict[str, object]:
    ctx = ctx_of(request)
    client = client_address(request)
    if ctx.auth.has_password:
        raise HTTPException(status_code=409, detail="Already set up")
    if not ctx.auth.begin_attempt(client):
        raise _too_many(ctx.auth, client)
    if not ctx.auth.check_setup_token(body.token.strip()):
        raise HTTPException(
            status_code=403,
            detail="Wrong setup code. It is in the server log, or run: metomail setup-code",
        )
    ctx.auth.succeeded(client)
    await asyncio.to_thread(ctx.auth.set_password, body.password)
    return _start_session(request, response)


@router.post("/auth/login")
async def login(body: LoginBody, request: Request, response: Response) -> dict[str, object]:
    ctx = ctx_of(request)
    client = client_address(request)
    if not ctx.auth.begin_attempt(client):
        raise _too_many(ctx.auth, client)
    if not await asyncio.to_thread(ctx.auth.check_password, body.password):
        raise HTTPException(status_code=401, detail="Wrong password")
    ctx.auth.succeeded(client)
    return _start_session(request, response)


@router.post("/auth/logout")
def logout(request: Request, response: Response) -> dict[str, object]:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        ctx_of(request).auth.destroy_session(token)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return {"ok": True}


@router.post("/auth/password")
async def change_password(
    body: PasswordBody, request: Request, response: Response
) -> dict[str, object]:
    ctx = ctx_of(request)
    client = client_address(request)
    if not ctx.auth.begin_attempt(client):
        raise _too_many(ctx.auth, client)
    if not await asyncio.to_thread(ctx.auth.check_password, body.current):
        raise HTTPException(status_code=403, detail="The current password is wrong")
    ctx.auth.succeeded(client)
    await asyncio.to_thread(ctx.auth.set_password, body.new)
    return _start_session(request, response)
