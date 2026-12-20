"""Importing exports and backups (Tuta, old Maildirs) from the import folder.

The web UI imports only from folders directly inside the import folder
(``METOMAIL_IMPORT_DIR``, by default ``<data>/import``): a signed-in browser
must not be able to read the rest of the server's disk into a mailbox. The
command line (``metomail import``) imports from anywhere. Agent tokens reach
none of this (``metomail.agents.ROUTES``).
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from metomail import importer
from metomail.api import ctx_of, service_of

router = APIRouter(tags=["import"])


class ImportBody(BaseModel):
    source: str = Field(min_length=1, max_length=255)
    kind: Literal["tuta", "maildir"] | None = None


@router.get("/import/sources")
def sources(request: Request) -> dict[str, Any]:
    directory = ctx_of(request).settings.imports
    return {"directory": str(directory), "sources": importer.list_sources(directory)}


@router.get("/accounts/{account_id}/import")
def import_status(account_id: str, request: Request) -> dict[str, Any]:
    service_of(request, account_id)
    job = ctx_of(request).imports.get(account_id)
    return job.report.to_dict() if job else {"state": "idle"}


@router.post("/accounts/{account_id}/import", status_code=202)
def start_import(account_id: str, body: ImportBody, request: Request) -> dict[str, Any]:
    ctx = ctx_of(request)
    svc = service_of(request, account_id)
    try:
        root = importer.resolve_source(ctx.settings.imports, body.source)
        job = ctx.imports.start(svc, root, body.source, body.kind)
    except importer.ImportError_ as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except importer.ImportBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return job.report.to_dict()


@router.delete("/accounts/{account_id}/import")
def stop_import(account_id: str, request: Request) -> dict[str, Any]:
    service_of(request, account_id)
    stopped = ctx_of(request).imports.cancel(account_id, timeout=10)
    return {"ok": stopped}
