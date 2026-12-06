"""Translate Gmail search syntax into notmuch queries.

The translator tokenizes first and rewrites token by token, so an operator is
only ever recognised where it stands as an operator: never inside a quoted
phrase (``subject:"is:unread"`` stays a phrase), never inside another word
(``is:ready`` is a label called ``ready``, not ``is:read`` plus ``y``).

Supported syntax, mirroring Gmail:

* ``from: to: cc: bcc: subject: list: deliveredto: rfc822msgid: filename:``
* ``is:`` / ``in:`` / ``label:`` / ``has:`` with Gmail's names
  (``is:starred``, ``in:sent``, ``label:^u`` …); anything else is a label
* ``after: before: older: newer:`` (``YYYY/MM/DD``) and
  ``older_than: newer_than:`` (``7d``, ``2m``, ``1y``)
* ``larger: smaller: size:`` (``5M``, ``100K``) — applied outside notmuch,
  which has no size index
* ``"exact phrase"``, ``-negation``, ``OR``, ``AND``, ``( … )``,
  ``{a b c}`` (any of), ``+word``
* ``from:me`` / ``to:me`` resolve to the account's own address

As in Gmail, spam and trash are left out unless the query asks for them
(``in:spam``, ``in:trash``, ``in:anywhere``); notmuch implements that with its
``exclude_tags`` setting, and ``include_excluded`` turns it off.
"""

from __future__ import annotations

import calendar
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

MAX_QUERY_LENGTH = 2048


@dataclass
class Translation:
    query: str
    min_size: int | None = None
    max_size: int | None = None
    include_excluded: bool = False
    # Operators the user typed that have no local meaning (has:drive …).
    ignored: list[str] = field(default_factory=list)

    @property
    def size_filtered(self) -> bool:
        return self.min_size is not None or self.max_size is not None


# --- tag vocabulary -----------------------------------------------------------

_IS = {
    "read": "NOT tag:unread",
    "unread": "tag:unread",
    "starred": "tag:flagged",
    "flagged": "tag:flagged",
    "important": "tag:important",
    "muted": "tag:muted",
    "snoozed": "tag:snoozed",
    "inbox": "tag:inbox",
    "sent": "tag:sent",
    "draft": "tag:draft",
    "drafts": "tag:draft",
    "trash": "tag:deleted",
    "spam": "tag:spam",
    "chat": "tag:chat",
    "encrypted": "tag:encrypted",
    "signed": "tag:signed",
    "replied": "tag:replied",
    "answered": "tag:replied",
}

_IN = {
    "inbox": "tag:inbox",
    "sent": "tag:sent",
    "trash": "tag:deleted",
    "bin": "tag:deleted",
    "spam": "tag:spam",
    "junk": "tag:spam",
    "drafts": "tag:draft",
    "draft": "tag:draft",
    "starred": "tag:flagged",
    "important": "tag:important",
    "archive": "tag:archive",
}

_HAS = {
    "attachment": "tag:attachment",
    "userlabels": None,  # resolved against real labels; unsupported here
    "nouserlabels": None,
}

# Gmail's internal system-label codes, as accepted by label:^x.
_LABEL_CODES = {
    "^i": "tag:inbox",
    "^u": "tag:unread",
    "^f": "tag:sent",
    "^s": "tag:spam",
    "^k": "tag:deleted",
    "^t": "tag:flagged",
    "^r": "tag:draft",
    "^p": "tag:important",
    "^io_im": "tag:important",
    "^ss": "tag:snoozed",
}

# Gmail operators with no local equivalent. Dropped, and reported back.
_UNSUPPORTED_HAS = {
    "drive",
    "document",
    "spreadsheet",
    "presentation",
    "youtube",
    "bimi",
    "drive_video",
    "drive_web",
    "actionable",
}
_UNSUPPORTED_FIELDS = {"category", "circle", "charset"}

# notmuch prefixes we pass a value to. Header prefixes (Cc, Bcc, List,
# DeliveredTo) need matching [index] entries in the notmuch config, which
# metomail writes for every account.
_FIELDS = {
    "from": "from",
    "to": "to",
    "cc": "Cc",
    "bcc": "Bcc",
    "subject": "subject",
    "list": "List",
    "deliveredto": "DeliveredTo",
    "rfc822msgid": "id",
    "filename": "attachment",
    "body": "body",
    "tag": "tag",
    "folder": "folder",
    "path": "path",
    "thread": "thread",
    "id": "id",
    "mimetype": "mimetype",
}

_SAFE_VALUE = re.compile(r"^[\w@.+\-/*:]+$", re.UNICODE)
_SIZE_RE = re.compile(r"^(\d+)\s*([KMG])?B?$", re.IGNORECASE)
_RELATIVE_RE = re.compile(r"^(\d+)([dmy])$", re.IGNORECASE)
_DATE_RE = re.compile(r"^(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})$")


