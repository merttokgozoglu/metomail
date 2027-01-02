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
  ``{a b c}`` (any of), ``+word``; ``from:(a OR b)``, the field for each of them
* ``from:me`` / ``to:me`` resolve to the account's own address

As in Gmail, spam and trash are left out unless the query asks for them
(``in:spam``, ``in:trash``, ``in:anywhere``); notmuch implements that with its
``exclude_tags`` setting, and ``include_excluded`` turns it off.

A word or phrase also matches a message with an attached document that has it.
What is in documents notmuch does not know (metomail.attachments does), so the
messages are named: ``invoice`` becomes ``(invoice OR id:a@x OR id:b@x)``.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from metomail.notmuch import can_name, id_query

MAX_QUERY_LENGTH = 2048
# Messages named in one query, for all its words together. 130,000 took notmuch
# 2.5 s for the list, as much for the count, and 170 MB (measured).
MAX_NAMED = 100_000


@dataclass
class Translation:
    query: str
    min_size: int | None = None
    max_size: int | None = None
    include_excluded: bool = False
    # Operators the user typed that have no local meaning (has:drive …).
    ignored: list[str] = field(default_factory=list)
    # Messages found by what is attached to them: for each document, how many
    # of the search's words it has.
    attached: dict[str, dict[str, int]] = field(default_factory=dict)
    in_documents: bool = False  # the search has words to look for in documents
    # Its words are in so many documents that it was not looked for in them.
    too_common: bool = False

    @property
    def size_filtered(self) -> bool:
        return self.min_size is not None or self.max_size is not None


# (Message-ID, file name) of the documents that have these words; whether only
# as they are written.
FindAttached = Callable[[str, bool], list[tuple[str, str]]]


# --- tag vocabulary -----------------------------------------------------------

