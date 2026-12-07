"""Turning stored messages into something safe to show.

Everything here handles sender-controlled input. Two rules run through it:

* A MIME type declared by a sender is never echoed back. It is matched against
  an allowlist of picture types and replaced by ``application/octet-stream``
  when it does not match, so a hostile value is inert in every sink at once.
  ``image/svg+xml`` is deliberately absent: SVG is a scriptable document.
* Message HTML is rendered by the client in a sandboxed iframe without
  scripts; this module only rewrites ``cid:`` references and charset
  declarations, it does not try to sanitise markup.
"""

from __future__ import annotations

import base64
import email
import email.policy
import email.utils
import html
import logging
import re
from collections.abc import Callable
from datetime import datetime
from email.message import EmailMessage
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

log = logging.getLogger("metomail.mime")

INLINE_IMAGE_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/bmp",
        "image/avif",
        "image/x-icon",
        "image/vnd.microsoft.icon",
    }
)

_CID_SRC_RE = re.compile(r"""src\s*=\s*["']cid:([^"']+)["']""", re.IGNORECASE)
# `\s*(?:/\s*)?>`, not `\s*/?\s*>`: two optional runs of the same whitespace
# split a long run in quadratically many ways (robustness audit).
_META_CHARSET_RE = re.compile(
    r"""<meta\s+charset\s*=\s*["'][^"']*["']\s*(?:/\s*)?>""", re.IGNORECASE
)
_META_CT_RE = re.compile(
    r"""<meta\s+http-equiv\s*=\s*["']Content-Type["']\s+content\s*=\s*["'][^"']*["']"""
    r"""\s*(?:/\s*)?>""",
    re.IGNORECASE,
)
# Inline images travel as data: URIs (the sandboxed frame has no cookie to
# fetch them with); this caps what one message may add, since a sender can
# reference one image thousands of times (87 KB → 87 MB, robustness audit).
MAX_INLINED = 10_000_000


def safe_media_type(declared: str) -> str:
    return declared if declared in INLINE_IMAGE_TYPES else "application/octet-stream"


def parse_raw(raw: bytes) -> EmailMessage:
    # policy.default always yields EmailMessage; the stub types say Message.
    return cast(EmailMessage, email.message_from_bytes(raw, policy=email.policy.default))


def part_bytes(part: EmailMessage) -> bytes:
    """The part's bytes exactly as sent, transfer encoding removed.

    Never decoded and re-encoded: a Latin-1 CSV must download as the Latin-1
    bytes it was, not as UTF-8 with replacement characters.
    """
    payload = part.get_payload(decode=True)
    return payload if isinstance(payload, bytes) else b""


