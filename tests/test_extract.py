"""Reading documents, in the process that can do nothing else."""

from __future__ import annotations

import base64
import io
import json
import os
import platform
import subprocess
import sys
import time
import zipfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from metomail.attachments import Document, _Program, parse_answer
from tests import documents as made

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or platform.machine() not in ("x86_64", "aarch64"),
    reason="documents are read on Linux, on x86-64 and arm64",
)
PROGRAM = Path(__file__).parents[1] / "metomail" / "extract.py"

Read = Callable[[bytes], list[Document]]


@pytest.fixture(scope="module")
def program() -> Iterator[_Program]:
    running = _Program()
    running.wait_ready()
    yield running
    running.close()


@pytest.fixture
def read(program: _Program, tmp_path: Path) -> Read:
    def reading(raw: bytes) -> list[Document]:
        file = tmp_path / "message"
        file.write_bytes(raw)
        return parse_answer(*program.read(file))

    return reading


def _one(read: Read, name: str, data: bytes, **headers: str) -> Document:
    (document,) = read(made.message("a@x", {name: data}, **headers).as_bytes())
    return document


TURKISH = "Elektrik faturası: İĞDIR ŞUBESİ, müşteri no 4711-22"


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("fatura.pdf", made.pdf("one", TURKISH)),
        ("fatura.docx", made.docx("one", TURKISH)),
        ("fatura.xlsx", made.xlsx([["one", 1], [TURKISH, 2]])),
        ("fatura.pptx", made.pptx("one", TURKISH)),
        ("fatura.odt", made.odt("one", TURKISH)),
    ],
)
def test_reads_each_kind(read: Read, name: str, data: bytes) -> None:
    got = _one(read, name, data)
    assert (got.name, got.state, got.cut) == (name, "text", False)
    assert TURKISH in got.text
    assert "one" in got.text.split()
    # Called something general, by its name; and by its type, whatever its name.
    assert _one(read, name, data, type="application/octet-stream").text == got.text
    (unnamed,) = read(
        made.message("a@x", {name: data}).as_bytes().replace(f'filename="{name}"'.encode(), b"")
    )
    assert (unnamed.name, unnamed.text) == ("", got.text)


def test_cells_are_words_of_their_own(read: Read) -> None:
    got = _one(read, "a.xlsx", made.xlsx([["Total", 1250.5, "paid", 20270102]]))
    assert sorted(got.text.split()) == ["1250.5", "20270102", "Total", "paid"]


def test_says_why_there_is_no_text(read: Read) -> None:
    assert _one(read, "scan.pdf", made.pdf("", "")).state == "scanned"
    assert _one(read, "a.pdf", made.locked_pdf("secret")).state == "locked"
    ole = b"\xd0\xcf\x11\xe0" + b"\0" * 600
    assert _one(read, "a.docx", ole + "EncryptedPackage".encode("utf-16-le")).state == "locked"
    assert _one(read, "a.doc", ole).state == "old"
    kept = (
        '<manifest><file-entry full-path="content.xml"><encryption-data/></file-entry></manifest>'
    )
    for odf in (
        {"META-INF/manifest.xml": kept, "content.xml": b"\x8f\x01"},
        {"encrypted-package": "x"},
    ):
        assert _one(read, "a.odt", made.zipped(odf)).state == "locked"
    assert _one(read, "a.pdf", b"%PDF-1.4\nrubbish").state == "failed"
    assert _one(read, "a.pdf", b"").state == "failed"
    assert _one(read, "a.docx", made.zipped({"word/styles.xml": "<a/>"})).state == "failed"


def test_reads_what_was_filled_into_a_form(read: Read) -> None:
    got = _one(read, "form.pdf", made.form_pdf("Applicant", "Hopper"))
    assert got.text.split() == ["Applicant", "Hopper"]


def test_a_spreadsheet_type_is_often_wrong(read: Read) -> None:
    """Excel's old type is what many programs send a CSV file as."""
    excel = "application/vnd.ms-excel"
    csv = made.message("a@x", {"list": b"a;b\n"}, type=excel).as_bytes()
    assert read(csv) == []
    assert _one(read, "list", made.xlsx([["cell"]]), type=excel).text.split() == ["cell"]
    assert _one(read, "list", b"\xd0\xcf\x11\xe0" + b"\0" * 600, type=excel).state == "old"


def test_letters_are_in_one_spelling(read: Read) -> None:
    assert _one(read, "a.docx", made.docx("ﬁnance №５")).text.split() == ["finance", "No5"]


def test_what_came_before_damage_is_kept(read: Read) -> None:
    half = made.zipped({"word/document.xml": "<d><p><t>before</t></p><p><t>after</t></p><p></d>"})
    got = _one(read, "a.docx", half)
    assert (got.state, got.text.split()) == ("text", ["before", "after"])