_IS = {
    "read": "(NOT tag:unread)",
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

# Those whose value is words; the others take it as it is.
_WORD_FIELDS = frozenset(_FIELDS) - {"rfc822msgid", "tag", "folder", "path", "thread", "id"}
_TAG_LIKE = ("is", "in", "label", "has")
_SIZES = ("larger", "smaller", "size")
_DATES = ("older_than", "newer_than", "after", "newer", "before", "older", "date")
_KNOWN = {*_FIELDS, *_TAG_LIKE, *_SIZES, *_DATES, *_UNSUPPORTED_FIELDS}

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
    of_group: bool = False  # the field: of a field:(group)


# What begins and ends a phrase: notmuch takes those that phones type as well.
_QUOTES = '"\u201c\u201d\u201e'
_CLOSING = '"\u201c\u201d'


def _scan_quoted(query: str, start: int) -> tuple[str, int]:
    """Read a quoted string whose opening quote is at ``start``.

    A doubled quote inside is a literal quote (notmuch's own escape), so a
    value can round-trip any character. Returns (content, index after it);
    an unterminated string runs to the end of the query.
    """
    out: list[str] = []
    ends = '"' if query[start] == '"' else _CLOSING
    i, n = start + 1, len(query)
    while i < n:
        c = query[i]
        if c in ends:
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
            dashes = i
            while i < n and query[i] == "-":
                i += 1
            if i == n or query[i].isspace():
                toks.append(_Tok("word", query[dashes:i]))
                continue
            negate = i - dashes == 1  # "--rm" is a word, of a pasted command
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
        elif c in _QUOTES:
            text, i = _scan_quoted(query, i)
            toks.append(_Tok("phrase", text, negate))
        else:
            j = i
            while j < n and not query[j].isspace() and query[j] not in "(){}" + _QUOTES:
                j += 1
            word = query[i:j]
            # field:"quoted value" and field:(group) stay attached to the field
            if word.endswith(":") and j < n and query[j] in _QUOTES:
                text, j = _scan_quoted(query, j)
                toks.append(_Tok("word", word, negate, value=text))
            elif word:
                begins = word.endswith(":") and j < n and query[j] in "({"
                of_group = begins and word[:-1].lower() in _KNOWN
                toks.append(_Tok("word", word, negate, of_group=of_group))
                if j < n and query[j] in _QUOTES[1:]:
                    j += 1  # 12\u201d: no phrase begins there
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


# Between two words these are notmuch's operators, in capitals as OR is. Written
# otherwise, or with something at either end, they are words; but notmuch would
# still take them for operators, and has to be given them in quotes.
_BETWEEN_WORDS = re.compile(r"(NEAR|ADJ)(/\d+)?|XOR")
_OPERATOR = re.compile(r"(?<!\w)(and|or|not|xor|near|adj)(?!\w)", re.IGNORECASE)
# "not*" is no word to notmuch either, and in quotes it is not the beginning of
# one. In this field it is.
_BEGINS_AS_OPERATOR = re.compile(r"(and|or|not|xor|near|adj)\*", re.IGNORECASE)
# What has no letter and no digit ("->", "€") is nothing to search for. Beside a
# group or after a NOT it would be an error to notmuch, or nothing be found.
_HAS_WORDS = re.compile(r"[^\W_]")
_NO_QUOTES = str.maketrans(dict.fromkeys(_QUOTES[1:], " "))
# Two dots are a range to notmuch, and "ready..." an error.
_DOTS = re.compile(r"\.{2,}")
# "c++" and "c#" are words to notmuch. In the documents' index they are a "c".
_SIGNED = re.compile(r"\W*\w+[+#]+")


# --- translation ---------------------------------------------------------------


class _TooManyNamed(Exception):
    """More than MAX_NAMED."""


class _Translator:
    def __init__(self, me: list[str], find: FindAttached | None = None):
        self.me = [m for m in me if m]
        self.find = find
        # Messages for a word that can be there twice, as a query, and how many.
        self.known: dict[tuple[str, bool], tuple[str, int]] = {}
        self.named = 0
        self.signs: list[str] = []  # what has no words in it
        self.out = Translation(query="")

    def term(self, tok: _Tok) -> str | None:
        """Translate one word or phrase token. None means "drop this token"."""
        if tok.kind == "phrase":
            return self._phrase(tok.text) if tok.text else None

        word = tok.text
        upper = word.upper()
        if upper in ("OR", "AND", "NOT"):  # a word like others after a minus
            return _phrase(word) if tok.negate else upper
        if word.startswith("+") and len(word) > 1:
            return self._phrase(word[1:])

        field_name, sep, value = word.partition(":")
        if not sep or not field_name:
            if not _HAS_WORDS.search(word):
                self.signs.append(word)
                return None
            if ".." in word:
                word = _DOTS.sub(" ", word).strip()
                if " " in word or _OPERATOR.search(word):
                    return self._phrase(word)
            if _BEGINS_AS_OPERATOR.fullmatch(word):
                return self._or_attached(f"body:{word}", word, False)
            if _OPERATOR.search(word) and (tok.negate or not _BETWEEN_WORDS.fullmatch(word)):
                return self._phrase(word)  # "near-term", "dates,and"
            return self._or_attached(word, word, False)
        key = field_name.lower()

        quoted = tok.value is not None
        if tok.value is not None:
            value = tok.value
            word = f"{field_name}:{_phrase(value)}"

        if key in _TAG_LIKE:
            return self._tag_like(key, value, word)
        if key in _SIZES:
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
            if key in _WORD_FIELDS:
                if not _HAS_WORDS.search(value):
                    self.signs.append(word)
                    return None
                value = _DOTS.sub(" ", value).strip() if ".." in value else value
                # from: and subject: cannot look for a beginning like that.
                begins = key not in ("from", "subject") and _BEGINS_AS_OPERATOR.fullmatch(value)
                quoted = quoted or bool(_OPERATOR.search(value) and not begins)
            return f"{_FIELDS[key]}:{_phrase(value) if quoted else _quote(value)}"
        if key in _UNSUPPORTED_FIELDS:
            self.out.ignored.append(word)
            return None
        # Not an operator we know: search for it as text.
        return self._phrase(word)

    def _phrase(self, text: str) -> str | None:
        if not _HAS_WORDS.search(text):
            self.signs.append(text)
            return None
        text = text.translate(_NO_QUOTES)
        if ".." in text:
            text = _DOTS.sub(" ", text).strip()
        return self._or_attached(_phrase(text), text.replace("*", " "), True)

    def _or_attached(self, term: str, words: str, exact: bool) -> str:
        """``term``, or any message with a document that has ``words``."""
        if self.find is None or _SIGNED.fullmatch(words):
            return term
        self.out.in_documents = True
        if (words, exact) not in self.known:
            found: dict[str, None] = {}
            for message_id, name in dict.fromkeys(self.find(words, exact)):
                if can_name(message_id):
                    found[message_id] = None
                    names = self.out.attached.setdefault(message_id, {})
                    names[name] = names.get(name, 0) + 1
            either = " OR ".join([f"({term}", *map(id_query, found)]) + ")" if found else term
            self.known[words, exact] = either, len(found)
        either, named = self.known[words, exact]
        self.named += named
        if self.named > MAX_NAMED:
            raise _TooManyNamed
        return either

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

    @staticmethod
    def _in_field(field_name: str, tok: _Tok) -> _Tok:
        """A word or phrase of a ``field:(group)``."""
        if tok.kind == "phrase":
            return _Tok("word", f"{field_name}:", tok.negate, tok.text)
        text = tok.text
        key, sep, _ = text.partition(":")
        if _is_operator(tok) or (sep and key.lower() in _KNOWN) or not _HAS_WORDS.search(text):
            return tok
        if text.startswith("+"):
            return _Tok("word", f"{field_name}:", tok.negate, text[1:])
        return _Tok("word", f"{field_name}:{text}", tok.negate)

    def run(self, toks: list[_Tok]) -> str:
        parts: list[str] = []
        stack: list[tuple[list[str], bool, str, str]] = []
        negated = False  # by a NOT before the token
        of_group = inside = ""  # the field of the group that begins, and of the one it is in
        for tok in toks:
            if tok.kind == "word" and not tok.negate and tok.text.upper() == "NOT":
                negated = not negated
                continue
            closes = tok.kind in ("rparen", "rbrace")
            if negated and not closes and not _is_operator(tok):
                tok.negate = not tok.negate
            negated = False
            if tok.kind == "word" and tok.text.endswith(":") and tok.value is None:
                key = tok.text[:-1].lower()
                if tok.of_group or key in _FIELDS or key in _TAG_LIKE:
                    # A field alone is nothing; what stands before it is for what follows.
                    of_group, negated = key if tok.of_group else "", tok.negate
                    continue
            if tok.kind in ("lparen", "lbrace"):
                stack.append((parts, tok.negate, tok.kind, inside))
                parts, inside, of_group = [], of_group or inside, ""
                continue
            if closes:
                if not stack:
                    continue  # stray closer: ignore
                outer, negate, kind, inside = stack.pop()
                inner = _strip_dangling(parts)
                if kind == "lbrace":
                    inner = _join_or(inner)
                group = f"({_joined(inner)})" if inner else ""
                parts = outer
                if group:
                    parts.append(_negated(group) if negate else group)
                continue
            translated = self.term(self._in_field(inside, tok) if inside else tok)
            if translated is None:
                continue
            parts.append(_negated(translated) if tok.negate else translated)
        # Unclosed groups: close them implicitly.
        while stack:
            outer, negate, kind, _ = stack.pop()
            inner = _strip_dangling(parts)
            if kind == "lbrace":
                inner = _join_or(inner)
            parts = outer
            if inner:
                group = f"({_joined(inner)})"
                parts.append(_negated(group) if negate else group)
        return _joined(_strip_dangling(parts))


def _is_operator(tok: _Tok) -> bool:
    return tok.kind == "word" and not tok.negate and tok.text.upper() in ("OR", "AND")


def _joined(parts: list[str]) -> str:
    """All of them. Without the AND, notmuch takes two terms of one field for
    either: ``tag:inbox tag:unread`` is the whole inbox, and all unread mail."""
    out: list[str] = []
    for part in parts:
        if out and not _is_between(out[-1]) and not _is_between(part):
            out.append("AND")
        out.append(part)
    return " ".join(out)


def _is_between(part: str) -> bool:
    return part in ("OR", "AND") or bool(_BETWEEN_WORDS.fullmatch(part))


def _negated(term: str) -> str:
    """Everything but ``term``, and no more: to notmuch ``NOT a b`` is all
    that does not have both, which is nearly all mail."""
    return f"(NOT {term})"


def _strip_dangling(parts: list[str]) -> list[str]:
    """Drop boolean operators left without an operand (``a OR``, ``AND b``)."""
    ops = {"OR", "AND"}
    out: list[str] = []
    for p in parts:
        if p in ops and (not out or out[-1] in ops):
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


def translate_query(
    query: str, me: list[str] | None = None, find: FindAttached | None = None
) -> Translation:
    """Translate a Gmail-style query. ``me`` is the account's own addresses,
    ``find`` searches in attached documents."""
    if len(query) > MAX_QUERY_LENGTH:
        raise ValueError("Query too long")
    text = re.sub(r"[\r\n]+", " ", query).strip()
    if not text or text == "*":
        return Translation(query="*")
    toks = _tokenize(text)
    if any(t.kind == "word" and _BETWEEN_WORDS.fullmatch(t.text) for t in toks):
        find = None
    tr = _Translator(me or [], find)
    try:
        result = tr.run(toks)
    except _TooManyNamed:
        tr = _Translator(me or [])
        tr.out.too_common = True
        result = tr.run(_tokenize(text))
    if not result:
        tr.out.ignored += tr.signs
    tr.out.query = result or "*"
    return tr.out
