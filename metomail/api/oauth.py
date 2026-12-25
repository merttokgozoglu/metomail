"""Signing in to mail accounts with Google (OAuth 2.0), see metomail.oauth."""

from __future__ import annotations

import copy
import logging
from typing import Any, NoReturn
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from metomail import mbsync, oauth
from metomail.accounts import Account, AccountError, Server
from metomail.api import ctx_of, service_of
from metomail.api.accounts import _check_smtp, _probe, _public
from metomail.credentials import Bearer
from metomail.maildir import write_notmuch_config

router = APIRouter(tags=["oauth"])
log = logging.getLogger("metomail.api")

DOCS = "https://github.com/merttokgozoglu/metomail/blob/main/docs/oauth.md"


class ClientBody(BaseModel):
    client_id: str = Field(max_length=255)
    client_secret: str = Field(max_length=255)


class StartBody(BaseModel):
    email: str = Field(default="", max_length=254)
    name: str = Field(default="", max_length=200)
    account_id: str | None = Field(default=None, max_length=40)


class CompleteBody(BaseModel):
    # Either the address the browser ended on (pasted), or its parts.
    url: str | None = Field(default=None, max_length=4096)
    state: str | None = Field(default=None, max_length=200)
    code: str | None = Field(default=None, max_length=2048)
    error: str | None = Field(default=None, max_length=200)


def _fail(exc: oauth.OAuthError) -> NoReturn:
    raise HTTPException(status_code=422, detail={"message": str(exc), "kind": exc.kind}) from exc


def _config(request: Request) -> dict[str, Any]:
    client = oauth.load_client(ctx_of(request).settings.data_dir)
    return {
        "configured": client is not None and bool(client.client_id),
        "client_id": client.client_id if client else "",
        "source": client.source if client else None,
        "docs": DOCS,
    }


@router.get("/oauth")
def oauth_config(request: Request) -> dict[str, Any]:
    """Which providers can be used. Never includes a client secret."""
    return {"google": _config(request)}


@router.put("/oauth/google/client")
def set_client(body: ClientBody, request: Request) -> dict[str, Any]:
    ctx = ctx_of(request)
    current = oauth.load_client(ctx.settings.data_dir)
    if current and current.source == "env":
        raise HTTPException(
            status_code=409,
            detail="The OAuth client is set by METOMAIL_GOOGLE_CLIENT_ID; change it there",
        )
    try:
        oauth.save_client(ctx.settings.data_dir, body.client_id, body.client_secret)
    except oauth.OAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _config(request)


@router.delete("/oauth/google/client")
def delete_client(request: Request) -> dict[str, Any]:
    ctx = ctx_of(request)
    current = oauth.load_client(ctx.settings.data_dir)
    if current and current.source == "env":
        raise HTTPException(
            status_code=409,
            detail="The OAuth client is set by METOMAIL_GOOGLE_CLIENT_ID; change it there",
        )
    oauth.delete_client(ctx.settings.data_dir)
    return _config(request)


def _origin(request: Request) -> str:
    origin = request.headers.get("origin", "")
    if not origin or origin == "null":
        referer = urlsplit(request.headers.get("referer", ""))
        origin = f"{referer.scheme}://{referer.netloc}" if referer.netloc else ""
    return origin


@router.post("/oauth/google/start")
def start(body: StartBody, request: Request) -> dict[str, Any]:
    """Begin a sign-in: for a new account (email) or an existing one (account_id)."""
    ctx = ctx_of(request)
    client = oauth.load_client(ctx.settings.data_dir)
    if client is None or not client.client_id:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Set up a Google OAuth client first (Settings → Accounts → "
                "Google sign-in).",
                "kind": "config",
            },
        )
    email = body.email.strip()
    if body.account_id:
        account = service_of(request, body.account_id).account
        if account.provider != "gmail":
            raise HTTPException(status_code=400, detail="Only Google accounts sign in with Google")
        email = account.server.username
    elif "@" not in email or any(c.isspace() for c in email):
        raise HTTPException(status_code=400, detail="Enter an email address")
    pending = ctx.oauth_flows.begin(
        "google", client, email, _origin(request), body.name.strip(), body.account_id
    )
    return {
        "url": pending.authorization_url(),
        "mode": pending.mode,
        "redirect_uri": pending.redirect_uri,
    }


