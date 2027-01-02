"""Small documents of each kind, made by hand, and messages that carry them."""

from __future__ import annotations

import io
import zipfile
from email.message import EmailMessage
from pathlib import Path
from xml.sax.saxutils import escape

# Letters the PDF font's own encoding does not have, by their glyph names.
_GLYPHS = {
    "ğ": "gbreve",
    "Ğ": "Gbreve",
    "ı": "dotlessi",
    "İ": "Idotaccent",
    "ş": "scedilla",
    "Ş": "Scedilla",
}


def pdf(*pages: str, extra: bytes = b"") -> bytes:
    """A PDF with a line of text for each line of each page. ``extra`` goes
    into its trailer."""
    codes = {letter: 128 + i for i, letter in enumerate(_GLYPHS)}
    names = " ".join(f"/{name}" for name in _GLYPHS.values())
    font = (
        "<</Type/Font/Subtype/Type1/BaseFont/Helvetica/Encoding"
        f"<</Type/Encoding/BaseEncoding/WinAnsiEncoding/Differences[128 {names}]>>>>"
    )
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        f"<</Type/Pages/Kids[{kids}]/Count {len(pages)}>>".encode(),
        font.encode(),
    ]
    for i, page in enumerate(pages):
        lines = b""
        for line in page.split("\n") if page else ():
            shown = b"".join(bytes([codes[c]]) if c in codes else c.encode("cp1252") for c in line)
            for special in (b"\\", b"(", b")"):
                shown = shown.replace(special, b"\\" + special)
            lines += b"(" + shown + b") Tj T* "
        content = b"BT /F 12 Tf 14 TL 40 780 Td " + lines + b"ET"
        objects += [
            f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents {5 + 2 * i} 0 R"
            "/Resources<</Font<</F 3 0 R>>>>>>".encode(),
            b"<</Length %d>>stream\n%s\nendstream" % (len(content), content),
        ]
    out, at = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        at.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    table = b"".join(b"%010d 00000 n \n" % offset for offset in at)
    return out + (
        b"xref\n0 %d\n0000000000 65535 f \n%strailer\n<</Size %d/Root 1 0 R%s>>\n"
        b"startxref\n%d\n%%%%EOF\n"
    ) % (len(at) + 1, table, len(at) + 1, extra, len(out))


def locked_pdf(text: str) -> bytes:
    """One that asks for a password."""
    lock = b"/Encrypt<</Filter/Standard/V 1/R 2/P -4/O<%s>/U<%s>>>/ID[<00><00>]" % (
        b"11" * 32,
        b"22" * 32,
    )
    return pdf(text, extra=lock)


def form_pdf(label: str, typed: str) -> bytes:
    """A form: ``label`` on the page, and ``typed`` filled into its field."""
    plain = pdf(label)
    field = (
        f"<</Type/Annot/Subtype/Widget/FT/Tx/T(f)/V({typed})/DA(/F 12 Tf 0 g)/F 4"
        "/Rect[40 600 400 620]/P 4 0 R>>"
    )
    plain = plain.replace(
        b"<</Type/Catalog", b"<</AcroForm<</Fields[6 0 R]/DR<</Font<</F 3 0 R>>>>>>/Type/Catalog"
    ).replace(b"<</Type/Page/", b"<</Annots[6 0 R]/Type/Page/")
    body = plain[: plain.rindex(b"xref\n0 ")]
    at = [body.index(b"%d 0 obj" % n) for n in range(1, 6)]
    out = body + b"6 0 obj\n" + field.encode() + b"\nendobj\n"
    table = b"".join(b"%010d 00000 n \n" % offset for offset in (*at, len(body)))
    return (
        out
        + b"xref\n0 7\n0000000000 65535 f \n%strailer\n<</Size 7/Root 1 0 R>>\n" % table
        + (b"startxref\n%d\n%%%%EOF\n" % len(out))
    )


def zipped(files: dict[str, str | bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as packed:
        for name, content in files.items():
            packed.writestr(name, content)
    return out.getvalue()


_W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_X = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
_A = 'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"'


def docx(*paragraphs: str) -> bytes:
    """A Word document; every word is in two runs, as Word often has them."""
    body = ""
    for paragraph in paragraphs:
        half = len(paragraph) // 2
        runs = (paragraph[:half], paragraph[half:])
        body += "<w:p><w:pPr/>"
        body += "".join(f"<w:r><w:t xml:space='preserve'>{escape(r)}</w:t></w:r>" for r in runs)
        body += "</w:p>"
    return zipped(
        {
            "[Content_Types].xml": "<Types/>",
            "word/document.xml": f"<w:document {_W}><w:body>{body}</w:body></w:document>",
        }
    )


def xlsx(rows: list[list[str | float]]) -> bytes:
    """A spreadsheet: text in the shared strings, numbers in the cells."""
    shared: list[str] = []
    sheet = ""
    for row in rows:
        sheet += "<row>"
        for value in row:
            if isinstance(value, str):
                sheet += f'<c t="s"><v>{len(shared)}</v></c>'
                shared.append(value)
            else:
                sheet += f"<c><v>{value}</v></c>"
        sheet += "</row>"
    strings = "".join(f"<si><t>{escape(s)}</t></si>" for s in shared)
    return zipped(
        {
            "xl/workbook.xml": f"<workbook {_X}/>",
            "xl/sharedStrings.xml": f"<sst {_X}>{strings}</sst>",
            "xl/worksheets/sheet1.xml": (
                f"<worksheet {_X}><sheetData>{sheet}</sheetData></worksheet>"
            ),
        }
    )


def pptx(*slides: str) -> bytes:
    return zipped(
        {
            f"ppt/slides/slide{i}.xml": f"<sld {_A}><a:p><a:r><a:t>{escape(s)}</a:t></a:r></a:p></sld>"
            for i, s in enumerate(slides, 1)
        }
    )


def odt(*paragraphs: str) -> bytes:
    ns = (
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"'
    )
    body = "".join(f"<text:p>{escape(p)}</text:p>" for p in paragraphs)
    return zipped(
        {
            "mimetype": "application/vnd.oasis.opendocument.text",
            "content.xml": f"<office:document-content {ns}>{body}</office:document-content>",
        }
    )


TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".odt": "application/vnd.oasis.opendocument.text",
}


def message(
    mid: str,
    files: dict[str, bytes],
    subject: str = "Hello",
    body: str = "See the file.",
    **headers: str,
) -> EmailMessage:
    mail = EmailMessage()
    mail["Message-ID"] = f"<{mid}>"
    mail["From"] = headers.get("sender", "Ada <ada@example.org>")
    mail["To"] = "me@example.org"
    mail["Subject"] = subject
    mail["Date"] = headers.get("date", "Fri, 01 Jan 2027 10:00:00 +0000")
    mail.set_content(body)
    for name, data in files.items():
        kind = headers.get("type") or TYPES.get(Path(name).suffix, "application/octet-stream")
        mail.add_attachment(
            data, maintype=kind.split("/")[0], subtype=kind.split("/")[1], filename=name
        )
    return mail
