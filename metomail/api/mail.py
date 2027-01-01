from __future__ import annotations

import asyncio
import json
import logging
import os
from email.message import EmailMessage
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from starlette.datastructures import UploadFile

from metomail import smtp
from metomail.actions import ACTIONS, ActionError, Actions
from metomail.agents import MAX_RECIPIENTS, Charge
from metomail.api import ctx_of, service_of
from metomail.context import AppContext
from metomail.maildir import role_folder
from metomail.mime import INLINE_IMAGE_TYPES
from metomail.notmuch import id_query
from metomail.query import MAX_QUERY_LENGTH
from metomail.service import AccountService
from metomail.translate import TranslateError

router = APIRouter(tags=["mail"])
log = logging.getLogger("metomail.api")

MAX_SELECTION = 10_000
# Actions an agent token may never take, whatever its scopes.
AGENTS_REFUSED = {"delete_forever"}


class Selection(BaseModel):
    thread_ids: list[str] = Field(default_factory=list, max_length=1000)
    message_ids: list[str] = Field(default_factory=list, max_length=1000)
    query: str | None = Field(default=None, max_length=MAX_QUERY_LENGTH)


class ActionBody(Selection):
    action: str
    folder: str | None = None
    # The view the action was taken in; limits which copies move.
    source: str | None = Field(default=None, max_length=300)


class LabelBody(Selection):
    add: list[str] = Field(default_factory=list, max_length=50)
    remove: list[str] = Field(default_factory=list, max_length=50)


class LabelSettingBody(BaseModel):
    name: str
    key: str
    value: str


class LabelRenameBody(BaseModel):
    name: str
    new_name: str


class LabelNameBody(BaseModel):
    name: str


class DraftBody(BaseModel):
    to: list[str] = Field(default_factory=list, max_length=100)
    cc: list[str] = Field(default_factory=list, max_length=100)
    bcc: list[str] = Field(default_factory=list, max_length=100)
    subject: str = Field(default="", max_length=998)
    body: str = Field(default="", max_length=1_000_000)
    in_reply_to: str | None = Field(default=None, max_length=998)
    references: str | None = Field(default=None, max_length=20_000)


class TranslateBody(BaseModel):
    html: str | None = None
    text: str | None = None
    target: str = Field(default="en", max_length=12)


# Messages an action needs, given a thread or search selection. Archiving a
# thread only touches its inbox messages; read/star apply to all of them.
_WITHIN = {
    "archive": "tag:inbox",
    "read": "tag:unread",
    "unread": None,
    "delete_forever": "tag:deleted",
    "not_spam": "tag:spam",
}


@router.get("/accounts/{account_id}/threads")
def threads(
    account_id: str,
    request: Request,
    q: str = Query(default="tag:inbox", max_length=MAX_QUERY_LENGTH),
    page: int = Query(default=0, ge=0, le=100_000),
    page_size: int = Query(default=50, ge=1, le=200),
    conversation: bool = True,
) -> dict[str, Any]:
    return service_of(request, account_id).list_threads(q, page, page_size, conversation)


@router.get("/accounts/{account_id}/snippets")
def snippets(
    account_id: str, request: Request, ids: str = Query(default="", max_length=20_000)
) -> dict[str, str]:
    thread_ids = [t for t in ids.split(",") if t][:200]
    return service_of(request, account_id).snippets(thread_ids)


