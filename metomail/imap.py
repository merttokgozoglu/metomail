"""Talking to IMAP servers directly: connecting, probing, and the few writes
mbsync cannot express.

Bulk synchronisation is mbsync's job. This module covers what happens around
it: checking credentials and discovering folder roles when an account is
added, and Gmail-specific operations (move to Trash/Spam, labels) whose
meaning depends on Gmail's label model rather than on folders.

Folder roles come from RFC 6154 SPECIAL-USE attributes first, then from
Gmail's ``[Gmail]/…`` layout, then from common folder names in several
languages. The one structural difference between servers is whether a
``\\All`` folder exists: Gmail keeps every message in "All Mail" and treats
other folders as labels (``allmail`` topology); everyone else stores each
message in exactly one folder (``folders`` topology).
"""

from __future__ import annotations

import base64
import contextlib
import imaplib
import logging
import re
import socket
import ssl
from dataclasses import dataclass, field
from typing import Any

from metomail.accounts import Server

log = logging.getLogger("metomail.imap")

TIMEOUT = 20

SPECIAL_USE = {
    "\\sent": "sent",
    "\\drafts": "drafts",
    "\\trash": "trash",
    "\\junk": "spam",
    "\\archive": "archive",
    "\\all": "all",
    "\\flagged": "flagged",
    "\\important": "important",
}

# Fallback names (lower case) for servers that advertise no SPECIAL-USE.
NAME_HINTS: dict[str, tuple[str, ...]] = {
    "sent": (
        "sent",
        "sent items",
        "sent mail",
        "sent messages",
        "gesendet",
        "gesendete elemente",
        "gönderilmiş",
        "gönderilenler",
        "gönderilmiş öğeler",
        "enviados",
        "envoyés",
        "éléments envoyés",
        "verzonden",
        "inviati",
        "posta inviata",
        "отправленные",
        "wysłane",
    ),
    "drafts": (
        "drafts",
        "draft",
        "entwürfe",
        "taslaklar",
        "borradores",
        "brouillons",
        "concepten",
        "bozze",
        "черновики",
        "szkice",
    ),
    "trash": (
        "trash",
        "deleted",
        "deleted items",
        "deleted messages",
        "bin",
        "papierkorb",
        "gelöschte elemente",
        "çöp",
        "çöp kutusu",
        "silinmiş öğeler",
        "papelera",
        "corbeille",
        "prullenbak",
        "cestino",
        "корзина",
        "kosz",
    ),
    "spam": (
        "spam",
        "junk",
        "junk e-mail",
        "junk email",
        "bulk mail",
        "istenmeyen",
        "önemsiz e-posta",
        "correo no deseado",
        "pourriel",
        "ongewenst",
        "спам",
    ),
    "archive": (
        "archive",
        "archives",
        "archiv",
        "arşiv",
        "archivo",
        "archief",
        "archivio",
        "архив",
    ),
}

_LIST_RE = re.compile(rb'^\((?P<flags>[^)]*)\) (?P<sep>"(?:[^"\\]|\\.)*"|NIL) (?P<name>.*)$')


class ImapError(Exception):
    """A failure with a message fit to show the user."""

    def __init__(self, message: str, kind: str = "error"):
        super().__init__(message)
        self.kind = kind  # auth | network | tls | protocol | error


# --- modified UTF-7 (RFC 3501 §5.1.3) ---------------------------------------


def decode_mutf7(name: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(name):
        c = name[i]
        if c != "&":
            out.append(c)
            i += 1
            continue
        end = name.find("-", i)
        if end == -1:
            out.append(name[i:])
            break
        chunk = name[i + 1 : end]
        if not chunk:
            out.append("&")
        else:
            b64 = chunk.replace(",", "/")
            b64 += "=" * (-len(b64) % 4)
            try:
                out.append(base64.b64decode(b64).decode("utf-16-be"))
            except (ValueError, UnicodeDecodeError):
                out.append(name[i : end + 1])
        i = end + 1
    return "".join(out)


def encode_mutf7(name: str) -> str:
    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        if buf:
            raw = "".join(buf).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode().rstrip("=").replace("/", ",") + "-")
            buf.clear()

    for c in name:
        if 0x20 <= ord(c) <= 0x7E:
            flush()
            out.append("&-" if c == "&" else c)
        else:
            buf.append(c)
    flush()
    return "".join(out)


# --- connecting ---------------------------------------------------------------


