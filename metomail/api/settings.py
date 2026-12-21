from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from metomail import __version__, prefs
from metomail.agents import MAX_RECIPIENTS
from metomail.api import ctx_of

router = APIRouter(tags=["settings"])


class ImagePolicyBody(BaseModel):
    groups: dict[str, bool] | None = None
    add_domains: list[str] = Field(default_factory=list, max_length=1000)
    remove_domains: list[str] = Field(default_factory=list, max_length=1000)
    add_senders: list[str] = Field(default_factory=list, max_length=1000)
    remove_senders: list[str] = Field(default_factory=list, max_length=1000)


@router.get("/config")
def config(request: Request) -> dict[str, Any]:
    """What the UI needs to know about this server."""
    ctx = ctx_of(request)
    return {
        "version": __version__,
        "auth_enabled": ctx.auth.enabled,
        "translation": {
            "enabled": ctx.translator is not None,
            "host": ctx.translator.host if ctx.translator else None,
        },
        "sync_interval": ctx.settings.sync_interval,
        "agents": {
            "recipients_per_hour": ctx.agents.sends.per_hour,
            "max_recipients": min(MAX_RECIPIENTS, ctx.agents.sends.per_hour),
        },
    }


@router.get("/preferences")
def get_preferences(request: Request) -> dict[str, Any]:
    return prefs.get_preferences(ctx_of(request).store)


@router.post("/preferences")
def set_preferences(body: dict[str, Any], request: Request) -> dict[str, Any]:
    return prefs.set_preferences(ctx_of(request).store, body)


@router.get("/image-policy")
def image_policy(request: Request) -> dict[str, Any]:
    return prefs.get_image_policy(ctx_of(request).store)


@router.get("/image-policy/allowed")
def image_policy_allowed(request: Request) -> dict[str, list[str]]:
    return prefs.allowed(ctx_of(request).store)


@router.post("/image-policy")
def update_image_policy(body: ImagePolicyBody, request: Request) -> dict[str, Any]:
    return prefs.update_image_policy(
        ctx_of(request).store,
        groups=body.groups,
        add_domains=body.add_domains,
        remove_domains=body.remove_domains,
        add_senders=body.add_senders,
        remove_senders=body.remove_senders,
    )
