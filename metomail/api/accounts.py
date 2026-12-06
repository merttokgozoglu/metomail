from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import smtplib
import ssl
from collections.abc import AsyncIterator
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from metomail import mbsync, providers
from metomail.accounts import Account, AccountError, Server
from metomail.api import ctx_of, service_of
from metomail.imap import ImapError, probe
from metomail.maildir import write_notmuch_config

router = APIRouter(tags=["accounts"])
log = logging.getLogger("metomail.api")


class ServerBody(BaseModel):
    host: str = Field(max_length=253)
    port: int = Field(ge=1, le=65535)
    security: Literal["ssl", "starttls", "none"] = "ssl"
    username: str = Field(max_length=320)

    def to_server(self) -> Server:
        return Server(self.host.strip(), self.port, self.security, self.username.strip())


class DetectBody(BaseModel):
    email: str = Field(max_length=254)


class TestBody(BaseModel):
    email: str = Field(max_length=254)
    imap: ServerBody
    password: str = Field(min_length=1, max_length=1024)
    smtp: ServerBody | None = None
    smtp_password: str | None = Field(default=None, max_length=1024)


class CreateBody(TestBody):
    name: str = Field(default="", max_length=200)


class UpdateBody(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    signature: str | None = Field(default=None, max_length=10_000)
    sync_enabled: bool | None = None
    save_sent: bool | None = None
    imap: ServerBody | None = None
    smtp: ServerBody | None = None
    password: str | None = Field(default=None, max_length=1024)
    smtp_password: str | None = Field(default=None, max_length=1024)
    roles: dict[str, str] | None = None


class OrderBody(BaseModel):
    ids: list[str]


def _status(request: Request, account_id: str) -> dict[str, Any]:
    worker = ctx_of(request).engine.get(account_id)
    return worker.status.to_dict() if worker else {"state": "idle"}


def _public(request: Request, account: Account) -> dict[str, Any]:
    data = account.public()
    data["status"] = _status(request, account.id)
    return data


def _probe(server: Server, password: str) -> dict[str, Any]:
    try:
        return probe(server, password).to_dict()
    except ImapError as exc:
        raise HTTPException(
            status_code=422, detail={"message": str(exc), "kind": exc.kind}
        ) from exc


def _check_smtp(server: Server, password: str) -> None:
    context = ssl.create_default_context()
    try:
        conn: smtplib.SMTP
        if server.security == "ssl":
            conn = smtplib.SMTP_SSL(server.host, server.port, timeout=20, context=context)
        else:
            conn = smtplib.SMTP(server.host, server.port, timeout=20)
            if server.security == "starttls":
                conn.starttls(context=context)
        try:
            if server.username:
                conn.login(server.username, password)
        finally:
            with contextlib.suppress(smtplib.SMTPException):
                conn.quit()
    except smtplib.SMTPAuthenticationError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": "The SMTP server rejected the login", "kind": "auth"},
        ) from exc
    except ssl.SSLError as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": f"SMTP TLS error: {exc.reason or exc}", "kind": "tls"},
        ) from exc
    except (TimeoutError, smtplib.SMTPException, OSError) as exc:
        raise HTTPException(
            status_code=422,
            detail={"message": f"Cannot reach the SMTP server: {exc}", "kind": "network"},
        ) from exc


@router.get("/accounts")
def list_accounts(request: Request) -> dict[str, Any]:
    ctx = ctx_of(request)
    return {"accounts": [_public(request, a) for a in ctx.accounts.all()]}


@router.post("/accounts/detect")
def detect(body: DetectBody) -> dict[str, Any]:
    if "@" not in body.email:
        raise HTTPException(status_code=400, detail="Enter an email address")
    return providers.suggest(body.email)


@router.post("/accounts/test")
def test_account(body: TestBody) -> dict[str, Any]:
    result = _probe(body.imap.to_server(), body.password)
    if body.smtp:
        _check_smtp(body.smtp.to_server(), body.smtp_password or body.password)
        result["smtp_ok"] = True
    return result


