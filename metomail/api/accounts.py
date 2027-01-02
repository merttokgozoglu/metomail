from __future__ import annotations

import asyncio
import copy
import json
import logging
import shutil
from collections.abc import AsyncIterator
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from metomail import mbsync, providers, smtp
from metomail.accounts import Account, AccountError, Server
from metomail.api import ctx_of, service_of
from metomail.auth import SESSION_COOKIE
from metomail.credentials import Credential, Password
from metomail.imap import ImapError, probe
from metomail.importer import not_whole
from metomail.maildir import role_folder, write_notmuch_config
from metomail.oauth import OAuthError

router = APIRouter(tags=["accounts"])
SESSION_CHECK_EVERY = 15  # seconds between session checks of a live stream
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


class LocalBody(BaseModel):
    email: str = Field(max_length=254)
    name: str = Field(default="", max_length=200)


class UpdateBody(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    signature: str | None = Field(default=None, max_length=10_000)
    sync_enabled: bool | None = None
    save_sent: bool | None = None
    imap: ServerBody | None = None
    smtp: ServerBody | None = None
    smtp_off: bool | None = None  # stop sending from this account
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
    # Messages the mail server refused to take, kept in the data directory.
    data["unfiled"] = len(ctx_of(request).accounts.unfiled(account.id))
    # The folders of the roles as the actions name them; "roles" has them as
    # the server spells them.
    data["role_folders"] = {role: role_folder(account, role) for role in account.roles}
    return data


def _probe(server: Server, credential: str | Credential) -> dict[str, Any]:
    try:
        return probe(server, credential).to_dict()
    except ImapError as exc:
        message, kind = providers.explain(server, "imap", exc) or (str(exc), exc.kind)
        raise HTTPException(status_code=422, detail={"message": message, "kind": kind}) from exc


def _check_smtp(server: Server, credential: str | Credential) -> None:
    try:
        smtp.check(server, credential)
    except smtp.SendError as exc:
        message, kind = providers.explain(server, "smtp", exc) or (str(exc), exc.kind)
        raise HTTPException(status_code=422, detail={"message": message, "kind": kind}) from exc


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
        prefix=found["prefix"],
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


@router.post("/accounts/local", status_code=201)
def create_local_account(body: LocalBody, request: Request) -> dict[str, Any]:
    """A local archive: no server, filled by importing exports and backups
    (Tuta, old Maildirs). The address is what it is shown and searched as."""
    ctx = ctx_of(request)
    try:
        account = ctx.accounts.create_local(body.email.strip(), body.name.strip())
    except AccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_notmuch_config(account, ctx.accounts)
    ctx.attach(account)
    return _public(request, account)


@router.get("/accounts/{account_id}")
def get_account(account_id: str, request: Request) -> dict[str, Any]:
    return _public(request, service_of(request, account_id).account)


@router.get("/accounts/{account_id}/documents")
def documents(account_id: str, request: Request) -> dict[str, Any]:
    """How far the reading of attached documents is, for searching in them."""
    index = service_of(request, account_id).documents
    if index is None:
        return {"searched": False, "unreadable": "", "unsearched": None}
    return {
        "searched": not index.unreadable,
        "unreadable": index.unreadable,
        "unsearched": index.unsearched(),
        **index.counts(),
    }


@router.patch("/accounts/{account_id}")
def update_account(account_id: str, body: UpdateBody, request: Request) -> dict[str, Any]:
    ctx = ctx_of(request)
    # Work on a copy: a rejected change must not linger in the running server.
    account = copy.deepcopy(service_of(request, account_id).account)
    if account.local and (
        body.imap or body.smtp or body.password or body.smtp_password or body.roles
    ):
        raise HTTPException(
            status_code=400, detail="A local archive has no mail server or folders to assign"
        )
    for name in ("name", "signature", "sync_enabled", "save_sent"):
        value = getattr(body, name)
        if value is not None:
            setattr(
                account, name, value.strip() if isinstance(value, str) and name == "name" else value
            )
    smtp_password = body.smtp_password
    if body.smtp_off:
        account.smtp = None
        smtp_password = ""  # deletes the SMTP password file
    elif body.smtp is not None:
        account.smtp = body.smtp.to_server()
    if body.smtp_password and not body.password and account.auth == "oauth":
        raise HTTPException(status_code=400, detail="This account signs in with Google")
    if account.auth == "oauth" and not body.password:
        # A Google token goes to Google's servers only; check before probing.
        candidate = copy.deepcopy(account)
        if body.imap is not None:
            candidate.imap = body.imap.to_server()
        try:
            candidate.validate()
        except AccountError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    moved = False
    if body.imap is not None or body.password:
        server = body.imap.to_server() if body.imap else account.server
        # A new password also switches an account that signed in with Google.
        try:
            credential = (
                Password(body.password) if body.password else ctx.accounts.credential(account)
            )
        except OAuthError as exc:
            raise HTTPException(
                status_code=422, detail={"message": str(exc), "kind": exc.kind}
            ) from exc
        old = account.server
        moved = (server.host, server.username) != (old.host, old.username)
        found = _probe(server, credential)
        if moved and ctx.imports.busy(service_of(request, account_id)):
            # It looks at what the old server has, and uploads to the new one.
            raise HTTPException(
                status_code=409, detail="An import into this account is still running; try again"
            )
        account.imap = server
        # Keep folders the user assigned unless the server now names its own.
        account.roles = {**account.roles, **found["roles"]}
        account.topology = found["topology"]
        account.separator, account.prefix = found["separator"], found["prefix"]
        account.gmail_labels = found["gmail_labels"]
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
    if body.smtp is not None and not body.smtp_off:
        # Check the login before saving, as when the account was added.
        try:
            smtp_credential = (
                Password(body.smtp_password)
                if body.smtp_password
                else Password(body.password)
                if body.password and account.auth == "password"
                else ctx.accounts.credential(account, "smtp")
            )
        except (OAuthError, OSError) as exc:
            raise HTTPException(
                status_code=422, detail={"message": str(exc), "kind": "auth"}
            ) from exc
        _check_smtp(account.smtp, smtp_credential)  # type: ignore[arg-type]
    try:
        ctx.accounts.save(account, imap_password=body.password or None, smtp_password=smtp_password)
    except AccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if moved:
        # What was imported went to the other server, and what is here may be
        # nowhere on this one, until a sync says so.
        ctx.store.forget_imports(account_id, uploaded=True)
        state = {"error": "the mail server was changed, and has not synced yet", "folders": None}
        ctx.store.set_meta(f"partial:{account_id}", json.dumps(state))
        ctx.store.delete_meta(f"pace:{account_id}")
        shutil.rmtree(ctx.accounts.lists_dir(account_id), ignore_errors=True)
        ctx.store.delete_meta(f"behind:{account_id}")
        why = "The mail server was changed since. Import again."
        not_whole(service_of(request, account_id), why)
    write_notmuch_config(account, ctx.accounts)
    svc = ctx.attach(account)
    svc.kick()
    return _public(request, account)


@router.delete("/accounts/{account_id}")
def delete_account(account_id: str, request: Request, delete_mail: bool = False) -> dict[str, Any]:
    ctx = ctx_of(request)
    svc = service_of(request, account_id)
    # An import stops first: it would otherwise go on remembering messages and
    # queueing uploads for an account whose records are gone, and writing
    # into a Maildir being removed. One run by the command line cannot be
    # stopped from here.
    if not ctx.imports.cancel(account_id) or ctx.imports.busy(svc):
        raise HTTPException(
            status_code=409, detail="An import into this account is still running; try again"
        )
    # Forget the record first, so no request can bring a worker back to life
    # while this one waits for the running sync to stop.
    ctx.accounts.forget(svc.account, delete_mail)
    lock = ctx.detach(account_id)
    if lock is not None and not lock.acquire(timeout=60):
        log.error("Sync of %s did not stop; its files are left in place", account_id)
        kept = ctx.accounts.empty_outbox(account_id, svc.account)
        raise HTTPException(
            status_code=409,
            detail="The account was removed, but its sync did not stop in time; "
            "its files are kept and can be deleted after a restart"
            + (f". What never reached the mail server is in {kept}" if kept else ""),
        )
    try:
        kept = ctx.accounts.delete(svc.account, delete_mail=delete_mail)
    finally:
        if lock is not None:
            lock.release()
    # Where messages went that the server never took (Sent copies, imports).
    return {"ok": True, "kept": str(kept) if kept else None}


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
    """Server-sent events with every account's sync status whenever it changes.

    Ends when its session does (sign-out, a new password): the stream outlived
    them before (robustness audit). Ends when the server stops, too, which
    waits for open requests.
    """
    ctx = ctx_of(request)
    token = request.cookies.get(SESSION_COOKIE)

    async def events() -> AsyncIterator[str]:
        last = ""
        quiet = 0
        ticks = 0
        while not ctx.stopping and not await request.is_disconnected():
            ticks += 1
            if (
                ctx.auth.enabled
                and ticks % SESSION_CHECK_EVERY == 0
                and ctx.auth.get_session(token) is None
            ):
                return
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
