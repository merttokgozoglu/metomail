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
import hashlib
import imaplib
import logging
import re
import socket
import ssl
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, Literal

from metomail.accounts import Server
from metomail.credentials import Bearer, Credential, as_credential, xoauth2

log = logging.getLogger("metomail.imap")

TIMEOUT = 20
# A search through a large folder on a server that keeps no index of headers.
SEARCH_TIMEOUT = 120
# Python applies a socket timeout to a whole sendall(), not to each pause, so
# an upload needs time in proportion to its size: this assumes the uplink
# moves at least 50 kB/s.
MIN_UPLOAD_RATE = 50_000


def upload_timeout(size: int) -> float:
    """Seconds to allow for sending ``size`` bytes."""
    return float(max(TIMEOUT, size / MIN_UPLOAD_RATE))


@contextlib.contextmanager
def socket_timeout(sock: Any, seconds: float) -> Iterator[None]:
    """Temporarily give ``sock`` another timeout (no-op without a socket)."""
    if not hasattr(sock, "settimeout"):
        yield
        return
    previous = sock.gettimeout()
    sock.settimeout(seconds)
    try:
        yield
    finally:
        sock.settimeout(previous)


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


_LIMIT = re.compile(
    r"\[(?:LIMIT|OVERQUOTA|UNAVAILABLE|INUSE|THROTTLED)\]|too many|throttl|\bexceeded\b",
    re.IGNORECASE,
)


class ImapError(Exception):
    """A failure with a message fit to show the user."""

    def __init__(self, message: str, kind: str = "error"):
        super().__init__(message)
        self.kind = kind  # auth | limit | network | tls | protocol | error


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
                out.append(base64.b64decode(b64, validate=True).decode("utf-16-be"))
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