@router.post("/accounts", status_code=201)
def create_account(body: CreateBody, request: Request) -> dict[str, Any]:
    ctx = ctx_of(request)
    email = body.email.strip()
    preset = providers.preset_for(email)
    if preset and not preset.supported:
        raise HTTPException(status_code=422, detail={"message": preset.note, "kind": "provider"})
    found = _probe(body.imap.to_server(), body.password)
    if body.smtp:
        _check_smtp(body.smtp.to_server(), body.smtp_password or body.password)
    account = Account(
        id=ctx.accounts.new_id(email),
        email=email,
        name=body.name.strip(),
        imap=body.imap.to_server(),
        smtp=body.smtp.to_server() if body.smtp else None,
        provider=preset.id if preset else found["provider"],
        topology=found["topology"],
        roles=found["roles"],
        separator=found["separator"],
        gmail_labels=bool(found["gmail_labels"]),
        save_sent=found["topology"] != "allmail",
    )
    try:
        ctx.accounts.save(
            account, imap_password=body.password, smtp_password=body.smtp_password or None
        )
    except AccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_notmuch_config(account, ctx.accounts)
    mbsync.write_config(account, ctx.accounts)
    ctx.attach(account)
    return _public(request, account)


@router.get("/accounts/{account_id}")
def get_account(account_id: str, request: Request) -> dict[str, Any]:
    return _public(request, service_of(request, account_id).account)


@router.patch("/accounts/{account_id}")
def update_account(account_id: str, body: UpdateBody, request: Request) -> dict[str, Any]:
    ctx = ctx_of(request)
    # Work on a copy: a rejected change must not linger in the running server.
    account = copy.deepcopy(service_of(request, account_id).account)
    for name in ("name", "signature", "sync_enabled", "save_sent"):
        value = getattr(body, name)
        if value is not None:
            setattr(
                account, name, value.strip() if isinstance(value, str) and name == "name" else value
            )
    if body.smtp is not None:
        account.smtp = body.smtp.to_server()
    if body.imap is not None or body.password:
        server = body.imap.to_server() if body.imap else account.imap
        password = body.password or ctx.accounts.password(account_id)
        found = _probe(server, password)
        account.imap = server
        # Keep folders the user assigned unless the server now names its own.
        account.roles = {**account.roles, **found["roles"]}
        account.topology = found["topology"]
        account.separator, account.gmail_labels = found["separator"], found["gmail_labels"]
    if body.roles is not None:
        # Only real folders can be assigned; virtual views (all, flagged,
        # important) are Gmail's business and are never mirrored elsewhere.
        allowed = {"sent", "drafts", "trash", "spam", "archive"}
        if set(body.roles) - allowed:
            raise HTTPException(
                status_code=400,
                detail="Only sent, drafts, trash, spam and archive folders can be assigned",
            )
        account.roles = {**account.roles, **{k: v for k, v in body.roles.items() if v}}
    try:
        ctx.accounts.save(
            account, imap_password=body.password or None, smtp_password=body.smtp_password
        )
    except AccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_notmuch_config(account, ctx.accounts)
    svc = ctx.attach(account)
    svc.kick()
    return _public(request, account)


@router.delete("/accounts/{account_id}")
def delete_account(account_id: str, request: Request, delete_mail: bool = False) -> dict[str, Any]:
    ctx = ctx_of(request)
    service_of(request, account_id)
    # Forget the record first, so no request can bring a worker back to life
    # while this one waits for the running sync to stop.
    ctx.accounts.forget(account_id)
    lock = ctx.detach(account_id)
    if lock is not None and not lock.acquire(timeout=60):
        log.error("Sync of %s did not stop; its files are left in place", account_id)
        raise HTTPException(
            status_code=409,
            detail="The account was removed, but its sync did not stop in time; "
            "its files are kept and can be deleted after a restart",
        )
    try:
        ctx.accounts.delete(account_id, delete_mail=delete_mail)
    finally:
        if lock is not None:
            lock.release()
    return {"ok": True}


@router.post("/accounts/order")
def reorder(body: OrderBody, request: Request) -> dict[str, Any]:
    ctx_of(request).accounts.reorder(body.ids)
    return {"ok": True}


@router.post("/accounts/{account_id}/sync")
def sync_now(account_id: str, request: Request) -> dict[str, Any]:
    service_of(request, account_id).kick()
    return {"ok": True, "status": _status(request, account_id)}


@router.get("/sync/status")
def sync_status(request: Request) -> dict[str, Any]:
    ctx = ctx_of(request)
    return {a.id: _status(request, a.id) for a in ctx.accounts.all()}


@router.get("/sync/stream")
async def sync_stream(request: Request) -> StreamingResponse:
    """Server-sent events with every account's sync status whenever it changes."""

    async def events() -> AsyncIterator[str]:
        last = ""
        quiet = 0
        while not await request.is_disconnected():
            state = json.dumps(sync_status(request), sort_keys=True)
            if state != last:
                last, quiet = state, 0
                yield f"event: sync\ndata: {state}\n\n"
            else:
                quiet += 1
                if quiet % 15 == 0:
                    yield ": keep-alive\n\n"
            await asyncio.sleep(1)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