def test_finds_documents_wherever_they_are(read: Read) -> None:
    inner = made.message("i@x", {"inner.pdf": made.pdf("deep")})
    outer = made.message("o@x", {"outer.docx": made.docx("shallow"), "photo.jpg": b"\xff\xd8"})
    outer.add_attachment(inner)
    assert [(d.name, d.text.strip()) for d in read(outer.as_bytes())] == [
        ("outer.docx", "shallow"),
        ("inner.pdf", "deep"),
    ]


def test_reads_names_in_old_encodings(read: Read) -> None:
    raw = made.message("a@x", {"NAME.pdf": made.pdf("x")}).as_bytes()
    word = base64.b64encode("Şubat ödemesi.pdf".encode("cp1254"))
    for name in (b'"=?windows-1254?B?' + word + b'?="', b"=?x-unknown?B?" + word + b"?="):
        (got,) = read(raw.replace(b'"NAME.pdf"', name))
        assert got.text.strip() == "x"
    (got,) = read(raw.replace(b'"NAME.pdf"', b'"=?windows-1254?B?' + word + b'?="'))
    assert got.name == "Şubat ödemesi.pdf"


# --- a sender who means harm ----------------------------------------------------


def _bomb() -> bytes:
    """Unpacks to 400 MB, and is 400 KB."""
    out = io.BytesIO()
    with (
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as packed,
        packed.open("word/document.xml", "w") as file,
    ):
        file.write(b"<d><t>")
        for _ in range(400):
            file.write(b" " * (1 << 20))
    return out.getvalue()


def _laughs() -> bytes:
    entities = "".join(f'<!ENTITY l{i} "{f"&l{i - 1};" * 10 if i else "ha"}">' for i in range(12))
    return made.zipped({"word/document.xml": f"<!DOCTYPE d [{entities}]><d><t>&l11;</t></d>"})


def _nested(levels: int) -> bytes:
    begin = b"".join(
        b'Content-Type: multipart/mixed; boundary="b%d"\r\n\r\n--b%d\r\n' % (i, i)
        for i in range(levels)
    )
    return b"Message-ID: <n@x>\r\n" + begin + b"\r\nend\r\n"


def _endless() -> bytes:
    return made.pdf("x").replace(b"/Kids[4 0 R]", b"/Kids[2 0 R]")


def _with(name: str, data: bytes) -> bytes:
    return made.message("a@x", {name: data}).as_bytes()


HARMFUL: dict[str, Callable[[], bytes]] = {
    "zip bomb": lambda: _with("bomb.docx", _bomb()),
    "entities": lambda: _with("laughs.docx", _laughs()),
    "nesting": lambda: _nested(3000),
    "endless pages": lambda: _with("loop.pdf", _endless()),
    "comments": lambda: b"Content-Type: application/pdf; " + b"(" * 200_000 + b"\r\n\r\n",
}


@pytest.mark.parametrize("harm", HARMFUL)
def test_harm_ends_with_the_message(read: Read, harm: str) -> None:
    raw, began = HARMFUL[harm](), time.monotonic()
    got = read(raw)
    assert time.monotonic() - began < 60
    assert all(d.state in ("failed", "scanned", "text") and len(d.text) < 100 for d in got)
    # and the next message is read as if nothing had been
    assert _one(read, "a.pdf", made.pdf("fine")).text.strip() == "fine"


def test_there_is_an_end_to_what_one_message_gives(read: Read) -> None:
    long = _one(read, "a.docx", made.docx("word " * 500_000))
    assert (long.state, long.cut, len(long.text)) == ("text", True, 2_000_000)
    many = made.message("a@x", {f"{i}.pdf": b"%PDF-" for i in range(300)})
    assert len(read(many.as_bytes())) == 200
    # One letter that is eighteen once it is spelled out.
    salute = _one(read, "a.docx", made.docx("\ufdfa" * 1_000_000))
    assert (salute.state, salute.cut, len(salute.text)) == ("text", True, 2_000_000)


def test_other_letters_do_not_take_more_room(read: Read) -> None:
    """Each was written as six bytes, and the fifth long document in Russian was lost."""
    word = "\u0441\u043b\u043e\u0432\u043e "
    files = {f"{i}.docx": made.docx(word * 200_000, f"end{i}") for i in range(5)}
    found = read(made.message("a@x", files).as_bytes())
    assert [d.text.split()[-1] for d in found] == [f"end{i}" for i in range(5)]


def test_what_is_too_large_is_not_read(program: _Program, tmp_path: Path) -> None:
    file = tmp_path / "large"
    with file.open("wb") as out:
        out.truncate((80 << 20) + 1)
    assert program.read(file) == ("large", b"")
    assert parse_answer("large", b"") == [Document("", "toolong")]