def connect(server: Server, password: str | Credential, timeout: int = TIMEOUT) -> imaplib.IMAP4:
    """Open an authenticated IMAP connection, or raise ImapError.

    ``password`` is a password, or a ``Bearer`` token sent with SASL XOAUTH2.
    """
    credential = as_credential(password)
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

    if isinstance(credential, Bearer) and "AUTH=XOAUTH2" not in {
        str(c).upper() for c in conn.capabilities
    }:
        _logout(conn)
        raise ImapError("This server does not offer OAuth sign-in (XOAUTH2)", "protocol")
    try:
        if isinstance(credential, Bearer):
            _authenticate_xoauth2(conn, server.username, credential.token)
        else:
            conn.login(server.username, credential.value)
    except imaplib.IMAP4.abort as exc:
        with contextlib.suppress(Exception):
            conn.logout()
        raise ImapError(f"The connection to {server.host} broke during login", "network") from exc
    except imaplib.IMAP4.error as exc:
        with contextlib.suppress(Exception):
            conn.logout()
        text = str(exc)
        if _LIMIT.search(text):
            # No word about the password: too many connections, or too much.
            raise ImapError(
                f"The server does not let us in right now: {server_text(exc)}", "limit"
            ) from exc
        if isinstance(credential, Bearer):
            raise ImapError(
                "The server refused the sign-in token. Sign in with Google again; if that "
                "does not help, check that IMAP is enabled in Gmail's settings.",
                "auth",
            ) from exc
        if "PRIVACYREQUIRED" in text or "plaintext" in text.lower():
            raise ImapError("The server requires an encrypted connection for login", "tls") from exc
        said = server_text(exc)
        raise ImapError(
            "Login failed. Check the user name and password; providers such as Gmail, "
            "iCloud, Yahoo and Fastmail require an app password."
            + (f" The server said: {said}" if said else ""),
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


def server_text(exc: BaseException) -> str:
    """The server's own words from an imaplib error, made safe to show.

    It often says what is wrong ("IMAP access is disabled", an [ALERT]) where
    our message can only guess.
    """
    raw = exc.args[0] if exc.args else ""
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
    if text.startswith(("b'", 'b"')) and text[-1:] in ("'", '"'):
        text = text[2:-1]
    text = "".join(c if c.isprintable() else " " for c in text)
    return " ".join(text.split())[:200]


def _authenticate_xoauth2(conn: imaplib.IMAP4, user: str, token: str) -> None:
    if "AUTH=XOAUTH2" not in {str(c).upper() for c in conn.capabilities}:
        raise imaplib.IMAP4.error("the server does not offer AUTH=XOAUTH2")
    sent = False

    def answer(challenge: bytes) -> bytes:
        nonlocal sent
        if not sent:
            sent = True
            return xoauth2(user, token)
        # A second challenge is the server's error report (base64 JSON); SASL
        # wants an empty reply, after which the server answers NO.
        return b""

    conn.authenticate("XOAUTH2", answer)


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
    prefix: str = ""  # of the user's own folders: "INBOX." on Courier and cPanel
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
            "prefix": self.prefix,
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


_NAMESPACE = re.compile(rb'^\(\("((?:[^"\\]|\\.)*)" ')


def _prefix(conn: imaplib.IMAP4) -> str:
    """What the server puts before the names of the user's own folders (RFC
    2342). isync leaves it out of the names on disk."""
    if "NAMESPACE" not in conn.capabilities:
        return ""
    typ, data = conn.namespace()
    m = _NAMESPACE.match(data[0]) if typ == "OK" and data and data[0] else None
    return _unquote(b'"' + m[1] + b'"') if m else ""


def folder_prefix(server: Server, password: str | Credential) -> str:
    conn = connect(server, password)
    try:
        return _prefix(conn)
    finally:
        _logout(conn)


def probe(server: Server, password: str | Credential) -> ProbeResult:
    conn = connect(server, password)
    try:
        caps = [c.decode() if isinstance(c, bytes) else str(c) for c in conn.capabilities]
        typ, data = conn.list()
        if typ != "OK":
            raise ImapError("The server did not list its folders", "protocol")
        folders, separator = parse_list(data)
        prefix = _prefix(conn)
    finally:
        _logout(conn)
    roles, topology, provider = resolve_roles(folders, separator, caps)
    return ProbeResult(
        capabilities=caps,
        folders=folders,
        separator=separator,
        prefix=prefix,
        roles=roles,
        topology=topology,
        provider=provider,
    )


# --- Gmail operations -------------------------------------------------------------


_NEWLINE = re.compile(rb"\r\n|\r|\n")
_MESSAGE_ID = re.compile(rb"^message-id:[ \t]*(?:\r?\n[ \t]+)?<([^<>\s]+)>", re.I | re.M)


def message_id_of(raw: bytes) -> str | None:
    """The Message-ID in a message's header (folded or not), or None."""
    head = re.split(rb"\r?\n\r?\n", raw, maxsplit=1)[0]
    m = _MESSAGE_ID.search(head)
    return m.group(1).decode("utf-8", errors="replace") if m else None


def decode_reply(data: Any) -> str:
    """What a server said, for a message or a log line."""
    parts = [d.decode("utf-8", "replace") if isinstance(d, bytes) else str(d) for d in data or []]
    return " ".join(parts).strip()


def _same_folder(a: str, b: str) -> bool:
    return a == b or (a.upper() == "INBOX" and b.upper() == "INBOX")


def _chunks(uids: list[str], size: int = 500) -> Iterator[str]:
    """UID sets of at most ``size`` UIDs, short enough for any command line."""
    for i in range(0, len(uids), size):
        yield ",".join(uids[i : i + size])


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

    def __init__(self, server: Server, password: str | Credential, all_mail: str | None = None):
        self.conn = connect(server, password)
        self.caps = {str(c).upper() for c in self.conn.capabilities}
        self.gmail = "X-GM-EXT-1" in self.caps
        self.all_mail = all_mail
        self.selected: str | None = None
        self._known: set[str] = set()
        # Messages their Message-ID cannot find on the server (none, one
        # notmuch normalised, raw 8-bit bytes): Message-ID → server folder →
        # (UIDVALIDITY, UID) from mbsync's state, or None when ambiguous.
        self.uids: dict[str, dict[str, tuple[int, int] | None]] = {}
        self._validity: dict[str, int] = {}
        # Sizes, and digests of what was compared, by (folder, UID): messages
        # do not change, and thousands may share one Message-ID or size.
        self._sizes: dict[tuple[str, str], int] = {}
        self._digests: dict[tuple[str, str], bytes] = {}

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
        if typ == "OK":
            raw = self.conn.untagged_responses.get("UIDVALIDITY", [b""])[-1]
            text = raw.decode() if isinstance(raw, bytes) else str(raw or "")
            self._validity[folder] = int(text) if text.strip().isdigit() else 0
        return typ == "OK"

    def ensure(self, folder: str) -> None:
        """Create ``folder`` on the server unless it exists."""
        if folder in self._known:
            return
        typ, data = self.conn.list('""', _quote_mailbox(folder))
        # LIST takes "*" and "%" in a name for wildcards, and also names a
        # folder that is only the parent of others and holds no mail.
        listed = parse_list(data)[0] if typ == "OK" else []
        if not any(f.selectable and _same_folder(f.name, folder) for f in listed):
            self._create(folder)
        self._known.add(folder)

    def _create(self, folder: str) -> None:
        typ, data = self.conn.create(_quote_mailbox(folder))
        if typ != "OK":
            reason = decode_reply(data)
            if "exist" in reason.lower() and "not exist" not in reason.lower():
                return  # listed under another spelling: "Inbox/Work", or "work"
            raise ImapError(
                f"The server refused to create {decode_mutf7(folder)}: {reason}", "protocol"
            )
        with contextlib.suppress(imaplib.IMAP4.error):
            self.conn.subscribe(_quote_mailbox(folder))

    # --- finding -------------------------------------------------------------

    def find(self, message_id: str, *more: str) -> list[bytes]:
        """The UIDs of a Message-ID in the selected folder; ``more`` narrows the
        search."""
        mid = message_id.strip("<>")
        if not mid.isascii():
            log.warning("Cannot search the server for a non-ASCII Message-ID")
            return []
        if self.gmail:
            clean = mid.replace('"', "").replace("\\", "")
            typ, data = self.conn.uid("SEARCH", "X-GM-RAW", f'"rfc822msgid:{clean}"', *more)
        else:
            header = ("HEADER", "MESSAGE-ID", _quote_string(f"<{mid}>"))
            typ, data = self.conn.uid("SEARCH", *header, *more)
        if typ != "OK" or not data or not data[0]:
            return []
        return data[0].split()

    def _locate(self, sources: list[str], message_id: str) -> tuple[str, bytes] | str:
        known = self.uids.get(message_id)
        if known is not None:
            return self._locate_by_uid(sources, known)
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

    def _locate_by_uid(
        self, sources: list[str], known: dict[str, tuple[int, int] | None]
    ) -> tuple[str, bytes] | str:
        for source in sources:
            if source not in known:
                continue
            where = known[source]
            if where is None:
                log.warning(
                    "Not touching a message with several copies in %s", decode_mutf7(source)
                )
                return Outcome.AMBIGUOUS
            if not self.select(source):
                continue
            validity, uid = where
            if self._validity.get(source) != validity:
                # The folder was rebuilt on the server: these UIDs mean other messages.
                log.warning(
                    "UIDVALIDITY of %s changed; not using stored UIDs", decode_mutf7(source)
                )
                continue
            typ, data = self.conn.uid("SEARCH", "UID", str(uid))
            if typ == "OK" and data and data[0] and str(uid).encode() in data[0].split():
                return source, str(uid).encode()
        return Outcome.ABSENT

    # --- writing -------------------------------------------------------------

    def _expunge(self, uid: str) -> None:
        if "UIDPLUS" in self.caps:
            typ, _ = self.conn.uid("EXPUNGE", uid)
        else:
            typ = self._expunge_only(uid)
        if typ != "OK":
            raise ImapError("The server refused to expunge the message", "protocol")

    def _expunge_only(self, uid: str) -> str:
        """A plain EXPUNGE that removes ``uid`` and nothing else.

        Without UIDPLUS, EXPUNGE removes every message flagged \\Deleted in the
        folder, also ones another client flagged and the user can still
        undelete there. Their flags are lifted for the expunge and put back,
        also when lifting fails halfway. What remains: if the connection
        drops in between they stay lifted (back as ordinary mail, not lost),
        and a message another client flags in that moment is expunged."""
        typ, data = self.conn.uid("SEARCH", "DELETED")
        if typ != "OK":
            return typ
        others = [u.decode() for u in (data[0] or b"").split() if u.decode() != uid]
        lifted: list[str] = []
        try:
            for part in _chunks(others):
                typ, _ = self.conn.uid("STORE", part, "-FLAGS.SILENT", "(\\Deleted)")
                if typ != "OK":
                    return typ
                lifted.append(part)
            typ, _ = self.conn.expunge()
            return typ
        finally:
            for part in lifted:
                restored, _ = self.conn.uid("STORE", part, "+FLAGS.SILENT", "(\\Deleted)")
                if restored != "OK":
                    log.warning(
                        "Could not flag %d messages in %s as deleted again",
                        part.count(",") + 1,
                        decode_mutf7(self.selected or ""),
                    )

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
            # A retry after a refused STORE or expunge copies again: a second
            # copy can be deleted, a lost original cannot. (Recognising the
            # earlier copy by Message-ID and size could take a sender's
            # look-alike for it and expunge the original; round-5 review.)
            typ, _ = self.conn.uid("COPY", uid, dest_q)
            if typ == "OK":
                typ, _ = self.conn.uid("STORE", uid, "+FLAGS.SILENT", "(\\Deleted)")
                if typ == "OK":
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

    def append(
        self,
        folder: str,
        raw: bytes,
        flags: str = "(\\Seen)",
        date: float | None = None,
        unless: Literal["message-id", "same"] = "message-id",
    ) -> None:
        """Store ``raw`` in ``folder``. ``date`` (a Unix time) becomes its
        INTERNALDATE, the date servers and clients sort by: an imported message
        keeps the day it arrived.

        ``unless`` the folder has it: a message with its Message-ID, or the
        same message, byte for byte (an imported one: different mail can
        share a Message-ID). A crash between the upload and
        finishing the queued change, or a reply lost to a timeout after the
        server stored the message, ran the change again and filed a second
        copy (robustness audit)."""
        self.ensure(folder)
        mid = message_id_of(raw)
        if unless == "same":
            there = self.select(folder) and self._holds(raw, mid)
        else:
            there = bool(mid and self.select(folder) and self.find(mid))
        if there:
            log.info("%s already holds this message; not filing it twice", decode_mutf7(folder))
            return
        typ, data = self._append(folder, raw, flags, date)
        if typ != "OK" and "TRYCREATE" in decode_reply(data).upper():
            self._create(folder)
            typ, data = self._append(folder, raw, flags, date)
        if typ != "OK":
            raise ImapError(
                f"The server refused to store the message: {decode_reply(data)}", "protocol"
            )

    def _append(
        self, folder: str, raw: bytes, flags: str, date: float | None
    ) -> tuple[str, list[Any]]:
        with socket_timeout(self.conn.sock, upload_timeout(len(raw))):
            when = imaplib.Time2Internaldate(date) if date else None
            return self.conn.append(_quote_mailbox(folder), flags, when, raw)

    def _holds(self, raw: bytes, mid: str | None) -> bool:
        """Whether the selected folder has this very message. Found by its
        Message-ID, or by its size when it has none, then compared. One flagged
        as deleted does not count: it goes when a mail program empties that
        folder."""
        sent = _NEWLINE.sub(b"\r\n", raw)  # as imaplib sends it
        try:
            with socket_timeout(self.conn.sock, SEARCH_TIMEOUT):
                if mid and mid.isascii() and mid.isprintable():
                    found = self.find(mid, "UNDELETED")
                else:
                    near = ("LARGER", str(len(sent) - 1), "SMALLER", str(len(sent) + 1))
                    typ, data = self.conn.uid("SEARCH", *near, "UNDELETED")
                    found = data[0].split() if typ == "OK" and data and data[0] else []
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error as exc:
            # Rather twice than not at all: it would refuse the whole import.
            log.warning("The server does not say whether it has a message: %s", exc)
            found = []
        folder, digest = self.selected or "", hashlib.sha256(sent).digest()
        uids = [u.decode() for u in found]
        sizes = self._fetch_sizes([u for u in uids if (folder, u) not in self._sizes])
        self._sizes.update({(folder, u): size for u, size in sizes.items()})
        for uid in uids:
            if self._sizes.get((folder, uid)) != len(sent):
                continue
            if (folder, uid) not in self._digests:
                typ, data = self.conn.uid("FETCH", uid, "(BODY.PEEK[])")
                bodies = [d[1] for d in data if isinstance(d, tuple)] if typ == "OK" else []
                if not bodies:
                    # Unknown is neither yes (the message would be lost) nor no
                    # (it would be stored twice): try the change again later.
                    raise ImapError("The server did not show a message to compare with", "protocol")
                self._digests[folder, uid] = hashlib.sha256(bodies[0]).digest()
            if self._digests[folder, uid] == digest:
                return True
        return False

    def _fetch_sizes(self, uids: list[str]) -> dict[str, int]:
        sizes: dict[str, int] = {}
        for chunk in _chunks(uids):
            typ, data = self.conn.uid("FETCH", chunk, "(UID RFC822.SIZE)")
            if typ != "OK":
                raise ImapError("The server did not tell the sizes of messages", "protocol")
            for item in data:
                line = item[0] if isinstance(item, tuple) else item or b""
                uid, size = re.search(rb"UID (\d+)", line), re.search(rb"RFC822\.SIZE (\d+)", line)
                if uid and size:
                    sizes[uid[1].decode()] = int(size[1])
        return sizes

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
