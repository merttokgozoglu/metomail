"""User preferences and the remote-image policy.

Remote images in mail are blocked by default: loading one tells the sender
that, when and where a message was opened. The policy lists the senders and
domains whose images are shown anyway, plus a few opt-in groups of common
services.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from metomail.store import Store

PREF_DEFAULTS: dict[str, Any] = {
    "conversation_view": True,
    "theme": "auto",
    "page_size": 50,
    "translation_enabled": False,
    "translation_target": "en",
    "auto_translate": [],
}

IMAGE_GROUPS: dict[str, dict[str, Any]] = {
    "big-tech": {
        "label": "Google, Microsoft and Apple",
        "domains": [
            "google.com",
            "youtube.com",
            "microsoft.com",
            "outlook.com",
            "office.com",
            "apple.com",
            "icloud.com",
        ],
    },
    "social": {
        "label": "Social networks",
        "domains": [
            "linkedin.com",
            "facebookmail.com",
            "x.com",
            "twitter.com",
            "instagram.com",
            "pinterest.com",
            "reddit.com",
            "discord.com",
            "mastodon.social",
        ],
    },
    "developer": {
        "label": "Developer services",
        "domains": [
            "github.com",
            "gitlab.com",
            "bitbucket.org",
            "atlassian.com",
            "slack.com",
            "notion.so",
            "figma.com",
            "vercel.com",
            "netlify.com",
            "cloudflare.com",
            "digitalocean.com",
        ],
    },
    "shopping": {
        "label": "Shopping",
        "domains": ["amazon.com", "ebay.com", "etsy.com", "aliexpress.com", "shopify.com"],
    },
    "payments": {
        "label": "Payments",
        "domains": ["paypal.com", "stripe.com", "wise.com", "revolut.com"],
    },
    "newsletters": {
        "label": "Newsletters",
        "domains": [
            "substack.com",
            "medium.com",
            "ghost.org",
            "mailchimp.com",
            "beehiiv.com",
            "buttondown.email",
        ],
    },
}

_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)([a-z0-9-]{1,63}\.)+[a-z]{2,63}$")
_SENDER_RE = re.compile(r"^[^@\s]{1,64}@([a-z0-9-]{1,63}\.)+[a-z]{2,63}$")
_LANG_RE = re.compile(r"^[a-z]{2,3}(-[A-Za-z]{2,4})?$")


def get_preferences(store: Store) -> dict[str, Any]:
    stored = store.get_json("preferences", {})
    return {k: stored.get(k, v) for k, v in PREF_DEFAULTS.items()}


def set_preferences(store: Store, data: dict[str, Any]) -> dict[str, Any]:
    prefs = get_preferences(store)
    for key, value in data.items():
        if key not in PREF_DEFAULTS:
            continue
        default = PREF_DEFAULTS[key]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false")
        elif isinstance(default, int):
            if not isinstance(value, int) or isinstance(value, bool) or not 10 <= value <= 200:
                raise ValueError(f"{key} must be a number between 10 and 200")
        elif key == "theme":
            if value not in ("auto", "light", "dark"):
                raise ValueError("theme must be auto, light or dark")
        elif key == "translation_target":
            if not isinstance(value, str) or not _LANG_RE.match(value):
                raise ValueError("Invalid language code")
        elif key == "auto_translate":
            if (
                not isinstance(value, list)
                or len(value) > 50
                or not all(
                    isinstance(r, dict)
                    and _LANG_RE.match(str(r.get("from", "")))
                    and _LANG_RE.match(str(r.get("to", "")))
                    for r in value
                )
            ):
                raise ValueError("auto_translate must be a list of {from, to} language codes")
            value = [{"from": r["from"], "to": r["to"]} for r in value]
        prefs[key] = value
    store.set_json("preferences", prefs)
    return prefs


def get_image_policy(store: Store) -> dict[str, Any]:
    policy = store.get_json("image_policy", {})
    return {
        "groups": {gid: bool(policy.get("groups", {}).get(gid, False)) for gid in IMAGE_GROUPS},
        "group_info": {
            gid: {"label": g["label"], "domains": g["domains"]} for gid, g in IMAGE_GROUPS.items()
        },
        "domains": sorted(set(policy.get("domains", []))),
        "senders": sorted(set(policy.get("senders", []))),
    }


def allowed(store: Store) -> dict[str, list[str]]:
    policy = get_image_policy(store)
    domains = set(policy["domains"])
    for gid, enabled in policy["groups"].items():
        if enabled:
            domains.update(IMAGE_GROUPS[gid]["domains"])
    return {"domains": sorted(domains), "senders": policy["senders"]}


def update_image_policy(
    store: Store,
    *,
    groups: dict[str, bool] | None = None,
    add_domains: Sequence[str] = (),
    remove_domains: Sequence[str] = (),
    add_senders: Sequence[str] = (),
    remove_senders: Sequence[str] = (),
) -> dict[str, Any]:
    current = store.get_json("image_policy", {})
    group_state = dict(current.get("groups", {}))
    for gid, enabled in (groups or {}).items():
        if gid not in IMAGE_GROUPS or not isinstance(enabled, bool):
            raise ValueError(f"Unknown image group {gid!r}")
        group_state[gid] = enabled
    domains = set(current.get("domains", []))
    senders = set(current.get("senders", []))
    for d in add_domains:
        d = d.strip().lower().lstrip("@")
        if not _DOMAIN_RE.match(d):
            raise ValueError(f"Not a domain name: {d or '(empty)'}")
        domains.add(d)
    for s in add_senders:
        s = s.strip().lower()
        if not _SENDER_RE.match(s):
            raise ValueError(f"Not an email address: {s or '(empty)'}")
        senders.add(s)
    domains -= {d.strip().lower() for d in remove_domains}
    senders -= {s.strip().lower() for s in remove_senders}
    if len(domains) > 5000 or len(senders) > 5000:
        raise ValueError("Too many entries")
    store.set_json(
        "image_policy",
        {"groups": group_state, "domains": sorted(domains), "senders": sorted(senders)},
    )
    return get_image_policy(store)
