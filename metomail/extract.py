"""Reads the text in the documents attached to a message: a program of its own.

A document comes from a stranger, and what parses it is large (PDFium, zip,
XML). So every message is read in a process that has given up, before it looks
at the first byte, all that it does not need. A seccomp filter leaves it only
the system calls in ``_CALLS``: it can compute, and write its answer to a pipe
that is already open. It can open no file, make no connection, start no program
and send no signal. Memory and time have limits. Where that filter cannot be
had (not Linux, or neither x86-64 nor arm64), nothing is read at all.

``metomail.attachments`` starts this file with ``python -I``, so it imports
nothing of metomail. It says "ready" on a line, or why not. Then it gets the
path of one message per line, in hex, and answers each with a line "<bytes>
<how it ended>" and that many bytes: one JSON object per line for each
document, {"name", "state", "text", "cut"}. The process that read the message
wrote those bytes, so they are no more to be trusted than the message is.

Three processes, one inside the other: the program itself never holds any mail,
so that a message can learn nothing about the one before. For each message it
forks one that reads the file and passes the answer on, and that one forks the
one that gives everything up.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import email
import email.policy
import encodings
import importlib
import io
import json
import os
import pkgutil
import platform
import re
import resource
import select
import signal
import socket
import struct
import sys
import time
import unicodedata
import zipfile
from collections.abc import Callable, Iterator
from typing import Any, NoReturn
from xml.parsers import expat

if __name__ == "__main__":  # where metomail has pypdfium2 from: -I knows no "pip install --user"
    sys.path += sys.argv[1:]
try:
    import pypdfium2 as pdfium
except Exception:  # not installed, or it has no build for this computer
    pdfium = None

MAX_MESSAGE = 80 << 20  # bytes of a message file; what is larger is not read
MAX_TEXT = 2_000_000  # characters of one document
MAX_ANSWER = 24 << 20  # bytes of one answer
MAX_UNPACKED = 300 << 20  # bytes of one office document, unpacked
MAX_DOCUMENTS = 200  # in one message
MEMORY = 1 << 30
CPU_SECONDS = 60
SECONDS = 300  # by the clock; with the lowest priority, that can be much more

# What became of a document. "scanned": it has no text, only pictures of it.
# "toolong": it takes more time or memory than there is for it.
TEXT, SCANNED, LOCKED, OLD, TOOLONG, FAILED = (
    *("text", "scanned", "locked", "old", "toolong", "failed"),
)

# --- giving everything up -----------------------------------------------------

# The system calls that stay, by the number they have on each processor.
_CALLS = {
    "x86_64": (
        0xC000003E,
        {
            "read": 0,
            "write": 1,
            "close": 3,
            "lseek": 8,
            "mmap": 9,
            "mprotect": 10,
            "munmap": 11,
            "brk": 12,
            "rt_sigaction": 13,
            "rt_sigprocmask": 14,
            "rt_sigreturn": 15,
            "sched_yield": 24,
            "mremap": 25,
            "madvise": 28,
            "getpid": 39,
            "exit": 60,
            "gettimeofday": 96,
            "sigaltstack": 131,
            "gettid": 186,
            "futex": 202,
            "clock_gettime": 228,
            "exit_group": 231,
            "getrandom": 318,
        },
    ),
    "aarch64": (
        0xC00000B7,
        {
            "close": 57,
            "lseek": 62,
            "read": 63,
            "write": 64,
            "exit": 93,
            "exit_group": 94,
            "futex": 98,
            "clock_gettime": 113,
            "sched_yield": 124,
            "sigaltstack": 132,
            "rt_sigaction": 134,
            "rt_sigprocmask": 135,
            "rt_sigreturn": 139,
            "gettimeofday": 169,
            "getpid": 172,
            "gettid": 178,
            "brk": 214,
            "munmap": 215,
            "mremap": 216,
            "mmap": 222,
            "mprotect": 226,
            "madvise": 233,
            "getrandom": 278,
        },
    ),
}
_PR_SET_PDEATHSIG, _PR_SET_SECCOMP, _PR_SET_NO_NEW_PRIVS = 1, 22, 38
_KILL, _REFUSE, _ALLOW = 0x80000000, 0x00050000 | 1, 0x7FFF0000


class Unprotected(Exception):
    """This computer cannot hold the process that reads documents."""


def _program(arch: int, calls: list[int]) -> bytes:
    """The filter: another processor's calls kill, those in ``calls`` pass, the
    others are refused (EPERM)."""
    load, equal, answer = 0x20, 0x15, 0x06
    n = len(calls)
    lines = [(load, 0, 0, 4), (equal, 1, 0, arch), (answer, 0, 0, _KILL), (load, 0, 0, 0)]
    lines += [(equal, n - i, 0, call) for i, call in enumerate(calls)]
    lines += [(answer, 0, 0, _REFUSE), (answer, 0, 0, _ALLOW)]
    return b"".join(struct.pack("=HBBI", *line) for line in lines)


class _Filter(ctypes.Structure):
    _fields_ = (("length", ctypes.c_ushort), ("lines", ctypes.c_char_p))


def _prctl(*args: Any) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(*args) != 0:
        raise Unprotected(f"prctl({args[0]}): {os.strerror(ctypes.get_errno())}")


def give_up_everything(keep: int) -> None:
    """Of this process's open files only ``keep`` stays, and of the system
    calls only those that reading a document takes."""
    if sys.platform != "linux" or platform.machine() not in _CALLS:
        raise Unprotected(f"no filter for {sys.platform} on {platform.machine()}")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY, MEMORY))
    resource.setrlimit(resource.RLIMIT_CPU, (CPU_SECONDS, CPU_SECONDS + 1))
    os.closerange(0, keep)
    os.closerange(keep + 1, max(1024, keep + 1))
    arch, calls = _CALLS[platform.machine()]
    lines = _program(arch, sorted(calls.values()))
    filter_ = _Filter(len(lines) // 8, lines)
    as_long = ctypes.c_ulong
    _prctl(_PR_SET_NO_NEW_PRIVS, as_long(1), as_long(0), as_long(0), as_long(0))
    _prctl(_PR_SET_SECCOMP, as_long(2), ctypes.byref(filter_))


# --- documents ----------------------------------------------------------------


class _Enough(Exception):
    """MAX_TEXT is reached."""


class _Text:
    """The text of one document so far, in one spelling: "ﬁ" is "fi"."""

    def __init__(self) -> None:
        self.pieces: list[str] = []
        self.room = MAX_TEXT
        self.cut = False

    def add(self, piece: str) -> None:
        # Bit by bit: one character can become eighteen, and the time for
        # marks without a letter can grow with the square of their number.
        for i in range(0, len(piece), 4096):
            plain = unicodedata.normalize("NFKC", piece[i : i + 4096])
            self.pieces.append(plain[: self.room])
            self.room -= len(plain)
            if self.room <= 0:
                self.cut = True
                raise _Enough

    def whole(self) -> str:
        return "".join(self.pieces)


# A word that a line's end divides: PDFium puts one of these for the hyphen.
_DIVIDED = re.compile("[\x02\ufffe\u00ad]\\s*")


def read_pdf(data: bytes, text: _Text) -> str:
    if pdfium is None:
        return FAILED
    try:
        document = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        return LOCKED if "password" in str(exc).lower() else FAILED
    with contextlib.suppress(pdfium.PdfiumError):
        document.init_forms()
    unread = 0
    for number in range(len(document)):
        try:
            page = document[number]
            # What was typed into a form is not part of the page's own text.
            if pdfium.raw.FPDFPage_Flatten(page.raw, 0) == 1:
                page.close()
                page = document[number]
            words = page.get_textpage()
            piece = words.get_text_bounded()
            words.close()
            page.close()
        except pdfium.PdfiumError:
            unread += 1
            continue
        text.add(_DIVIDED.sub("", piece) + "\n")
    if any(piece.strip() for piece in text.pieces):
        return TEXT
    return FAILED if unread else SCANNED


# The files of an office document that have text in them.
_WITH_TEXT = re.compile(
    r"word/(document\d*|header\d*|footer\d*|footnotes|endnotes|comments)\.xml"
    r"|xl/(sharedStrings|comments\d*|worksheets/[^/]+)\.xml"
    r"|ppt/(slides|notesSlides|comments)/[^/]+\.xml"
    r"|content\.xml"  # OpenDocument
)
# Elements after which another word begins. One word can be in several runs, so
# between those there is nothing.
_WORD_ENDS = frozenset({"p", "h", "br", "cr", "tab", "line-break", "s", "si", "c", "tc"})


class _Markup:
    """Takes the text out of one XML file of an office document."""

    def __init__(self, text: _Text, everything: bool):
        self.text, self.everything = text, everything
        self.inside = False
        self.cell = ""
        self.parser = parser = expat.ParserCreate()
        parser.buffer_text = True
        parser.StartElementHandler = self._start
        parser.EndElementHandler = self._end
        parser.CharacterDataHandler = self._characters
        # Neither format allows a DTD, and only a DTD can define entities.
        parser.StartDoctypeDeclHandler = self._refuse

    @staticmethod
    def _refuse(*_: object) -> NoReturn:
        raise ValueError("a DTD in an office document")

    def _start(self, name: str, attributes: dict[str, str]) -> None:
        name = name.rpartition(":")[2]
        if name == "c":
            self.cell = attributes.get("t", "n")
        elif name == "t":
            self.inside = True
        elif name == "v":  # a cell's value; "s" is a number in sharedStrings.xml
            self.inside = self.cell not in ("s", "b", "e")

    def _end(self, name: str) -> None:
        name = name.rpartition(":")[2]
        if name in ("t", "v"):
            self.inside = False
        if name in _WORD_ENDS:
            self.text.add("\n")

    def _characters(self, data: str) -> None:
        if self.inside or self.everything:
            self.text.add(data)


def _locked(packed: zipfile.ZipFile) -> bool:
    """Whether it takes a password. OpenDocument says so in its list of files."""
    if any(e.flag_bits & 1 or e.filename == "encrypted-package" for e in packed.infolist()):
        return True
    with contextlib.suppress(KeyError), packed.open("META-INF/manifest.xml") as file:
        return b"encryption-data" in file.read(1 << 20)
    return False


def read_office(data: bytes, text: _Text) -> str:
    """Word, Excel and PowerPoint since 2007, and OpenDocument: XML in a zip."""
    left = MAX_UNPACKED
    with zipfile.ZipFile(io.BytesIO(data)) as packed:
        if _locked(packed):
            return LOCKED
        entries = [e for e in packed.infolist() if _WITH_TEXT.fullmatch(e.filename)]
        if not entries:
            return FAILED
        for entry in entries:
            markup = _Markup(text, everything=entry.filename == "content.xml")
            with packed.open(entry) as file:
                while chunk := file.read(1 << 16):
                    left -= len(chunk)
                    if left < 0:
                        text.cut = True
                        raise _Enough
                    markup.parser.Parse(chunk, False)
                markup.parser.Parse(b"", True)
    return TEXT if any(piece.strip() for piece in text.pieces) else SCANNED


_OLE = b"\xd0\xcf\x11\xe0"


def read_document(data: bytes) -> tuple[str, str, bool]:
    """(state, text, whether it goes on) of a document, by what is in it: its
    name and type are only what the sender says."""
    text = _Text()
    try:
        if b"%PDF-" in data[:1024]:
            state = read_pdf(data, text)
        elif data.startswith(b"PK\x03\x04"):
            state = read_office(data, text)
        elif data.startswith(_OLE):  # also what a new one with a password is in
            state = LOCKED if "EncryptedPackage".encode("utf-16-le") in data else OLD
        else:
            state = FAILED
    except Exception as exc:
        # Too long, cut off or odd: what came before that is good.
        some = any(piece.strip() for piece in text.pieces)
        state = TEXT if some else TOOLONG if isinstance(exc, MemoryError) else FAILED
    whole = text.whole().replace("\x00", "") if state == TEXT else ""
    return state, whole, text.cut and state == TEXT


# --- messages -----------------------------------------------------------------

_ENDINGS = (
    *(".pdf", ".docx", ".docm", ".dotx", ".xlsx", ".xlsm", ".xltx", ".pptx", ".pptm", ".ppsx"),
    *(".odt", ".ods", ".odp", ".ott", ".ots", ".otp"),
    *(".doc", ".dot", ".xls", ".xlt", ".ppt", ".pps"),
)
# Types of the old formats, which many programs also give to other files.
_OLD_TYPES = frozenset(
    {"application/msword", "application/vnd.ms-excel", "application/vnd.ms-powerpoint"}
)


def _leaves(message: Any) -> Iterator[Any]:
    """Every part that has no parts, also of attached emails. Not recursive:
    a sender decides how deep they are nested."""
    stack = [message]
    while stack:
        part = stack.pop()
        inner = part.get_payload() if part.is_multipart() else None
        if isinstance(inner, list):
            stack.extend(reversed(inner))
        else:
            yield part


def documents(raw: bytes) -> Iterator[dict[str, Any]]:
    message = email.message_from_bytes(raw, policy=email.policy.default)
    found = 0
    for part in _leaves(message):
        try:
            name, kind = str(part.get_filename() or ""), part.get_content_type().lower()
        except Exception:  # a header that cannot be read
            name, kind = "", ""
        office = "openxmlformats" in kind or "opendocument" in kind or "macroenabled" in kind
        sure = office or kind.endswith("pdf") or name.lower().endswith(_ENDINGS)
        if not (sure or kind in _OLD_TYPES):
            continue
        data = part.get_payload(decode=True)
        data = data if isinstance(data, bytes) else b""
        if not sure and not data.startswith((b"PK\x03\x04", _OLE)):
            continue
        found += 1
        if found > MAX_DOCUMENTS:
            return
        state, text, cut = read_document(data)
        name = unicodedata.normalize("NFKC", name[:1000])
        yield {"name": name, "state": state, "text": text, "cut": cut}


def _read_message(raw: bytes, answer: int) -> None:
    for document in documents(raw):
        said = json.dumps(document, ensure_ascii=False).encode("utf-8", "replace")
        line = memoryview(said + b"\n")
        while line:
            line = line[os.write(answer, line) :]


# --- the program --------------------------------------------------------------


def apart(work: Callable[[int], None]) -> tuple[str, bytes]:
    """Run ``work`` in a process that has given up everything, with the end of
    a pipe to write to. Returns how it ended, and what it wrote: "ok"; "died",
    of itself; "long", it used up what it may have; and, which another time can
    be otherwise, "slow", or "killed" as when the computer has no memory left."""
    answers, answer = os.pipe()
    parent = os.getpid()
    child = os.fork()
    if child == 0:
        status = 1
        try:
            os.close(answers)
            _prctl(_PR_SET_PDEATHSIG, ctypes.c_ulong(signal.SIGKILL))
            if os.getppid() == parent:
                work(answer)
                status = 0
        finally:
            os._exit(status)
    os.close(answer)
    took: list[bytes] = []
    size, how, until = 0, "", time.monotonic() + SECONDS
    while not how:
        ready, _, _ = select.select([answers], [], [], max(0, until - time.monotonic()))
        if not ready:
            how = "slow"
        elif not (piece := os.read(answers, 1 << 16)):
            break
        elif (size := size + len(piece)) > MAX_ANSWER:
            how = "long"
        else:
            took.append(piece)
    os.close(answers)
    until = min(until, time.monotonic() + 5)
    ended, status = os.waitpid(child, os.WNOHANG)
    while not ended:  # it has closed its end of the pipe, and may still not go
        if how or time.monotonic() > until:
            how = how or "slow"
            os.kill(child, signal.SIGKILL)
            ended, status = os.waitpid(child, 0)
        else:
            time.sleep(0.002)
            ended, status = os.waitpid(child, os.WNOHANG)
    if not how and os.WIFSIGNALED(status):
        ends = {int(signal.SIGXCPU): "long", int(signal.SIGKILL): "killed"}
        how = ends.get(os.WTERMSIG(status), "")
    return how or ("ok" if status == 0 else "died"), b"".join(took)


_ANOTHER_TIME = ("slow", "killed")

_PDF = b"""%PDF-1.4
1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj
2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj
3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 99 99]/Contents 4 0 R
/Resources<</Font<</F<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>>>>>>>endobj
4 0 obj<</Length 33>>stream
BT /F 9 Tf 9 9 Td (sample) Tj ET
endstream endobj
trailer<</Root 1 0 R>>
"""
_MAIL = """Subject: =?iso-8859-9?Q?=FE?=
Content-Type: multipart/mixed; boundary="b"