# --- tokenizer ---------------------------------------------------------------


@dataclass
class _Tok:
    kind: str  # "word", "phrase", "lparen", "rparen", "lbrace", "rbrace"
    text: str
    negate: bool = False
    value: str | None = None  # set for field:"quoted value"


def _scan_quoted(query: str, start: int) -> tuple[str, int]:
    """Read a quoted string whose opening quote is at ``start``.

    A doubled quote inside is a literal quote (notmuch's own escape), so a
    value can round-trip any character. Returns (content, index after it);
    an unterminated string runs to the end of the query.
    """
    out: list[str] = []
    i, n = start + 1, len(query)
    while i < n:
        c = query[i]
        if c == '"':
            if i + 1 < n and query[i + 1] == '"':
                out.append('"')
                i += 2
                continue
            return "".join(out), i + 1
        out.append(c)
        i += 1
    return "".join(out), n


def _tokenize(query: str) -> list[_Tok]:
    toks: list[_Tok] = []
    i, n = 0, len(query)
    while i < n:
        c = query[i]
        if c.isspace():
            i += 1
            continue
        negate = False
        if c == "-" and i + 1 < n and not query[i + 1].isspace():
            negate = True
            i += 1
            c = query[i]
        if c == "(":
            toks.append(_Tok("lparen", "(", negate))
            i += 1
        elif c == ")":
            toks.append(_Tok("rparen", ")"))
            i += 1
        elif c == "{":
            toks.append(_Tok("lbrace", "{", negate))
            i += 1
        elif c == "}":
            toks.append(_Tok("rbrace", "}"))
            i += 1
        elif c == '"':
            text, i = _scan_quoted(query, i)
            toks.append(_Tok("phrase", text, negate))
        else:
            j = i
            while j < n and not query[j].isspace() and query[j] not in '(){}"':
                j += 1
            word = query[i:j]
            # field:"quoted value" and field:(group) stay attached to the field
            if word.endswith(":") and j < n and query[j] == '"':
                text, j = _scan_quoted(query, j)
                toks.append(_Tok("word", word, negate, value=text))
            elif word:
                toks.append(_Tok("word", word, negate))
            i = j
    return toks


# --- helpers ------------------------------------------------------------------


def _quote(value: str) -> str:
    if value and _SAFE_VALUE.match(value):
        return value
    return '"' + value.replace('"', '""') + '"'


