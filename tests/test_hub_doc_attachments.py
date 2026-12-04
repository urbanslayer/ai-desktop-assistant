"""Round WC4 (docs/WEBCHAT.md "WC4: document attachments"): hub/doc_extract.py
per format on fixtures BUILT HERE (zipfile + XML strings, openpyxl writer,
hand-made PDF bytes) plus committed tiny OLE files (tests/fixtures/docs/:
tiny.xls made once with xlwt — xlrd cannot write; deck.ppt and note.doc
saved by LibreOffice); the native .ppt record reader (also on hand-built
[MS-PPT] streams); the safety refusals; the antiword path with a fake
runner; and the upload -> turn -> download routes through
the real app with the probe's fake LLM.
"""
from __future__ import annotations

import importlib.util
import io
import json
import shutil
import subprocess
import time
import zipfile
from datetime import date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub import attachments as A
from hub import doc_extract as D
from hub.server import create_app

REPO = Path(__file__).resolve().parents[1]
FIX = REPO / "tests" / "fixtures" / "docs"

_spec = importlib.util.spec_from_file_location(
    "webchat_probe_wc4", REPO / "scripts" / "webchat_cross_system_probe.py")
assert _spec and _spec.loader
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)
FakeLLM, message_text = probe.FakeLLM, probe.message_text


# ── fixture builders ───────────────────────────────────────────────────────