@router.get("/accounts/{account_id}/threads/{thread_id}")
def thread(account_id: str, thread_id: str, request: Request) -> dict[str, Any]:
    result = service_of(request, account_id).get_thread(thread_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Thread not found")
    return result


@router.get("/accounts/{account_id}/message")
def message(account_id: str, request: Request, id: str = Query(max_length=512)) -> dict[str, Any]:
    result = service_of(request, account_id).get_message(id)
    if result is None:
        raise HTTPException(status_code=404, detail="Message not found")
    return result


@router.get("/accounts/{account_id}/message/raw")
def message_raw(account_id: str, request: Request, id: str = Query(max_length=512)) -> Response:
    data = service_of(request, account_id).raw_bytes(id)
    if not data:
        raise HTTPException(status_code=404, detail="Message not found")
    return Response(
        data,
        media_type="message/rfc822",
        headers={"Content-Disposition": 'attachment; filename="message.eml"'},
    )


@router.get("/accounts/{account_id}/message/references")
def reply_references(
    account_id: str, request: Request, id: str = Query(max_length=512)
) -> dict[str, Any]:
    try:
        return {"references": service_of(request, account_id).reply_references(id)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid message id") from exc


@router.get("/accounts/{account_id}/message/attachments")
def attachments(
    account_id: str, request: Request, id: str = Query(max_length=512)
) -> list[dict[str, Any]]:
    return service_of(request, account_id).attachments(id)


@router.get("/accounts/{account_id}/message/part")
def attachment(
    account_id: str,
    request: Request,
    id: str = Query(max_length=512),
    index: int = Query(ge=0, le=10_000),
) -> Response:
    found = service_of(request, account_id).attachment(id, index)
    if found is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    data, filename = found
    name = os.path.basename(filename) or "attachment"
    # A constant type: a sender-declared one could make the browser treat the
    # download as a script or a page when loaded as a subresource.
    return Response(
        data,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        },
    )


@router.get("/accounts/{account_id}/inline")
def inline(
    account_id: str,
    request: Request,
    id: str = Query(max_length=512),
    cid: str = Query(max_length=512),
) -> Response:
    found = service_of(request, account_id).inline_image(id, cid)
    if found is None:
        raise HTTPException(status_code=404, detail="Image not found")
    data, ctype = found
    if ctype not in INLINE_IMAGE_TYPES:
        raise HTTPException(status_code=415, detail="Not an image")
    return Response(
        data,
        media_type=ctype,
        headers={
            "Cache-Control": "private, max-age=86400",
            "Content-Disposition": 'inline; filename="image"',
            "Content-Security-Policy": "sandbox; default-src 'none'",
        },
    )


@router.get("/accounts/{account_id}/sidebar")
def sidebar(account_id: str, request: Request) -> dict[str, Any]:
    return service_of(request, account_id).sidebar()


@router.get("/accounts/{account_id}/addresses")
def addresses(account_id: str, request: Request, q: str = "") -> dict[str, Any]:
    """Recipient suggestions for what was typed so far."""
    return {"addresses": service_of(request, account_id).addresses(q[:64])}


@router.post("/accounts/{account_id}/actions")
def action(account_id: str, body: ActionBody, request: Request) -> dict[str, Any]:
    if body.action not in ACTIONS:
        raise HTTPException(status_code=400, detail="Unknown action")
    agent = _agent_selection(request, body)
    if body.action in AGENTS_REFUSED and agent:
        raise HTTPException(status_code=403, detail="Agent tokens cannot delete mail forever")
    svc = service_of(request, account_id)
    try:
        return apply_action(
            svc,
            body.action,
            body.thread_ids,
            body.message_ids,
            body.query,
            body.folder,
            body.source,
            agent=agent,
        )
    except ActionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def apply_action(
    svc: AccountService,
    action: str,
    thread_ids: list[str],
    message_ids: list[str],
    query: str | None = None,
    folder: str | None = None,
    source: str | None = None,
    agent: bool = False,
) -> dict[str, Any]:
    """Take ``action`` on the selection (raises ActionError). ``agent``: for
    an agent token, which may never take AGENTS_REFUSED actions."""
    if agent and action in AGENTS_REFUSED:
        raise ActionError("Agent tokens cannot delete mail forever")
    ids = svc.message_ids(
        thread_ids, message_ids, query, within=_WITHIN.get(action), limit=MAX_SELECTION
    )
    result = Actions(svc).apply(action, ids, folder=folder, source=source, named=message_ids)
    svc.invalidate_counts()
    # Where each moved message was taken from, so Undo can put it back there,
    # also from a search (folder accounts; Gmail moves report none).
    role_of = {role_folder(svc.account, r): r for r in svc.account.roles}
    origins = [
        {"folder": f, "role": role_of.get(f), "message_ids": moved}
        for f, moved in result.origins.items()
    ]
    return {
        "ok": True,
        "messages": result.done,
        "skipped": result.skipped,
        "unnamed": result.unnamed,
        "origins": origins,
    }


@router.post("/accounts/{account_id}/labels/apply")
def apply_labels(account_id: str, body: LabelBody, request: Request) -> dict[str, Any]:
    if _agent_selection(request, body):
        check_agent_labels(body.add + body.remove)
    svc = service_of(request, account_id)
    ids = svc.message_ids(body.thread_ids, body.message_ids, body.query, limit=MAX_SELECTION)
    try:
        done = Actions(svc).labels(ids, body.add, body.remove)
    except ActionError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    svc.invalidate_counts()
    return {"ok": True, "messages": done}


@router.post("/accounts/{account_id}/labels/settings")
def label_setting(account_id: str, body: LabelSettingBody, request: Request) -> dict[str, Any]:
    service_of(request, account_id).set_label_setting(body.name, body.key, body.value)
    return {"ok": True}


@router.post("/accounts/{account_id}/labels/rename")
def rename_label(account_id: str, body: LabelRenameBody, request: Request) -> dict[str, Any]:
    service_of(request, account_id).rename_label(body.name, body.new_name.strip())
    return {"ok": True}


@router.post("/accounts/{account_id}/labels/delete")
def delete_label(account_id: str, body: LabelNameBody, request: Request) -> dict[str, Any]:
    service_of(request, account_id).delete_label(body.name)
    return {"ok": True}


@router.post("/accounts/{account_id}/send")
async def send(account_id: str, request: Request) -> dict[str, Any]:
    svc = service_of(request, account_id)
    # The message itself is a form field: Starlette's 1 MB default for fields
    # refused long replies. The whole request is capped at 32 MB (app.py).
    form = await request.form(max_part_size=smtp.MAX_REQUEST)
    raw = form.get("data")
    if not isinstance(raw, str):
        raise HTTPException(status_code=400, detail="Missing message data")
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail="Invalid message data") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Invalid message data")
    files: list[tuple[str, bytes, str]] = []
    total = 0
    for key, value in form.multi_items():
        # Starlette's UploadFile: FastAPI's is a subclass that request.form()
        # never returns, and checking for it dropped every attachment.
        if key == "attachments" and isinstance(value, UploadFile):
            if total + (value.size or 0) > smtp.MAX_ATTACHMENTS:
                raise HTTPException(status_code=413, detail="Attachments exceed 25 MB")
            data = await value.read()
            total += len(data)
            if total > smtp.MAX_ATTACHMENTS:
                raise HTTPException(status_code=413, detail="Attachments exceed 25 MB")
            files.append(
                (
                    value.filename or "attachment",
                    data,
                    value.content_type or "application/octet-stream",
                )
            )
    agent = getattr(request.state, "agent", None)
    charge = None
    try:
        out = outgoing(payload, files)
        if agent is not None:
            try:
                charge = charge_send(ctx_of(request), agent.id, out)
            except SendRefused as exc:
                headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
                raise HTTPException(
                    status_code=exc.status, detail=str(exc), headers=headers
                ) from exc
        msg, refused = await asyncio.to_thread(smtp.send, svc.account, svc.accounts, out)
    except smtp.SendError as exc:
        if agent is not None and charge is not None and exc.kind != "uncertain":
            ctx_of(request).agents.sends.give_back(agent.id, charge)  # it did not leave
        status = 400 if exc.kind == "input" else 502
        raise HTTPException(
            status_code=status, detail={"message": str(exc), "kind": exc.kind}
        ) from exc
    after_send(svc, out, msg)
    return {"ok": True, "message_id": msg["Message-ID"], "refused": refused}