--b
Content-Type: application/pdf
Content-Disposition: attachment; filename*=utf-8''%C5%9F.pdf
Content-Transfer-Encoding: base64

{pdf}
--b
Content-Type: application/octet-stream; name="=?iso-8859-9?Q?=FE.docx?="
Content-Transfer-Encoding: base64

{docx}
--b--
"""


def _sample() -> bytes:
    """A message with a document of each sort."""
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr("word/document.xml", "<d><p><t>sample</t></p></d>")
    files = {"pdf": _PDF, "docx": packed.getvalue()}
    coded = {kind: base64.b64encode(data).decode() for kind, data in files.items()}
    return _MAIL.format(**coded).encode()


def _reads(found: list[dict[str, Any]]) -> bool:
    got = [(d["name"], d["state"], d["text"].strip()) for d in found]
    return got == [("ş.pdf", TEXT, "sample"), ("ş.docx", TEXT, "sample")]


def _protected(answer: int) -> None:
    """What must not work once everything is given up."""
    give_up_everything(answer)
    for attempt in (
        lambda: os.open("/", os.O_RDONLY),
        lambda: os.pipe(),
        lambda: os.fork(),
        lambda: socket.socket(),
        lambda: os.kill(os.getpid(), 0),
    ):
        try:
            attempt()
        except PermissionError:
            continue
        os.write(answer, b"no")
        return
    os.write(answer, b"yes")


def check() -> str:
    """ "" when documents can be read here, or why not."""
    if pdfium is None:
        return "pypdfium2 is not installed"
    if sys.platform != "linux" or platform.machine() not in _CALLS:
        return f"it cannot be made safe on {sys.platform} {platform.machine()}"
    how, said = apart(_protected)
    if how in _ANOTHER_TIME:
        raise SystemExit(1)
    if (how, said) != ("ok", b"yes"):
        return "the system does not let it be made safe"
    # Python loads some of itself only when it is used, and the process that
    # reads can load nothing any more. So use all of it once here, and then see
    # that it is enough there.
    sample = _sample()
    if not _reads(list(documents(sample))):
        return "a sample is not read correctly"
    how, said = _read_apart(sample)
    if how in _ANOTHER_TIME:
        raise SystemExit(1)
    if how != "ok" or not _reads([json.loads(line) for line in said.splitlines()]):
        return "a sample is not read correctly by the process that is made safe"
    return ""


def _read_apart(raw: bytes) -> tuple[str, bytes]:
    def work(answer: int) -> None:
        give_up_everything(answer)
        _read_message(raw, answer)

    return apart(work)


def _answer(path: bytes) -> tuple[str, bytes]:
    try:
        with open(path, "rb") as file:
            raw = file.read(MAX_MESSAGE + 1)
    except OSError:
        return "gone", b""
    if len(raw) > MAX_MESSAGE:
        return "large", b""
    return _read_apart(raw)


def main() -> None:
    os.nice(19)
    with contextlib.suppress(OSError), open("/proc/self/oom_score_adj", "w") as file:
        file.write("1000")  # when memory runs out, this goes first, and not metomail
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # metomail ends it, by closing its stdin
    # A codec is a module, and nothing can be opened later on.
    for module in pkgutil.iter_modules(encodings.__path__):
        try:
            importlib.import_module(f"encodings.{module.name}")
        except Exception:  # noqa: S112  (Windows' own are not for here)
            continue
    out = sys.stdout.buffer
    why = check()
    out.write(f"{why or 'ready'}\n".encode())
    out.flush()
    if why:
        return
    me = os.getpid()
    for line in sys.stdin.buffer:
        reading = os.fork()
        if reading == 0:
            status = 1
            try:
                _prctl(_PR_SET_PDEATHSIG, ctypes.c_ulong(signal.SIGKILL))
                if os.getppid() == me:
                    how, said = _answer(bytes.fromhex(line.decode("ascii").strip()))
                    out.write(f"{len(said)} {how}\n".encode() + said)
                    out.flush()
                    status = 0
            finally:
                os._exit(status)
        if os.waitpid(reading, 0)[1] != 0:
            return  # the answer may be half there: metomail begins anew


if __name__ == "__main__":
    main()