def connect(server: Server, password: str, timeout: int = TIMEOUT) -> imaplib.IMAP4:
    """Open an authenticated IMAP connection, or raise ImapError."""
    context = ssl.create_default_context()
    try:
        conn: imaplib.IMAP4
        if server.security == "ssl":
            conn = imaplib.IMAP4_SSL(server.host, server.port, ssl_context=context, timeout=timeout)
        else:
            conn = imaplib.IMAP4(server.host, server.port, timeout=timeout)
            if server.security == "starttls":
                conn.starttls(ssl_context=context)
    except ssl.SSLCertVerificationError as exc:
        raise ImapError(
            f"The server's TLS certificate is not trusted: {exc.verify_message}", "tls"
        ) from exc
    except ssl.SSLError as exc:
        raise ImapError(f"TLS handshake failed: {exc.reason or exc}", "tls") from exc
    except (socket.gaierror, socket.herror) as exc:
        raise ImapError(f"Cannot resolve {server.host}", "network") from exc
    except TimeoutError as exc:
        raise ImapError(f"Timed out connecting to {server.host}:{server.port}", "network") from exc
    except (ConnectionError, OSError) as exc:
        raise ImapError(f"Cannot connect to {server.host}:{server.port}: {exc}", "network") from exc
    except imaplib.IMAP4.error as exc:
        raise ImapError(f"The server refused the connection: {exc}", "protocol") from exc

    try:
        conn.login(server.username, password)
    except imaplib.IMAP4.error as exc:
        with contextlib.suppress(Exception):
            conn.logout()
        text = str(exc)
        if "PRIVACYREQUIRED" in text or "plaintext" in text.lower():
            raise ImapError("The server requires an encrypted connection for login", "tls") from exc
        raise ImapError(
            "Login failed. Check the user name and password; providers such as Gmail, "
            "iCloud, Yahoo and Fastmail require an app password.",
            "auth",
        ) from exc
    # Servers may advertise more after login than before it; Gmail lists ENABLE
    # and CONDSTORE only once authenticated (measured 2026-12-07). imaplib keeps
    # the pre-login list, so refresh it.
    with contextlib.suppress(imaplib.IMAP4.error, OSError):
        typ, data = conn.capability()
        if typ == "OK" and data and data[-1]:
            raw = (
                data[-1].decode(errors="replace") if isinstance(data[-1], bytes) else str(data[-1])
            )
            conn.capabilities = tuple(raw.upper().split())
    return conn


def _logout(conn: imaplib.IMAP4) -> None:
    with contextlib.suppress(Exception):
        conn.logout()


# --- probing ------------------------------------------------------------------


@dataclass
class Folder:
    name: str  # as the server spells it (modified UTF-7)
    display: str  # decoded
    flags: list[str]
    role: str | None = None

    @property
    def selectable(self) -> bool:
        return "\\noselect" not in self.flags and "\\nonexistent" not in self.flags


@dataclass
class ProbeResult:
    capabilities: list[str]
    folders: list[Folder]
    separator: str
    roles: dict[str, str] = field(default_factory=dict)
    topology: str = "folders"
    provider: str = "generic"

    @property
    def gmail(self) -> bool:
        return any(c.upper() == "X-GM-EXT-1" for c in self.capabilities)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "topology": self.topology,
            "separator": self.separator,
            "roles": self.roles,
            "gmail_labels": self.gmail,
            "folders": [
                {"name": f.name, "display": f.display, "role": f.role}
                for f in self.folders
                if f.selectable
            ],
            "unresolved": [
                r for r in ("sent", "drafts", "trash", "spam", "archive") if r not in self.roles
            ],
        }


def _unquote(raw: bytes) -> str:
    s = raw.strip()
    if s.startswith(b'"') and s.endswith(b'"'):
        s = s[1:-1].replace(b'\\"', b'"').replace(b"\\\\", b"\\")
    return s.decode("utf-8", errors="replace")


def parse_list(data: list[Any]) -> tuple[list[Folder], str]:
    """Parse imaplib's LIST response, including literal-encoded names."""
    folders: list[Folder] = []
    separators: list[str] = []
    items = list(data)
    i = 0
    while i < len(items):
        item = items[i]
        i += 1
        if item is None:
            continue
        if isinstance(item, tuple):  # (b'(\\flags) "/" {12}', b'literal name')
            head, literal = item[0], item[1]
            m = _LIST_RE.match(head.strip() + b" X")
            if not m:
                continue
            name = literal.decode("utf-8", errors="replace")
        else:
            m = _LIST_RE.match(item.strip())
            if not m:
                continue
            name = _unquote(m.group("name"))
        flags = m.group("flags").decode(errors="replace").lower().split()
        sep_raw = m.group("sep")
        sep = "" if sep_raw == b"NIL" else _unquote(sep_raw)
        if sep:
            separators.append(sep)
        folders.append(Folder(name=name, display=decode_mutf7(name), flags=flags))
    return folders, (separators[0] if separators else "/")