def _phrase(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def relative_date(spec: str, now: datetime | None = None) -> str | None:
    m = _RELATIVE_RE.match(spec)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    now = now or datetime.now()
    if unit == "d":
        dt = now - timedelta(days=n)
    elif unit == "m":
        month, year = now.month - n, now.year
        while month < 1:
            month += 12
            year -= 1
        dt = now.replace(
            year=year, month=month, day=min(now.day, calendar.monthrange(year, month)[1])
        )
    else:
        year = now.year - n
        dt = now.replace(year=year, day=min(now.day, calendar.monthrange(year, now.month)[1]))
    return dt.strftime("%Y-%m-%d")


def _absolute_date(spec: str) -> str | None:
    m = _DATE_RE.match(spec)
    if not m:
        return None
    y, mo, d = (int(g) for g in m.groups())
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return None
    return f"{y:04d}-{mo:02d}-{d:02d}"


def parse_size(spec: str) -> int | None:
    m = _SIZE_RE.match(spec.strip())
    if not m:
        return None
    mult = {"K": 1024, "M": 1024**2, "G": 1024**3}.get((m.group(2) or "").upper(), 1)
    return int(m.group(1)) * mult


# --- translation ---------------------------------------------------------------


class _Translator:
    def __init__(self, me: list[str]):
        self.me = [m for m in me if m]
        self.out = Translation(query="")

    def term(self, tok: _Tok) -> str | None:
        """Translate one word or phrase token. None means "drop this token"."""
        if tok.kind == "phrase":
            return _phrase(tok.text) if tok.text else None

        word = tok.text
        upper = word.upper()
        if upper in ("OR", "AND", "NOT") and not tok.negate:
            return upper
        if word.startswith("+") and len(word) > 1:
            return _phrase(word[1:])

        field_name, sep, value = word.partition(":")
        if not sep or not field_name:
            return word if word not in ("-", "+") else None
        key = field_name.lower()

        quoted = tok.value is not None
        if tok.value is not None:
            value = tok.value
            word = f"{field_name}:{_phrase(value)}"

        if key in ("is", "in", "label", "has"):
            return self._tag_like(key, value, word)
        if key in ("larger", "smaller", "size"):
            size = parse_size(value)
            if size is None:
                self.out.ignored.append(word)
                return None
            if key == "smaller":
                self.out.max_size = size
            else:  # Gmail's size: means "larger than"
                self.out.min_size = size
            return None
        if key in ("older_than", "newer_than"):
            d = relative_date(value)
            if d is None:
                self.out.ignored.append(word)
                return None
            return f"date:..{d}" if key == "older_than" else f"date:{d}.."
        if key in ("after", "newer", "before", "older"):
            d = _absolute_date(value)
            if d is None:
                self.out.ignored.append(word)
                return None
            return f"date:{d}.." if key in ("after", "newer") else f"date:..{d}"
        if key == "date":
            return "date:" + value.replace("/", "-")
        if key in ("from", "to") and value.lower() == "me":
            if not self.me:
                self.out.ignored.append(word)
                return None
            terms = [f"{key}:{_quote(m)}" for m in self.me]
            return terms[0] if len(terms) == 1 else "(" + " OR ".join(terms) + ")"
        if key in _FIELDS:
            if not value:
                return None
            if key == "rfc822msgid":
                value = value.strip("<>")
            return f"{_FIELDS[key]}:{_phrase(value) if quoted else _quote(value)}"
        if key in _UNSUPPORTED_FIELDS:
            self.out.ignored.append(word)
            return None
        # Not an operator we know: search for it as text.
        return _phrase(word)

    def _tag_like(self, key: str, value: str, word: str) -> str | None:
        low = value.lower()
        if key == "in" and low == "anywhere":
            self.out.include_excluded = True
            return None
        if key == "is" and low in _IS:
            return _IS[low]
        if key == "in" and low in _IN:
            return _IN[low]
        if key == "label" and low in _LABEL_CODES:
            return _LABEL_CODES[low]
        if key == "has":
            if low in _UNSUPPORTED_HAS or low.startswith("category"):
                self.out.ignored.append(word)
                return None
            if low.endswith(("-star", "-bang", "-check", "-info", "-guillemet", "-question")):
                return "tag:flagged"
            if low in _HAS:
                mapped = _HAS[low]
                if mapped is None:
                    self.out.ignored.append(word)
                return mapped
        if key in ("is", "has") and low.startswith("^"):
            self.out.ignored.append(word)
            return None
        if not value:
            return None
        return f"tag:{_quote(value)}"

    def run(self, toks: list[_Tok]) -> str:
        parts: list[str] = []
        stack: list[tuple[list[str], bool, str]] = []
        for tok in toks:
            if tok.kind in ("lparen", "lbrace"):
                stack.append((parts, tok.negate, tok.kind))
                parts = []
                continue
            if tok.kind in ("rparen", "rbrace"):
                if not stack:
                    continue  # stray closer: ignore
                outer, negate, kind = stack.pop()
                inner = _strip_dangling(parts)
                if kind == "lbrace":
                    inner = _join_or(inner)
                group = "(" + " ".join(inner) + ")" if inner else ""
                parts = outer
                if group:
                    parts.append(("NOT " if negate else "") + group)
                continue
            translated = self.term(tok)
            if translated is None:
                continue
            if tok.negate:
                needs_group = " " in translated and not translated.startswith(("(", '"'))
                translated = "NOT " + (f"({translated})" if needs_group else translated)
            parts.append(translated)
        # Unclosed groups: close them implicitly.
        while stack:
            outer, negate, kind = stack.pop()
            inner = _strip_dangling(parts)
            if kind == "lbrace":
                inner = _join_or(inner)
            parts = outer
            if inner:
                parts.append(("NOT " if negate else "") + "(" + " ".join(inner) + ")")
        return " ".join(_strip_dangling(parts))


def _strip_dangling(parts: list[str]) -> list[str]:
    """Drop boolean operators left without an operand (``a OR``, ``AND b``)."""
    ops = {"OR", "AND", "NOT"}
    out: list[str] = []
    for p in parts:
        if p in ("OR", "AND") and (not out or out[-1] in ops):
            continue
        out.append(p)
    while out and out[-1] in ops:
        out.pop()
    return out


def _join_or(parts: list[str]) -> list[str]:
    terms = [p for p in parts if p not in ("OR", "AND")]
    joined: list[str] = []
    for i, t in enumerate(terms):
        if i:
            joined.append("OR")
        joined.append(t)
    return joined


def translate_query(query: str, me: list[str] | None = None) -> Translation:
    """Translate a Gmail-style query. ``me`` is the account's own addresses."""
    if len(query) > MAX_QUERY_LENGTH:
        raise ValueError("Query too long")
    text = query.strip()
    if not text or text == "*":
        return Translation(query="*")
    tr = _Translator(me or [])
    result = tr.run(_tokenize(text))
    tr.out.query = result or "*"
    return tr.out