@router.post("/oauth/google/complete")
def complete(body: CompleteBody, request: Request) -> dict[str, Any]:
    """Finish a sign-in: exchange the code, check the mailbox, store the grant."""
    ctx = ctx_of(request)
    values = (
        oauth.parse_return(body.url)
        if body.url
        else {
            k: v
            for k, v in (("state", body.state), ("code", body.code), ("error", body.error))
            if v
        }
    )
    if not values.get("state"):
        _fail(
            oauth.OAuthError(
                "That is not the address Google sent you to. Copy the whole address from "
                "the browser's address bar.",
                "input",
            )
        )
    try:
        pending = ctx.oauth_flows.take(values["state"])
        if values.get("error"):
            error = values["error"]
            raise oauth.OAuthError(
                "Google sign-in was cancelled"
                if error == "access_denied"
                else f"Google sign-in failed ({error[:60]})",
                "auth",
            )
        if not values.get("code"):
            raise oauth.OAuthError("The address has no sign-in code. Start again.", "input")
        result = oauth.exchange(pending, values["code"])
    except oauth.OAuthError as exc:
        _fail(exc)

    google_email = result.grant.email
    expected = pending.email
    if pending.account_id:
        existing = service_of(request, pending.account_id).account
        expected = existing.server.username
    if google_email.lower() != expected.lower():
        _fail(
            oauth.OAuthError(
                f"You signed in to Google as {google_email}, but this account is {expected}. "
                "Sign in with that Google account instead.",
                "auth",
            )
        )
    bearer = Bearer(result.token.access_token)
    if pending.account_id:
        return {"account": _switch(request, existing, result, bearer), "created": False}
    return {"account": _create(request, pending, result, bearer), "created": True}


def _create(
    request: Request, pending: oauth.Pending, result: oauth.Result, bearer: Bearer
) -> dict[str, Any]:
    ctx = ctx_of(request)
    prov = oauth.provider(pending.provider)
    email = result.grant.email
    imap = Server(*prov.imap, username=email)
    smtp = Server(*prov.smtp, username=email)
    found = _probe(imap, bearer)
    _check_smtp(smtp, bearer)
    account = Account(
        id=ctx.accounts.new_id(pending.email),
        email=pending.email,
        name=pending.name,
        imap=imap,
        smtp=smtp,
        provider="gmail",
        topology=found["topology"],
        roles=found["roles"],
        separator=found["separator"],
        prefix=found["prefix"],
        gmail_labels=bool(found["gmail_labels"]),
        save_sent=found["topology"] != "allmail",
        auth="oauth",
    )
    try:
        ctx.accounts.save(account, grant=result.grant, token=result.token)
    except AccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_notmuch_config(account, ctx.accounts)
    mbsync.write_config(account, ctx.accounts)
    ctx.attach(account)
    log.info("Added %s with Google sign-in", account.id)
    return _public(request, account)


def _switch(
    request: Request, existing: Account, result: oauth.Result, bearer: Bearer
) -> dict[str, Any]:
    """Sign an existing account in with Google (again, or instead of a password).
    Its mail, folders and sync state stay as they are."""
    ctx = ctx_of(request)
    account = copy.deepcopy(existing)
    # Before the token goes anywhere: only to Google's own servers.
    account.auth = "oauth"
    try:
        account.validate()
    except AccountError as exc:
        raise HTTPException(
            status_code=422, detail={"message": str(exc), "kind": "config"}
        ) from exc
    found = _probe(account.server, bearer)
    if account.smtp:
        _check_smtp(account.smtp, bearer)
    account.roles = {**account.roles, **found["roles"]}
    try:
        ctx.accounts.save(account, grant=result.grant, token=result.token)
    except AccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    write_notmuch_config(account, ctx.accounts)
    svc = ctx.attach(account)
    svc.kick()
    log.info("%s now signs in with Google", account.id)
    return _public(request, account)