def resolve_roles(
    folders: list[Folder], separator: str, capabilities: list[str]
) -> tuple[dict[str, str], str, str]:
    """Return (roles, topology, provider) for a folder list."""
    roles: dict[str, str] = {}
    for f in folders:
        if not f.selectable:
            continue
        if f.name.upper() == "INBOX":
            f.role = "inbox"
            roles.setdefault("inbox", f.name)
            continue
        for flag in f.flags:
            role = SPECIAL_USE.get(flag)
            if role and role not in roles:
                f.role = role
                roles[role] = f.name
                break

    gmail = any(c.upper() == "X-GM-EXT-1" for c in capabilities)
    if gmail and "all" not in roles:
        for f in folders:
            if (
                f.selectable
                and f.name.startswith(("[Gmail]/", "[Google Mail]/"))
                and f.display.split("/", 1)[1].lower() in ("all mail", "tüm postalar")
            ):
                f.role = "all"
                roles["all"] = f.name

    for role, hints in NAME_HINTS.items():
        if role in roles:
            continue
        for f in folders:
            if not f.selectable or f.role:
                continue
            leaf = f.display.rsplit(separator or "/", 1)[-1].lower()
            if leaf in hints:
                f.role = role
                roles[role] = f.name
                break

    roles.setdefault("inbox", "INBOX")
    # Only Gmail stores every message in All Mail and treats folders as labels.
    # Other servers may flag a virtual folder \All; that is a view, not storage.
    topology = "allmail" if gmail and "all" in roles else "folders"
    provider = "gmail" if gmail else "generic"
    return roles, topology, provider


def probe(server: Server, password: str) -> ProbeResult:
    conn = connect(server, password)
    try:
        caps = [c.decode() if isinstance(c, bytes) else str(c) for c in conn.capabilities]
        typ, data = conn.list()
        if typ != "OK":
            raise ImapError("The server did not list its folders", "protocol")
        folders, separator = parse_list(data)
    finally:
        _logout(conn)
    roles, topology, provider = resolve_roles(folders, separator, caps)
    return ProbeResult(
        capabilities=caps,
        folders=folders,
        separator=separator,
        roles=roles,
        topology=topology,
        provider=provider,
    )


# --- Gmail operations -------------------------------------------------------------