class SendRefused(Exception):
    """An agent's message that may not go: why, the HTTP status, and when to
    try again."""

    def __init__(self, message: str, status: int, retry_after: int | None = None):
        super().__init__(message)
        self.status, self.retry_after = status, retry_after


def charge_send(ctx: AppContext, token_id: str, out: smtp.Outgoing) -> Charge:
    """Count the recipients of a message an agent is about to send (raises
    SendRefused). Give the charge back if the message certainly did not leave."""
    limit = ctx.agents.sends
    people = len(out.to + out.cc + out.bcc)
    if not limit.per_hour:
        raise SendRefused("Agents may not send mail on this server", 403)
    cap = min(MAX_RECIPIENTS, limit.per_hour)  # an hour's share caps one message too
    if people > cap:
        raise SendRefused(
            f"A message from an agent goes to at most {cap} people; this one has {people}",
            400,
        )
    wait, charge = limit.take(token_id, people)
    if charge is None:
        minutes = max(1, -(-wait // 60))
        raise SendRefused(
            f"Send limit reached: {limit.per_hour} recipients an hour for this token. Try again "
            f"in {minutes} minute{'s' if minutes != 1 else ''}, or ask the user to send it.",
            429,
            wait,
        )
    return charge


def after_send(svc: AccountService, out: smtp.Outgoing, msg: EmailMessage) -> None:
    """File the Sent copy and mark the original replied. The message has left:
    nothing here may raise, or the sender would retry and send it twice."""
    if svc.account.save_sent:
        try:
            if out.bcc:
                msg["Bcc"] = out.header(out.bcc)  # kept only in your own copy
            Actions(svc).queue_append("sent", msg.as_bytes())
        except Exception as exc:
            log.warning("Sent, but could not queue the Sent copy: %s", exc)
    if out.in_reply_to:
        try:
            svc.nm.tag(id_query(out.in_reply_to.strip("<>")), add=["replied"])
        except Exception as exc:
            log.warning("Sent, but could not mark the original as replied: %s", exc)
    svc.kick()


def _agent_selection(request: Request, body: Selection) -> bool:
    """Whether an agent token makes this request; agents select mail by id
    only, so one call cannot sweep a whole search."""
    if getattr(request.state, "agent", None) is None:
        return False
    if body.query:
        raise HTTPException(
            status_code=400, detail="Agent tokens select mail by thread_ids or message_ids"
        )
    return True


def check_agent_labels(labels: list[str]) -> None:
    """Gmail's system labels (\\Inbox, \\Trash…) are not labels an agent sets:
    they move mail behind the folders' backs."""
    if any(name.startswith("\\") for name in labels):
        raise HTTPException(status_code=400, detail="Labels starting with \\ are not allowed")


def outgoing(payload: dict[str, Any], files: list[tuple[str, bytes, str]]) -> smtp.Outgoing:
    to, cc, bcc = (smtp.parse_recipients(payload.get(k, [])) for k in ("to", "cc", "bcc"))
    return smtp.Outgoing(
        to=[a for _, a in to],
        cc=[a for _, a in cc],
        bcc=[a for _, a in bcc],
        names={a.lower(): n for n, a in to + cc + bcc if n},
        subject=_text(payload, "subject"),
        body=_text(payload, "body"),
        in_reply_to=_text(payload, "in_reply_to") or None,
        references=_text(payload, "references") or None,
        attachments=files,
    )


def save_draft(svc: AccountService, payload: dict[str, Any]) -> str:
    """Store a draft in the account's Drafts folder (queued, like a Sent copy:
    it survives a restart and an unreachable server). Returns its Message-ID."""
    msg = smtp.build_draft(svc.account, outgoing(payload, []))
    Actions(svc).queue_append("drafts", msg.as_bytes(), flags="(\\Seen \\Draft)")
    return str(msg["Message-ID"])


@router.post("/accounts/{account_id}/drafts", status_code=201)
def create_draft(account_id: str, body: DraftBody, request: Request) -> dict[str, Any]:
    svc = service_of(request, account_id)
    try:
        message_id = save_draft(svc, body.model_dump())
    except smtp.SendError as exc:
        raise HTTPException(
            status_code=400, detail={"message": str(exc), "kind": exc.kind}
        ) from exc
    return {"ok": True, "message_id": message_id}


@router.get("/accounts/{account_id}/draft")
def draft(account_id: str, request: Request, id: str = Query(max_length=512)) -> dict[str, Any]:
    """A saved draft's fields, to continue writing it."""
    try:
        result = service_of(request, account_id).draft(id)
    except RecursionError as exc:  # nested too deeply to read back
        raise HTTPException(status_code=400, detail="This draft cannot be read back") from exc
    if result is None:
        raise HTTPException(status_code=404, detail="Draft not found")
    return result


def _text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise smtp.SendError(f"Invalid {key.replace('_', '-')}", "input")
    return value


@router.post("/translate")
async def translate(body: TranslateBody, request: Request) -> dict[str, Any]:
    translator = ctx_of(request).translator
    if translator is None:
        raise HTTPException(status_code=404, detail="Translation is not configured")
    text = body.html if body.html is not None else body.text
    if not text:
        raise HTTPException(status_code=400, detail="Nothing to translate")
    try:
        translated, detected = await asyncio.to_thread(
            translator.translate, text, body.target, body.html is not None
        )
    except TranslateError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return {"translated": translated, "detected_language": detected, "target": body.target}