def test_a_process_that_dies_costs_one_message(program: _Program, tmp_path: Path) -> None:
    """As a hostile document could make it: the answer says so, and is framed
    by the program and not by the process that had the document."""
    assert parse_answer(
        "died", b'{"name":"a.pdf","state":"text","text":"x","cut":false}\n{"na'
    ) == [
        Document("a.pdf", "text", "x"),
        Document("", "failed"),
    ]
    assert program.read(tmp_path / "gone") == ("gone", b"")


@pytest.mark.parametrize(
    "said",
    [
        b"[]\n",
        b'{"name": 1, "state": "text", "text": "", "cut": false}\n',
        b'{"name": "a", "state": ["text"], "text": "", "cut": false}\n',
        b'{"name": "a", "state": "owned", "text": "", "cut": false}\n',
        b'{"name": "a"}\n',
        b"[" * 100_000 + b"\n",
        b"\xff\xfe\n",
    ],
)
def test_an_answer_is_not_believed(said: bytes) -> None:
    assert parse_answer("ok", said) == []


def test_an_answer_has_the_limits_of_a_message() -> None:
    def said(name: str, text: str) -> bytes:
        return (
            json.dumps({"name": name, "state": "text", "text": text, "cut": False}).encode() + b"\n"
        )

    (long,) = parse_answer("ok", said("n" * 5000, "t" * 3_000_000))
    assert (len(long.name), len(long.text)) == (1000, 2_000_000)
    assert len(parse_answer("ok", said("n", "t") * 300)) == 200


_TRY = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("extract", sys.argv[1])
extract = importlib.util.module_from_spec(spec); spec.loader.exec_module(extract)
if sys.argv[2] == "open":
    extract.give_up_everything = lambda keep: None
if sys.argv[2] in ("open", "closed"):
    print(repr(extract.check()))
    raise SystemExit
import os, resource, signal, time
extract.SECONDS, extract.CPU_SECONDS = 60 if sys.argv[2] == "busy" else 2, 1
def work(answer):
    if sys.argv[2] == "busy":
        extract.give_up_everything(answer)
        while True: pass
    if sys.argv[2] == "silent":  # closes its end, and stays
        os.close(answer); time.sleep(60)
    if sys.argv[2] == "waits":
        time.sleep(60)
    os.kill(os.getpid(), getattr(signal, sys.argv[2]))
print(extract.apart(work))
"""


def _check(how: str) -> str:
    done = subprocess.run(
        [sys.executable, "-I", "-c", _TRY, str(PROGRAM), how], capture_output=True, text=True
    )
    return done.stdout.strip() or done.stderr


def test_the_process_can_do_nothing_else() -> None:
    assert _check("closed") == "''"
    # and the check would see it if it could
    assert _check("open") == "'the system does not let it be made safe'"


@pytest.mark.parametrize(
    ("how", "end"),
    [
        ("busy", "long"),  # more of the processor than it may have
        ("silent", "slow"),
        ("waits", "slow"),
        ("SIGKILL", "killed"),  # by the system, for want of memory
        ("SIGSEGV", "died"),
    ],
)
def test_reading_has_an_end(how: str, end: str) -> None:
    began = time.monotonic()
    assert _check(how) == f"('{end}', b'')"
    assert time.monotonic() - began < 50


def test_a_message_learns_nothing_of_the_one_before(program: _Program, tmp_path: Path) -> None:
    """What the next one is read by has never had it in its memory."""
    file = tmp_path / "message"
    file.write_bytes(_with("a.docx", made.docx("a secret of ours " * 20)))
    assert b"a secret of ours" in program.read(file)[1]
    pid = program._proc.pid
    found = b""
    with open(f"/proc/{pid}/maps") as maps, open(f"/proc/{pid}/mem", "rb") as memory:
        for line in maps:
            if " rw" in line and "[v" not in line:
                begin, end = (int(x, 16) for x in line.split()[0].split("-"))
                memory.seek(begin)
                found += memory.read(end - begin)
    assert b"word/document.xml" in found  # one can look there
    assert b"a secret of" not in found


def test_has_pypdfium2_from_where_metomail_has_it() -> None:
    """After "pip install --user" it is where a program without the user's own
    settings does not look."""
    import pypdfium2

    def says(*where: str) -> str:
        bare = [sys.executable, "-I", "-S", str(PROGRAM), *where]
        return subprocess.run(bare, stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout

    assert says() == "pypdfium2 is not installed\n"
    assert says(str(Path(pypdfium2.__file__).parents[1])) == "ready\n"


def test_runs_last_and_ends_with_metomail(tmp_path: Path) -> None:
    running = _Program()
    running.wait_ready()
    pid = running._proc.pid
    assert os.getpriority(os.PRIO_PROCESS, pid) == 19
    assert Path(f"/proc/{pid}/oom_score_adj").read_text().strip() == "1000"
    assert b"METOMAIL" not in Path(f"/proc/{pid}/environ").read_bytes()
    running._in.close()  # as when metomail is killed
    assert running._proc.wait(timeout=10) == 0