def part_text(part: EmailMessage) -> str:
    charset = part.get_content_charset() or "utf-8"
    data = part_bytes(part)
    try:
        return data.decode(charset, errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def strip_charset_meta(body: str) -> str:
    """Our pipeline is UTF-8 end to end; a stale charset meta would make the
    browser decode it as something else."""
    return _META_CT_RE.sub("", _META_CHARSET_RE.sub("", body))


def inline_cid_images(body: str, raw: EmailMessage | None, inline_url: Callable[[str], str]) -> str:
    """Rewrite ``src="cid:…"`` to data URIs taken from the message itself.

    The iframe that shows message HTML is sandboxed, so pictures travel inside
    the document. When a part cannot be found the reference points at
    ``inline_url(content_id)`` instead.
    """
    wanted = set(_CID_SRC_RE.findall(body))
    if not wanted:
        return body
    cid_map: dict[str, str] = {}
    if raw is not None:
        for part in raw.walk():
            cid = str(part.get("Content-ID", "")).strip().strip("<>")
            if not cid or cid not in wanted or part.is_multipart():
                continue
            ctype = safe_media_type(part.get_content_type())
            data = base64.b64encode(part_bytes(part)).decode("ascii")
            cid_map[cid] = f"data:{ctype};base64,{data}"

    inlined = 0

    def repl(m: re.Match[str]) -> str:
        nonlocal inlined
        cid = m.group(1)
        uri = cid_map.get(cid)
        if uri and inlined + len(uri) <= MAX_INLINED:
            inlined += len(uri)
            return f'src="{html.escape(uri, quote=True)}"'
        return f'src="{html.escape(inline_url(cid), quote=True)}"'

    return _CID_SRC_RE.sub(repl, body)


def list_attachments(raw: EmailMessage) -> list[dict[str, Any]]:
    out = []
    for index, part in enumerate(raw.walk()):
        if part.is_multipart():
            continue
        disposition = part.get_content_disposition()
        filename = part.get_filename()
        if disposition == "attachment" or (disposition == "inline" and filename):
            out.append(
                {
                    "index": index,
                    "filename": filename or "unnamed",
                    "content_type": part.get_content_type(),
                    "size": len(part_bytes(part)),
                    "inline": disposition == "inline",
                    "content_id": str(part.get("Content-ID", "")).strip().strip("<>") or None,
                }
            )
    return out


def get_part(raw: EmailMessage, index: int) -> EmailMessage | None:
    for i, part in enumerate(raw.walk()):
        if i == index:
            return None if part.is_multipart() else part
    return None


def find_inline(raw: EmailMessage, content_id: str) -> EmailMessage | None:
    wanted = content_id.strip().strip("<>")
    for part in raw.walk():
        if str(part.get("Content-ID", "")).strip().strip("<>") == wanted:
            return part
    return None


def timestamp_from_date(date_header: str, fallback: int = 0) -> int:
    try:
        return int(email.utils.parsedate_to_datetime(date_header).timestamp())
    except (TypeError, ValueError, IndexError, OverflowError):
        return fallback


# --- calendar invitations -----------------------------------------------------


def _unfold_ics(content: str) -> list[str]:
    # Collect pieces and join once: appending to a string per continuation
    # line is quadratic, and a sender controls how many there are.
    groups: list[list[str]] = []
    for line in content.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if line.startswith((" ", "\t")) and groups:
            groups[-1].append(line[1:])
        else:
            groups.append([line])
    return ["".join(g) for g in groups]


def _unescape_ics(value: str) -> str:
    return (
        value.replace("\\n", "\n")
        .replace("\\N", "\n")
        .replace("\\,", ",")
        .replace("\\;", ";")
        .replace("\\\\", "\\")
    )


def parse_ics_datetime(value: str, raw_line: str = "") -> str | None:
    if not value:
        return None
    value = value.strip()
    if re.fullmatch(r"\d{8}", value):
        return f"{value[:4]}-{value[4:6]}-{value[6:8]}"
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})?(Z?)", value)
    if not m:
        return value
    y, mo, d, h, mi = (int(m.group(k)) for k in range(1, 6))
    s = int(m.group(6) or 0)
    naive = f"{y:04d}-{mo:02d}-{d:02d}T{h:02d}:{mi:02d}:{s:02d}"
    tzid = re.search(r"TZID=([^;:]+)", raw_line)
    try:
        if m.group(7):
            return datetime(y, mo, d, h, mi, s, tzinfo=ZoneInfo("UTC")).isoformat()
        if tzid:
            return datetime(y, mo, d, h, mi, s, tzinfo=ZoneInfo(tzid.group(1))).isoformat()
    except (ZoneInfoNotFoundError, ValueError):
        return naive
    return naive


def parse_ics_events(content: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    props: dict[str, str] = {}
    raw_lines: dict[str, str] = {}
    in_event = False
    for line in _unfold_ics(content):
        stripped = line.strip()
        if stripped == "BEGIN:VEVENT":
            in_event, props, raw_lines = True, {}, {}
        elif stripped == "END:VEVENT":
            if in_event and props:
                event = _build_event(props, raw_lines)
                if event.get("summary") or event.get("start"):
                    events.append(event)
            in_event = False
        elif in_event:
            m = re.match(r"^([A-Z][A-Z0-9-]*)(;[^:]*)?:(.*)", stripped)
            if m:
                props[m.group(1)] = m.group(3)
                raw_lines[m.group(1)] = stripped
    return events


def _build_event(props: dict[str, str], raw_lines: dict[str, str]) -> dict[str, Any]:
    start_raw = props.get("DTSTART", "").strip()
    event: dict[str, Any] = {
        "summary": _unescape_ics(props.get("SUMMARY", "")),
        "start": parse_ics_datetime(start_raw, raw_lines.get("DTSTART", "")),
        "end": parse_ics_datetime(props.get("DTEND", ""), raw_lines.get("DTEND", "")),
        "all_day": bool(re.fullmatch(r"\d{8}", start_raw)),
    }
    for key, name in (("LOCATION", "location"), ("DESCRIPTION", "description")):
        value = _unescape_ics(props.get(key, ""))
        if value:
            event[name] = value
    if props.get("STATUS"):
        event["status"] = props["STATUS"]
    for key in ("DTSTART", "DTEND"):
        tz = re.search(r"TZID=([^;:]+)", raw_lines.get(key, ""))
        if tz:
            event["timezone"] = tz.group(1)
            break
    organizer = props.get("ORGANIZER", "")
    if organizer:
        cn = re.search(r"CN=([^;:]+)", raw_lines.get("ORGANIZER", ""))
        if cn:
            event["organizer"] = cn.group(1).strip('"')
        else:
            event["organizer"] = (
                organizer[7:] if organizer.lower().startswith("mailto:") else organizer
            )
    return event


def calendar_events_from_raw(raw: EmailMessage) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for part in raw.walk():
        filename = (part.get_filename() or "").lower()
        if part.get_content_type() in ("text/calendar", "application/ics") or filename.endswith(
            ".ics"
        ):
            events.extend(parse_ics_events(part_text(part)))
    return events