def _quote_mailbox(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _quote_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


class Outcome:
    DONE = "done"
    ABSENT = "absent"  # not in any of the folders it was looked for in
    AMBIGUOUS = "ambiguous"  # several messages share the Message-ID: refused


class WriteClient:
    """Changes made on the server first, then mirrored locally by mbsync.

    Moving a message is a single server operation (``UID MOVE``, or COPY plus
    a UID-scoped expunge), so the server never deletes a source before the copy
    exists — the property a local file move followed by mbsync's upload and
    expunge cannot promise when the server refuses the upload.

    Messages are found by Message-ID in a named folder, so no UID bookkeeping
    is shared with mbsync. When several messages in that folder carry the same
    Message-ID, nothing is done: one of them may be a sender's forgery of a
    message you keep.

    Gmail is driven through its own extensions, following Gmail's IMAP
    documentation: archiving removes the Inbox label, copying out of All Mail
    into Trash or Spam moves the message there, copying into INBOX adds the
    label, and moving out of Trash or Spam restores it. UNVERIFIED against a
    real Gmail account in CI (there is none); see tests/test_gmail_ops.py.
    """

    def __init__(self, server: Server, password: str, all_mail: str | None = None):
        self.conn = connect(server, password)
        self.caps = {str(c).upper() for c in self.conn.capabilities}
        self.gmail = "X-GM-EXT-1" in self.caps
        self.all_mail = all_mail
        self.selected: str | None = None
        self._known: set[str] = set()

    def close(self) -> None:
        _logout(self.conn)

    def __enter__(self) -> WriteClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- folders -------------------------------------------------------------

    def select(self, folder: str) -> bool:
        if self.selected == folder:
            return True
        typ, _ = self.conn.select(_quote_mailbox(folder))
        self.selected = folder if typ == "OK" else None
        return typ == "OK"

    def ensure(self, folder: str) -> None:
        """Create ``folder`` on the server unless it exists."""
        if folder in self._known:
            return
        typ, data = self.conn.list('""', _quote_mailbox(folder))
        if typ != "OK" or not [d for d in data if d]:
            typ, data = self.conn.create(_quote_mailbox(folder))
            if typ != "OK":
                raise ImapError(f"The server refused to create {decode_mutf7(folder)}", "protocol")
            with contextlib.suppress(imaplib.IMAP4.error):
                self.conn.subscribe(_quote_mailbox(folder))
        self._known.add(folder)

    # --- finding -------------------------------------------------------------

    def find(self, message_id: str) -> list[bytes]:
        mid = message_id.strip("<>")
        if not mid.isascii():
            log.warning("Cannot search the server for a non-ASCII Message-ID")
            return []
        if self.gmail:
            clean = mid.replace('"', "").replace("\\", "")
            typ, data = self.conn.uid("SEARCH", "X-GM-RAW", f'"rfc822msgid:{clean}"')
        else:
            typ, data = self.conn.uid("SEARCH", "HEADER", "MESSAGE-ID", _quote_string(f"<{mid}>"))
        if typ != "OK" or not data or not data[0]:
            return []
        return data[0].split()

    def _locate(self, sources: list[str], message_id: str) -> tuple[str, bytes] | str:
        for source in sources:
            if not self.select(source):
                continue
            uids = self.find(message_id)
            if not uids:
                continue
            if len(uids) > 1:
                log.warning(
                    "Not touching %d messages that share one Message-ID in %s",
                    len(uids),
                    decode_mutf7(source),
                )
                return Outcome.AMBIGUOUS
            return source, uids[0]
        return Outcome.ABSENT

    # --- writing -------------------------------------------------------------

    def _expunge(self, uid: str) -> None:
        if "UIDPLUS" in self.caps:
            typ, _ = self.conn.uid("EXPUNGE", uid)
        else:
            typ, _ = self.conn.expunge()
        if typ != "OK":
            raise ImapError("The server refused to expunge the message", "protocol")

    def move(self, sources: list[str], message_id: str, dest: str) -> str:
        """Move a message to ``dest`` from the first source folder holding it."""
        found = self._locate([s for s in sources if s != dest], message_id)
        if isinstance(found, str):
            return found
        source, uid_b = found
        uid = uid_b.decode()
        dest_q = _quote_mailbox(dest)
        if self.gmail and source == self.all_mail:
            typ, _ = self.conn.uid("COPY", uid, dest_q)  # label semantics
        elif "MOVE" in self.caps:
            typ, _ = self.conn.uid("MOVE", uid, dest_q)
        else:
            typ, _ = self.conn.uid("COPY", uid, dest_q)
            if typ == "OK":
                self.conn.uid("STORE", uid, "+FLAGS.SILENT", "(\\Deleted)")
                self._expunge(uid)
        if typ != "OK":
            raise ImapError(
                f"The server refused to move the message to {decode_mutf7(dest)}", "protocol"
            )
        return Outcome.DONE

    def delete(self, sources: list[str], message_id: str) -> str:
        """Delete a message for good from the first source folder holding it."""
        found = self._locate(sources, message_id)
        if isinstance(found, str):
            return found
        _, uid_b = found
        uid = uid_b.decode()
        typ, _ = self.conn.uid("STORE", uid, "+FLAGS.SILENT", "(\\Deleted)")
        if typ != "OK":
            raise ImapError("The server refused to delete the message", "protocol")
        self._expunge(uid)
        return Outcome.DONE

    def append(self, folder: str, raw: bytes, flags: str = "(\\Seen)") -> None:
        self.ensure(folder)
        typ, data = self.conn.append(_quote_mailbox(folder), flags, None, raw)
        if typ != "OK":
            raise ImapError(f"The server refused to store the message: {data}", "protocol")

    def gmail_restore(self, trash_or_spam: list[str], message_id: str) -> str:
        """Back to the Inbox: moved out of Trash or Spam when it is in either
        (a COPY would leave it there to be purged), else given the Inbox label."""
        found = self._locate(trash_or_spam, message_id)
        if found == Outcome.AMBIGUOUS:
            return found
        if not isinstance(found, str):
            _, uid_b = found
            typ, _ = self.conn.uid("MOVE", uid_b.decode(), _quote_mailbox("INBOX"))
            if typ != "OK":
                raise ImapError("Gmail refused to restore the message", "protocol")
            return Outcome.DONE
        return self.gmail_labels(message_id, ["\\Inbox"], [])

    def gmail_labels(self, message_id: str, add: list[str], remove: list[str]) -> str:
        if not self.all_mail:
            return Outcome.ABSENT
        found = self._locate([self.all_mail], message_id)
        if isinstance(found, str):
            return found
        uid = found[1].decode()

        def fmt(labels: list[str]) -> str:
            # System labels (\\Inbox) go unquoted; user labels quoted, mUTF-7.
            return (
                "("
                + " ".join(
                    lab if lab.startswith("\\") else _quote_mailbox(encode_mutf7(lab))
                    for lab in labels
                )
                + ")"
            )

        for sign, labels in (("+", add), ("-", remove)):
            if labels:
                typ, _ = self.conn.uid("STORE", uid, f"{sign}X-GM-LABELS", fmt(labels))
                if typ != "OK":
                    raise ImapError("Gmail refused the label change", "protocol")
        return Outcome.DONE