def zip_of(members: dict, stored_first: str | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        if stored_first:
            zf.writestr(zipfile.ZipInfo(stored_first), members.pop(stored_first),
                        compress_type=zipfile.ZIP_STORED)
        for name, body in members.items():
            zf.writestr(name, body)
    return buf.getvalue()


W_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def make_docx(body_xml: str | None = None, ext_doc: str = "") -> bytes:
    body_xml = body_xml or (
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Kiwi report</w:t></w:r></w:p>'
        '<w:p><w:r><w:t xml:space="preserve">Kiwis like </w:t></w:r><w:r><w:t>mangos.</w:t></w:r></w:p>'
        '<w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>Numbers</w:t></w:r></w:p>'
        '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Fruit</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>Count</w:t></w:r></w:p></w:tc></w:tr>'
        '<w:tr><w:tc><w:p><w:r><w:t>Mango | ripe</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>7</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
        '<w:p><w:r><w:t>After the table.</w:t></w:r></w:p>')
    doc = (f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>{ext_doc}'
           f'<w:document {W_NS}><w:body>{body_xml}<w:sectPr/></w:body></w:document>')
    return zip_of({
        "[Content_Types].xml": '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        "word/document.xml": doc,
    })


def make_xlsx(rows=None, sheets=1) -> bytes:
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Budget"
    for r in rows or [["Item", "Cost", "Due"],
                      ["Kiwi feed", 12.5, date(2026, 12, 4)],
                      ["Mango", 3, datetime(2027, 1, 15, 9, 30)],
                      ["Pipe | name", None, True]]:
        ws.append(r)
    ws.cell(row=40, column=30, value=None)   # touched but empty: trimmed
    for i in range(1, sheets):
        wb.create_sheet(f"S{i}").append([f"sheet {i}"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


ODF_NS = ('xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
          'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
          'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
          'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
          'xmlns:presentation="urn:oasis:names:tc:opendocument:xmlns:presentation:1.0"')


def make_odf(kind: str, body: str) -> bytes:
    mt = {"odt": "text", "ods": "spreadsheet", "odp": "presentation"}[kind]
    content = (f'<?xml version="1.0" encoding="UTF-8"?><office:document-content {ODF_NS}>'
               f'<office:body>{body}</office:body></office:document-content>')
    return zip_of({"mimetype": f"application/vnd.oasis.opendocument.{mt}",
                   "content.xml": content}, stored_first="mimetype")


ODT_BODY = ('<office:text><text:h text:outline-level="1">Trip plan</text:h>'
            '<text:p>Pack<text:s text:c="2"/>snacks<text:tab/>now.</text:p>'
            '<text:list><text:list-item><text:p>first</text:p></text:list-item>'
            '<text:list-item><text:p>second</text:p></text:list-item></text:list>'
            '<table:table table:name="T"><table:table-row>'
            '<table:table-cell><text:p>A</text:p></table:table-cell>'
            '<table:table-cell><text:p>B</text:p></table:table-cell></table:table-row>'
            '<table:table-row><table:table-cell><text:p>1</text:p></table:table-cell>'
            '<table:table-cell><text:p>2</text:p></table:table-cell></table:table-row>'
            '</table:table></office:text>')

ODS_BODY = ('<office:spreadsheet><table:table table:name="Plants">'
            '<table:table-row><table:table-cell><text:p>Name</text:p></table:table-cell>'
            '<table:table-cell table:number-columns-repeated="2"/>'
            '<table:table-cell><text:p>Height</text:p></table:table-cell>'
            '<table:table-cell table:number-columns-repeated="16380"/></table:table-row>'
            '<table:table-row table:number-rows-repeated="2"><table:table-cell>'
            '<text:p>Fern</text:p></table:table-cell></table:table-row>'
            '<table:table-row table:number-rows-repeated="1048000">'
            '<table:table-cell table:number-columns-repeated="16384"/></table:table-row>'
            '</table:table></office:spreadsheet>')

ODP_BODY = ('<office:presentation><draw:page draw:name="p1"><draw:frame><draw:text-box>'
            '<text:p>Welcome slide</text:p></draw:text-box></draw:frame>'
            '<presentation:notes><draw:frame><draw:text-box><text:p>say hi</text:p>'
            '</draw:text-box></draw:frame></presentation:notes></draw:page>'
            '<draw:page draw:name="p2"><draw:frame><draw:text-box><text:p>Second</text:p>'
            '</draw:text-box></draw:frame></draw:page></office:presentation>')

P_NS = ('xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
        'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"')
REL_NS = 'xmlns="http://schemas.openxmlformats.org/package/2006/relationships"'


def _slide(text: str) -> str:
    return (f'<p:sld {P_NS}><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>{text}</a:t>'
            '</a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>')


def make_pptx() -> bytes:
    return zip_of({
        "[Content_Types].xml": "<Types/>",
        # slide order comes from sldIdLst, NOT file names
        "ppt/presentation.xml": (f'<p:presentation {P_NS}><p:sldIdLst>'
                                 '<p:sldId id="256" r:id="rId2"/><p:sldId id="257" r:id="rId1"/>'
                                 '</p:sldIdLst></p:presentation>'),
        "ppt/_rels/presentation.xml.rels": (
            f'<Relationships {REL_NS}>'
            '<Relationship Id="rId1" Type="http://x/slide" Target="slides/slide1.xml"/>'
            '<Relationship Id="rId2" Type="http://x/slide" Target="slides/slide2.xml"/>'
            '</Relationships>'),
        "ppt/slides/slide1.xml": _slide("Closing thoughts"),
        "ppt/slides/slide2.xml": _slide("Opening title"),
        "ppt/slides/_rels/slide2.xml.rels": (
            f'<Relationships {REL_NS}><Relationship Id="rId9" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/notesSlide" '
            'Target="../notesSlides/notesSlide1.xml"/></Relationships>'),
        "ppt/notesSlides/notesSlide1.xml": (
            f'<p:notes {P_NS}><p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>remember to smile'
            '</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:notes>'),
    })


def make_epub(chapter_extra: str = "") -> bytes:
    xhtml = ('<?xml version="1.0" encoding="utf-8"?><!DOCTYPE html>'
             '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
             '<style>p{color:red}</style></head><body>{body}</body></html>')
    return zip_of({
        "mimetype": "application/epub+zip",
        "META-INF/container.xml": (
            '<?xml version="1.0"?><container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
            '</rootfiles></container>'),
        "OEBPS/content.opf": (
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Kiwi Tales</dc:title>'
            '</metadata><manifest>'
            '<item id="c1" href="text/one.xhtml" media-type="application/xhtml+xml"/>'
            '<item id="c2" href="text/two.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest><spine><itemref idref="c2"/><itemref idref="c1"/></spine></package>'),
        "OEBPS/text/one.xhtml": xhtml.replace("{body}", "<h1>Chapter Two</h1><p>Later &amp; on.</p>"
                                              + chapter_extra),
        "OEBPS/text/two.xhtml": xhtml.replace("{body}", "<h1>Chapter One</h1><p>It began.</p>"
                                              "<script>alert(1)</script>"),
    }, stored_first="mimetype")


def make_pdf(pages: list[str]) -> bytes:
    """A minimal valid PDF, one Helvetica text line per page (empty string =
    a page with no text at all)."""
    objs: list[bytes] = []
    n = len(pages)
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
    font_id = 3 + 2 * n
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    for i, text in enumerate(pages):
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                    f"/Contents {4 + 2 * i} 0 R /Resources << /Font << /F1 {font_id} 0 R >> >> >>"
                    .encode())
        stream = (f"BT /F1 18 Tf 72 700 Td ({text}) Tj ET" if text else "").encode()
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


# ── per-format extraction ──────────────────────────────────────────────────

def test_docx_headings_paragraphs_and_tables():
    text = D.extract(make_docx(), "docx")
    assert text.startswith("# Kiwi report")
    assert "Kiwis like mangos." in text and "## Numbers" in text
    assert "| Fruit | Count |\n| --- | --- |\n| Mango \\| ripe | 7 |" in text
    assert text.index("| Fruit") < text.index("After the table.")
    assert D.extract(make_docx(), "docm").startswith("# Kiwi report")


def test_xlsx_sheet_blocks_markdown_tables_trimmed():
    text = D.extract(make_xlsx(sheets=2), "xlsx")
    assert text.startswith("## Sheet: Budget\n\n| Item | Cost | Due |\n| --- | --- | --- |")
    assert "| Kiwi feed | 12.5 | 2026-12-04 |" in text
    assert "| Mango | 3 | 2027-01-15 09:30:00 |" in text
    assert "| Pipe \\| name |  | TRUE |" in text
    assert "## Sheet: S1\n\n| sheet 1 |" in text
    # the touched-but-empty cell at row 40 / col 30 is trimmed away
    budget = text.split("## Sheet: S1")[0]
    assert budget.count("\n|") == 5 and "|  |  |  |" not in budget


def test_xlsx_row_cap_and_sheet_cap(monkeypatch):
    monkeypatch.setattr(D, "ROWS_MAX", 3)
    monkeypatch.setattr(D, "SHEETS_MAX", 1)
    text = D.extract(make_xlsx(rows=[[i] for i in range(10)], sheets=3), "xlsx")
    assert "| 0 |" in text and "| 2 |" in text and "| 3 |" not in text
    assert "[rows after 3 not shown]" in text
    assert "[2 more sheets not shown" in text and "Sheet: S1" not in text


def test_committed_xls_fixture_dates_iso():
    text = D.extract((FIX / "tiny.xls").read_bytes(), "xls")
    assert "## Sheet: Budget" in text and "## Sheet: Notes" in text
    assert "| Kiwi feed | 12.5 | 2026-12-04 |" in text
    assert "| Mango | 3 | 2027-01-15 |" in text
    assert "pipe \\| inside" in text


def test_odt_ods_odp():
    odt = D.extract(make_odf("odt", ODT_BODY), "odt")
    assert odt.startswith("# Trip plan")
    assert "Pack  snacks\tnow." in odt and "- first\n- second" in odt
    assert "| A | B |\n| --- | --- |\n| 1 | 2 |" in odt
    t0 = time.monotonic()
    ods = D.extract(make_odf("ods", ODS_BODY), "ods")
    assert time.monotonic() - t0 < 5     # a million repeated empties never materialise
    assert "## Sheet: Plants" in ods
    assert "| Name |  |  | Height |" in ods and ods.count("| Fern |") == 2
    assert "rows after" not in ods and "columns after" not in ods
    odp = D.extract(make_odf("odp", ODP_BODY), "odp")
    assert "## Slide 1\nWelcome slide\nNotes: say hi" in odp and "## Slide 2\nSecond" in odp


def test_pptx_slides_in_presentation_order_with_notes():
    text = D.extract(make_pptx(), "pptx")
    assert text.index("## Slide 1\nOpening title") < text.index("## Slide 2\nClosing thoughts")
    assert "Notes: remember to smile" in text


def test_epub_spine_order_headings_and_no_script():
    text = D.extract(make_epub(), "epub")
    assert text.startswith("# Kiwi Tales")
    assert text.index("# Chapter One") < text.index("# Chapter Two")
    assert "Later & on." in text and "alert" not in text and "color:red" not in text


def test_rtf_stdlib():
    rtf = (rb"{\rtf1\ansi\ansicpg1252\deff0{\fonttbl{\f0 Arial;}}{\colortbl;\red0\green0\blue0;}"
           rb"{\info{\title Secret meta}}{\*\generator Riched20;}"
           rb"\pard Caf\'e9 au lait\par Second \b bold\b0  line\tab x\par "
           rb"Unicode \u8364? euro {\footnote ignored note} done\line \{braces\}}")
    text = D.extract(rtf, "rtf")
    assert "Café au lait" in text and "Second bold line\tx" in text
    assert "Unicode € euro" in text and "{braces}" in text
    assert "Secret meta" not in text and "Arial" not in text and "ignored note" not in text
    assert "Riched20" not in text


def test_pdf_text_layer_with_page_markers():
    text = D.extract(make_pdf(["Hello kiwi", "", "Third page"]), "pdf")
    assert "--- page 1 ---\nHello kiwi" in text
    assert "--- page 2 ---" in text and "--- page 3 ---\nThird page" in text


def test_pdf_page_cap(monkeypatch):
    monkeypatch.setattr(D, "PDF_PAGES_MAX", 2)
    text = D.extract(make_pdf(["one", "two", "three"]), "pdf")
    assert "three" not in text and "[1 more pages not shown" in text


def test_pdf_without_text_layer_422():
    with pytest.raises(A.AttachmentError) as e:
        D.extract(make_pdf(["", ""]), "pdf")
    assert e.value.status == 422 and "no text layer (scanned PDF?)" in e.value.detail


def test_encrypted_pdf_422():
    from pypdf import PdfReader, PdfWriter
    w = PdfWriter()
    for p in PdfReader(io.BytesIO(make_pdf(["secret words"]))).pages:
        w.add_page(p)
    w.encrypt(user_password="hunter2", owner_password="o", algorithm="RC4-128")
    buf = io.BytesIO()
    w.write(buf)
    with pytest.raises(A.AttachmentError) as e:
        D.extract(buf.getvalue(), "pdf")
    assert e.value.status == 422 and "encrypted" in e.value.detail
    # an empty user password opens: that one IS readable
    w2 = PdfWriter()
    for p in PdfReader(io.BytesIO(make_pdf(["open words"]))).pages:
        w2.add_page(p)
    w2.encrypt(user_password="", owner_password="o", algorithm="RC4-128")
    buf2 = io.BytesIO()
    w2.write(buf2)
    assert "open words" in D.extract(buf2.getvalue(), "pdf")


def test_text_cap_noted(monkeypatch):
    monkeypatch.setattr(D, "TEXT_MAX", 500)
    body = "".join(f"<w:p><w:r><w:t>paragraph number {i} with words</w:t></w:r></w:p>"
                   for i in range(200))
    text = D.extract(make_docx(body), "docx")
    assert len(text) < 600 and text.endswith("[extraction stopped at 500 chars]")


# ── safety refusals ────────────────────────────────────────────────────────

def _err(data, ext) -> A.AttachmentError:
    with pytest.raises(A.AttachmentError) as e:
        D.extract(data, ext)
    return e.value


def test_ext_content_mismatch_422():
    xlsx = make_xlsx()
    assert _err(xlsx, "docx").status == 422          # a zip, but not Word
    assert _err(make_docx(), "xlsx").status == 422
    assert _err(make_docx(), "pptx").status == 422
    assert _err(make_docx(), "epub").status == 422
    assert _err(make_odf("odt", ODT_BODY), "ods").status == 422   # mimetype says text
    assert _err(b"%PDF-1.4 not really", "docx").status == 422
    assert _err(xlsx, "pdf").status == 422
    assert _err(b"plain words", "rtf").status == 422
    assert _err(xlsx, "xls").status == 422
    e = _err(b"{\\rtf1 hi}", "doc")
    assert e.status == 422 and "rename it to .rtf" in e.detail
    assert _err((FIX / "tiny.xls").read_bytes(), "doc").status == 422   # OLE, but no WordDocument
    assert _err(b"PK\x03\x04garbage", "docx").status == 422
    assert "checked by content" in _err(xlsx, "docx").detail


def test_doctype_and_entity_refused():
    bomb = ('<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;">]>')
    e = _err(make_docx(ext_doc=bomb), "docx")
    assert e.status == 422 and "DOCTYPE/ENTITY" in e.detail
    e = _err(make_docx(ext_doc='<!doctype x SYSTEM "file:///etc/passwd">'), "docx")
    assert e.status == 422
    # XHTML may carry <!DOCTYPE html> (allowed) but never an ENTITY
    assert "Chapter One" in D.extract(make_epub(), "epub")
    bad = make_epub(chapter_extra='<!ENTITY x "y">')
    assert _err(bad, "epub").status == 422
    # UTF-16 XML (which a byte scan could not check) is refused
    utf16 = zip_of({"word/document.xml": '<?xml version="1.0" encoding="UTF-16"?><w:document/>'
                    .encode("utf-16")})
    assert _err(utf16, "docx").status == 422


def test_zip_bomb_ratio_total_and_member_count(monkeypatch):
    # one member compressing far beyond the ratio guard
    bomb = zip_of({"word/document.xml": "<a>" + " " * (5 * 1024 * 1024) + "</a>"})
    e = _err(bomb, "docx")
    assert e.status == 422 and "zip bomb" in e.detail
    monkeypatch.setattr(D, "ZIP_TOTAL_MAX", 100)
    e = _err(make_docx(), "docx")
    assert e.status == 413 and "unpacks to more than" in e.detail
    monkeypatch.setattr(D, "ZIP_TOTAL_MAX", 100 * 1024 * 1024)
    many = zip_of({f"m/{i}.bin": b"" for i in range(D.ZIP_MEMBERS_MAX + 1)})
    e = _err(many, "docx")
    assert e.status == 413 and "too many parts" in e.detail


def test_oversize_and_unknown_ext():
    e = _err(b"%PDF-" + b"0" * (A.DOC_MAX + 1), "pdf")
    assert e.status == 413
    with pytest.raises(A.AttachmentError) as ce:
        A.classify(b"%PDF-" + b"0" * (A.DOC_MAX + 1), "big.pdf")
    assert ce.value.status == 413
    assert _err(b"x", "exe").status == 415


def test_wall_clock_budget(monkeypatch):
    with pytest.raises(A.AttachmentError) as e:
        D.extract(make_pdf(["a", "b"]), "pdf", budget_s=-1)
    assert e.value.status == 422 and "too long" in e.value.detail


def test_classify_document_kind_and_tsv():
    assert A.classify(make_xlsx(), "Book.XLSX") == {
        "kind": "document",
        "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
    assert A.classify(b"a\tb\n1\t2\n", "t.tsv") == {"kind": "text",
                                                    "mime": "text/tab-separated-values"}
    assert set(D.MIME) == set(A.DOC_MIME) == {
        "pdf", "docx", "docm", "xlsx", "xlsm", "xls", "ods", "odt", "odp", "pptx",
        "epub", "rtf", "doc", "ppt"}


# ── doc / ppt converters (antiword, catdoc, catppt) ────────────────────────

FAKE_DOC = D._OLE_MAGIC + b"\x00" * 100 + "WordDocument".encode("utf-16-le") + b"\x00" * 100
FAKE_PPT = D._OLE_MAGIC + b"\x00" * 100 + "PowerPoint Document".encode("utf-16-le")


class FakeRunner:
    def __init__(self, results: dict):
        self.results = results
        self.calls: list[dict] = []

    def __call__(self, argv, timeout):
        src = Path(argv[-1])
        self.calls.append({"argv": list(argv), "timeout": timeout,
                           "data": src.read_bytes(),
                           "mode": src.parent.stat().st_mode & 0o777,
                           "dir": src.parent})
        rc, out, err = self.results[Path(argv[0]).name]
        if isinstance(rc, BaseException):
            raise rc
        return subprocess.CompletedProcess(argv, rc, out, err)


def _bins(monkeypatch, present):
    monkeypatch.setattr(D, "_which", lambda n: f"/usr/bin/{n}" if n in present else None)


def test_antiword_exact_argv_private_tempdir(monkeypatch):
    _bins(monkeypatch, {"antiword", "catdoc"})
    fake = FakeRunner({"antiword": (0, "Hello from Word\r\n\r\n\r\nbye\n".encode(), b"")})
    monkeypatch.setattr(D, "_run", fake)
    text = D.extract(FAKE_DOC, "doc")
    assert text == "Hello from Word\n\nbye"
    (call,) = fake.calls
    assert call["argv"][:-1] == ["/usr/bin/antiword", "-m", "UTF-8.txt", "-w", "0"]
    assert call["argv"][-1].endswith("/input.doc") and call["data"] == FAKE_DOC
    assert call["mode"] == 0o700 and 0 < call["timeout"] <= 20
    assert not call["dir"].exists()          # temp dir removed afterwards


def test_antiword_failure_falls_back_to_catdoc(monkeypatch):
    _bins(monkeypatch, {"antiword", "catdoc"})
    fake = FakeRunner({"antiword": (1, b"", b"I can't find the name of your HOME directory\n"
                                    b"is not a Word Document."),
                       "catdoc": (0, b"catdoc text", b"")})
    monkeypatch.setattr(D, "_run", fake)
    assert D.extract(FAKE_DOC, "doc") == "catdoc text"
    assert [Path(c["argv"][0]).name for c in fake.calls] == ["antiword", "catdoc"]
    assert fake.calls[1]["argv"][1:-1] == ["-d", "utf-8", "-w"]


def test_converters_missing_415_and_failures_422(monkeypatch):
    _bins(monkeypatch, set())
    e = _err(FAKE_DOC, "doc")
    assert e.status == 415 and "needs antiword on the hub" in e.detail
    e = _err(blank_deck(), "ppt")      # native reader found nothing, no catppt
    assert e.status == 422 and "no text in the slides" in e.detail
    _bins(monkeypatch, {"catdoc"})                     # fallback alone is enough
    monkeypatch.setattr(D, "_run", FakeRunner({"catdoc": (0, b"only catdoc", b"")}))
    assert D.extract(FAKE_DOC, "doc") == "only catdoc"
    _bins(monkeypatch, {"antiword"})
    monkeypatch.setattr(D, "_run", FakeRunner({"antiword": (
        subprocess.TimeoutExpired("antiword", 20), b"", b"")}))
    e = _err(FAKE_DOC, "doc")
    assert e.status == 422 and "too long" in e.detail
    monkeypatch.setattr(D, "_run", FakeRunner({"antiword": (2, b"", b"boom")}))
    e = _err(FAKE_DOC, "doc")
    assert e.status == 422 and "boom" in e.detail


def test_catppt_is_only_the_fallback_when_native_finds_no_text(monkeypatch):
    _bins(monkeypatch, {"catppt"})
    fake = FakeRunner({"catppt": (0, b"Slide words", b"")})
    monkeypatch.setattr(D, "_run", fake)
    # a real deck: the native reader answers, catppt is never run
    assert "Holiday plan" in D.extract((FIX / "deck.ppt").read_bytes(), "ppt")
    assert fake.calls == []
    # the same deck with its text blanked: catppt gets the file
    data = blank_deck()
    assert D.extract(data, "ppt") == "Slide words"
    assert fake.calls[0]["argv"][:-1] == ["/usr/bin/catppt", "-d", "utf-8"]
    assert fake.calls[0]["argv"][-1].endswith("/input.ppt")
    assert fake.calls[0]["data"] == data
    # catppt printing nothing (catdoc 0.95 on real decks) -> 422 naming both
    monkeypatch.setattr(D, "_run", FakeRunner({"catppt": (0, b"", b"")}))
    e = _err(data, "ppt")
    assert e.status == 422
    assert "no text in the slides" in e.detail and "catppt: no text" in e.detail


# ── native .ppt reader ([MS-PPT] records) ──────────────────────────────────

def blank_deck() -> bytes:
    """deck.ppt with its two slide strings overwritten by spaces (same
    length, so the OLE container and every record length stay valid)."""
    data = (FIX / "deck.ppt").read_bytes()
    for s in ("Holiday plan", "Train to York at 9am"):
        raw = s.encode("utf-16-le")
        assert data.count(raw) == 1
        data = data.replace(raw, " ".encode("utf-16-le") * len(s))
    return data


def rec(rtype: int, body: bytes = b"", inst: int = 0, ver: int = 0) -> bytes:
    return ((inst << 4) | ver).to_bytes(2, "little") + rtype.to_bytes(2, "little") \
        + len(body).to_bytes(4, "little") + body


def cont(rtype: int, *children: bytes, inst: int = 0) -> bytes:
    return rec(rtype, b"".join(children), inst=inst, ver=0xF)


def chars(ttype: int, s: str) -> bytes:
    return rec(0x0F9F, ttype.to_bytes(4, "little")) + rec(0x0FA0, s.encode("utf-16-le"))


def tbytes(ttype: int, s: str) -> bytes:
    return rec(0x0F9F, ttype.to_bytes(4, "little")) + rec(0x0FA8, s.encode("latin-1"))


def u32s(*v: int) -> bytes:
    return b"".join(int(x).to_bytes(4, "little") for x in v)


def persist(ref: int, slide_id: int) -> bytes:
    return rec(0x03F3, u32s(ref, 0, 0, slide_id, 0))


def slide(notes_id: int, *shapes: bytes) -> bytes:
    atom = rec(0x03EF, u32s(0, 0, 0, 0x80000000, notes_id) + b"\x00" * 4)
    return cont(0x03EE, atom, cont(0x040C, cont(0xF002, cont(0xF004, *shapes))))


def powerpoint_stream():
    """A PowerPoint-style stream: outline text in SlideListWithText, a
    shape text on the slide, notes, a master full of boilerplate, a stale
    fast-save copy of slide 1, and SLWT order != stream order."""
    master = cont(0x03F8, chars(0, "Click to edit Master title style"),
                  chars(1, "Click to edit Master text styles\rSecond level"))
    stale = slide(0, chars(4, "OLD DRAFT TEXT"))
    s1 = slide(0x100, chars(4, "Footer note"), chars(0, "Quarterly plan"), chars(4, "*"))
    s2 = slide(0, chars(1, "Café lunch\x0bat noon"))
    notes = cont(0x03F0, chars(2, "Speaker says hi\rSpeaker says hi"))
    doc = cont(0x03E8,
               cont(0x0FF0, persist(9, 0x80000000), chars(0, "Click to edit Master title style"),
                    inst=1),
               cont(0x0FF0, persist(2, 256), chars(0, "Quarterly plan"),
                    tbytes(1, "Ship it\rReview"), persist(3, 257), chars(0, "Second slide"),
                    inst=0),
               cont(0x0FF0, persist(5, 0x100), inst=2))
    parts = [("doc", doc), ("master", master), ("s2", s2), ("stale", stale),
             ("s1", s1), ("notes", notes)]
    stream, offs = b"", {}
    for name, body in parts:
        offs[name] = len(stream)
        stream += body
    pdir_off = len(stream)
    ids = [(1, "doc"), (2, "s1"), (3, "s2"), (4, "stale"), (5, "notes"), (9, "master")]
    pdir = rec(0x1772, u32s((5 << 20) | 1, *(offs[n] for _i, n in ids[:5]),
                            (1 << 20) | 9, offs["master"]))
    edit_off = pdir_off + len(pdir)
    edit = rec(0x0FF5, u32s(0, 0x03000000 | 0, 0, pdir_off, 1, 10) + b"\x00" * 4)
    stream += pdir + edit
    current = rec(0x0FF6, u32s(0x14, 0xE391C05F, edit_off) + b"\x00" * 8)
    return stream, current, offs


def ppt(stream: bytes, current: bytes | None) -> str:
    out = D.Out(D.Budget(5))
    assert D.ppt_text(stream, current, out)
    return out.text().strip()


def test_ppt_fixture_from_libreoffice():
    text = D.extract((FIX / "deck.ppt").read_bytes(), "ppt")
    assert text == "## Slide 1\nHoliday plan\nTrain to York at 9am"


def test_ppt_slides_in_presentation_order_with_notes_and_no_boilerplate():
    stream, current, _ = powerpoint_stream()
    assert ppt(stream, current) == (
        "## Slide 1\nQuarterly plan\nShip it\nReview\nFooter note\n"
        "Notes: Speaker says hi\n\n"
        "## Slide 2\nSecond slide\nCafé lunch\nat noon")


def test_ppt_without_persist_directory_reads_stream_order():
    stream, _current, _ = powerpoint_stream()
    text = ppt(stream, None)
    assert "## Slide" not in text and "Click to edit" not in text
    assert "Speaker says hi" not in text            # notes are not slide text
    lines = text.splitlines()
    assert lines == list(dict.fromkeys(lines))      # exact repeats dropped
    assert lines.index("Quarterly plan") < lines.index("Café lunch")
    assert "OLD DRAFT TEXT" in lines                # no directory: can't tell


@pytest.mark.parametrize("bad", ["reclen", "edit_loop", "pdir_past", "offset_out"])
def test_ppt_damaged_records_raise(bad):
    stream, current, offs = powerpoint_stream()
    s = bytearray(stream)
    if bad == "reclen":                              # recLen past the stream
        s[offs["s1"] + 4:offs["s1"] + 8] = (len(s) * 4).to_bytes(4, "little")
    elif bad == "edit_loop":                         # offsetLastEdit -> itself
        e = int.from_bytes(current[16:20], "little")
        s[e + 16:e + 20] = e.to_bytes(4, "little")
    elif bad == "pdir_past":                         # cPersist larger than the atom
        p = int.from_bytes(s[int.from_bytes(current[16:20], "little") + 20:][:4], "little")
        s[p + 8:p + 12] = ((900 << 20) | 1).to_bytes(4, "little")
    else:                                            # persist offset outside
        e = int.from_bytes(current[16:20], "little")
        s[e + 20:e + 24] = (len(s) + 100).to_bytes(4, "little")
    with pytest.raises(D._PptBroken):
        D.ppt_text(bytes(s), current, D.Out(D.Budget(5)))


def test_ppt_depth_and_record_caps(monkeypatch):
    deep = chars(0, "deep")
    for _ in range(40):
        deep = cont(0x0FF0 if _ == 39 else 0xF003, deep)
    with pytest.raises(A.AttachmentError) as e:
        D.ppt_text(cont(0x03E8, deep), None, D.Out(D.Budget(5)))
    assert e.value.status == 422 and "nested too deeply" in e.value.detail
    stream, current, _ = powerpoint_stream()
    monkeypatch.setattr(D, "PPT_RECORDS_MAX", 10)
    with pytest.raises(A.AttachmentError) as e:
        D.ppt_text(stream, current, D.Out(D.Budget(5)))
    assert e.value.status == 413


def test_ppt_refusals_422(monkeypatch):
    _bins(monkeypatch, set())
    data = (FIX / "deck.ppt").read_bytes()
    for cut in (512, 30_000, len(data) // 2, len(data) - 1000):      # truncated file
        e = _err(data[:cut], "ppt")
        assert e.status == 422 and "damaged or truncated" in e.detail, cut
    bad = bytearray(data)                            # DocumentContainer recLen overflow
    i = bad.find(b"\x0f\x00\xe8\x03")
    bad[i + 4:i + 8] = (0xFFFFFF00).to_bytes(4, "little")
    e = _err(bytes(bad), "ppt")
    assert e.status == 422 and "runs past the end" in e.detail
    e = _err(b"just some text, not a presentation\n" * 20, "ppt")
    assert e.status == 422 and "checked by content" in e.detail
    e = _err((FIX / "tiny.xls").read_bytes(), "ppt")  # OLE, but no PowerPoint stream
    assert e.status == 422 and "checked by content" in e.detail
    e = _err(FAKE_PPT, "ppt")                         # stream name only, no OLE body
    assert e.status == 422


# ── note.doc fixture (LibreOffice .doc) ────────────────────────────────────

def test_note_doc_through_the_fake_antiword(monkeypatch):
    data = (FIX / "note.doc").read_bytes()
    _bins(monkeypatch, {"antiword"})
    fake = FakeRunner({"antiword": (0, b"Shopping plan\n\nBuy oat milk\n", b"")})
    monkeypatch.setattr(D, "_run", fake)
    assert D.extract(data, "doc") == "Shopping plan\n\nBuy oat milk"
    assert fake.calls[0]["data"] == data


@pytest.mark.skipif(not shutil.which("antiword"), reason="antiword not installed")
def test_note_doc_through_the_real_antiword():
    text = D.extract((FIX / "note.doc").read_bytes(), "doc")
    assert "Shopping plan" in text
    assert "Buy oat milk and three lemons on Saturday." in text
    assert "Lemons" in text and "3" in text


def test_run_uses_argv_list_never_a_shell(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen.update(kw, argv=argv)
        return subprocess.CompletedProcess(argv, 0, b"", b"")
    monkeypatch.setattr(D.subprocess, "run", fake_run)
    D._run(["/usr/bin/antiword", "x"], 5)
    assert seen["argv"] == ["/usr/bin/antiword", "x"] and seen["shell"] is False
    assert seen["timeout"] == 5 and seen["stdin"] is subprocess.DEVNULL


@pytest.mark.skipif(not shutil.which("antiword"), reason="antiword not installed")
def test_real_antiword_on_non_word_ole_file():
    """A real antiword run: an OLE file without a Word stream is refused
    before antiword; a fake Word stream makes antiword itself fail -> 422."""
    e = _err(FAKE_DOC, "doc")
    assert e.status == 422


# ── routes through the real app ────────────────────────────────────────────

@pytest.fixture
def hub(tmp_path):
    llm = FakeLLM()
    app = create_app(tmp_path / "hubdata",
                     llm_defaults={"base_url": llm.base_url, "model": "auto"},
                     tools_defaults={"searxng_url": ""})
    app.state.conv_notify.interval_s = 0.0
    client = TestClient(app)
    client.put("/api/settings", json={"memory": {"embedder": "none"}})
    yield app, client, llm
    llm.close()


def _sse_turn(client, cid, text, **extra):
    with client.stream("POST", f"/api/conversations/{cid}/chat",
                       json={"text": text, **extra}) as r:
        assert r.status_code == 200, r.read()
        events = [ln for ln in r.iter_lines() if ln.startswith("event: ")]
    assert events[-1] == "event: done", events[-3:]


def _upload(client, cid, name, data):
    return client.post(f"/api/conversations/{cid}/attachments",
                       files={"file": (name, data, "application/octet-stream")})


def test_xlsx_upload_turn_download_and_as_text(hub, tmp_path):
    app, c, llm = hub
    cid = c.post("/api/conversations", json={}).json()["id"]
    data = make_xlsx()
    r = _upload(c, cid, "budget.xlsx", data)
    assert r.status_code == 201, r.text
    a = r.json()
    assert a["kind"] == "document" and a["name"] == "budget.xlsx" and a["size"] == len(data)
    assert a["mime"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    root = tmp_path / "hubdata" / "attachments" / cid
    side = (root / (a["id"] + ".txt")).read_text()
    assert a["chars"] == len(side) and (root / a["id"]).read_bytes() == data
    # the turn's prompt carries the sheet's Markdown table
    _sse_turn(c, cid, "sum the costs", attachments=[a["id"]])
    user = llm.turns[-1]["messages"][-1]
    body = message_text(user)
    assert body.startswith("sum the costs")
    assert '<attachment name="budget.xlsx" type="xlsx">' in body
    assert "## Sheet: Budget" in body and "| Kiwi feed | 12.5 | 2026-12-04 |" in body
    # stored row keeps the plain meta (no chars), page reads it
    msgs = c.get(f"/api/conversations/{cid}/messages").json()["messages"]
    assert msgs[0]["attachments"][0]["kind"] == "document"
    # later turns: '[attached: name]' + first 2,000 chars of the extracted text
    _sse_turn(c, cid, "and now?")
    hist = next(m for m in llm.turns[-1]["messages"]
                if m["role"] == "user" and "sum the costs" in message_text(m))
    assert "[attached: budget.xlsx]" in hist["content"] and "## Sheet: Budget" in hist["content"]
    # GET original: bytes equal, real mime, download
    g = c.get(f"/api/conversations/{cid}/attachments/{a['id']}")
    assert g.status_code == 200 and g.content == data
    assert g.headers["content-type"] == a["mime"]
    assert g.headers["content-disposition"].startswith('attachment; filename="budget.xlsx"')
    assert g.headers["x-content-type-options"] == "nosniff"
    t = c.get(f"/api/conversations/{cid}/attachments/{a['id']}?as=text")
    assert t.status_code == 200 and t.text == side
    assert t.headers["content-type"].startswith("text/plain")
    assert 'filename="budget.txt"' in t.headers["content-disposition"]
    assert c.get(f"/api/conversations/{cid}/attachments/{a['id']}?as=pdf").status_code == 422


def test_document_truncation_note_in_turn(tmp_path):
    files = A.AttachmentFiles(tmp_path / "att")
    files.write("c_1", "doc1", b"PK-original-bytes")
    files.write_text("c_1", "doc1", "z" * 183_402)
    out = A.turn_user_content("hi", [{"id": "doc1", "name": "big.pdf", "kind": "document"}],
                              files, "c_1")
    assert '<attachment name="big.pdf" type="pdf">' in out
    assert "[truncated: showed 24,000 of 183,402 chars]" in out
    assert out.count("z") == 24_000
    hist = A.history_text("x", [{"id": "doc1", "name": "big.pdf", "kind": "document"}],
                          files, "c_1")
    assert hist.count("z") == 2_000 and "[attached: big.pdf]" in hist


def test_document_upload_refusals_through_the_route(hub, monkeypatch):
    app, c, llm = hub
    cid = c.post("/api/conversations", json={}).json()["id"]
    r = _upload(c, cid, "report.docx", make_xlsx())
    assert r.status_code == 422 and "checked by content" in r.json()["detail"]
    r = _upload(c, cid, "scan.pdf", make_pdf([""]))
    assert r.status_code == 422 and "scanned PDF" in r.json()["detail"]
    r = _upload(c, cid, "big.pdf", b"%PDF-" + b"0" * (A.DOC_MAX + 1))
    assert r.status_code == 413
    _bins(monkeypatch, set())
    r = _upload(c, cid, "old.doc", FAKE_DOC)
    assert r.status_code == 415 and "antiword" in r.json()["detail"]
    # nothing was stored for the refusals
    store = app.state.memory_worker.store
    assert store.db.execute("SELECT COUNT(*) FROM attachments").fetchone()[0] == 0
    r = _upload(c, cid, "t.tsv", b"a\tb\n")
    assert r.status_code == 201 and r.json()["kind"] == "text" and "chars" not in r.json()


def test_ppt_upload_route_reads_the_deck_natively(hub, monkeypatch, tmp_path):
    app, c, llm = hub
    _bins(monkeypatch, set())          # no catppt: the native reader alone
    cid = c.post("/api/conversations", json={}).json()["id"]
    data = (FIX / "deck.ppt").read_bytes()
    r = _upload(c, cid, "deck.ppt", data)
    assert r.status_code == 201, r.text
    a = r.json()
    assert a["kind"] == "document" and a["mime"] == "application/vnd.ms-powerpoint"
    side = (tmp_path / "hubdata" / "attachments" / cid / (a["id"] + ".txt")).read_text()
    assert "Holiday plan" in side and "Train to York at 9am" in side
    r = _upload(c, cid, "broken.ppt", data[:30_000])
    assert r.status_code == 422 and "truncated" in r.json()["detail"]


def test_sweep_and_delete_remove_the_sidecar(hub, tmp_path):
    app, c, llm = hub
    store = app.state.memory_worker.store
    cid = c.post("/api/conversations", json={}).json()["id"]
    a = _upload(c, cid, "notes.docx", make_docx()).json()
    b = _upload(c, cid, "sheet.ods", make_odf("ods", ODS_BODY)).json()
    root = tmp_path / "hubdata" / "attachments" / cid
    assert (root / (a["id"] + ".txt")).is_file() and (root / (b["id"] + ".txt")).is_file()
    store.db.execute("UPDATE attachments SET created_at='2000-01-01T00:00:00Z' WHERE id=?",
                     (a["id"],))
    store.db.commit()
    assert app.state.sweep_attachments(force=True) == 1
    assert not (root / a["id"]).exists() and not (root / (a["id"] + ".txt")).exists()
    assert (root / (b["id"] + ".txt")).exists()
    assert c.delete(f"/api/conversations/{cid}").status_code == 204
    assert not root.exists()


def test_document_extraction_runs_off_the_event_loop(hub, monkeypatch):
    """The upload route hands extraction to the threadpool: a slow extractor
    must not block another request on the same app."""
    import asyncio
    app, c, llm = hub
    cid = c.post("/api/conversations", json={}).json()["id"]
    seen = {}
    real = D.extract

    def slow(data, ext, **kw):
        try:
            asyncio.get_running_loop()
            seen["on_loop"] = True
        except RuntimeError:
            seen["on_loop"] = False
        return real(data, ext, **kw)
    monkeypatch.setattr(D, "extract", slow)
    r = _upload(c, cid, "x.docx", make_docx())
    assert r.status_code == 201
    assert seen["on_loop"] is False
    assert json.loads(r.text)["chars"] > 0
