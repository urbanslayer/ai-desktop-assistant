"""Document text extraction for web chat attachments, round WC4
(docs/WEBCHAT.md "WC4: document attachments").

`extract(data, ext)` turns the bytes of one uploaded document into plain
text / Markdown for the LLM, or raises `AttachmentError` (the status is the
HTTP code the upload route answers):

- 413: limits (members, uncompressed size)
- 415: a converter binary (antiword / catdoc) is not installed for a .doc;
  .ppt is read natively (olefile + the [MS-PPT] record tree), catppt is only
  a fallback when that finds no text
- 422: content does not match the extension (checked by zip / OLE / PDF /
  RTF magic and the container's own structure), a zip bomb, a DOCTYPE /
  ENTITY declaration, an encrypted or text-less PDF, a corrupt file, or the
  30 s wall-clock budget ran out.

Safety rules: nothing is executed (no macros, no eval; formulas are read as
their CACHED values), XML goes through stdlib `xml.etree` only after every
XML member was scanned for `<!DOCTYPE` / `<!ENTITY` (refused, defusedxml
style), zip members are size/count/ratio-checked before anything opens them,
subprocess converters get an argv list (never a shell), a private temp dir,
no stdin and a timeout. Output stops at TEXT_MAX chars with a note.

The hub ships as a flat tree, so this module must not import from `riko/`;
the RTF and legacy-doc logic is ported from riko/reading/extractors.
"""
from __future__ import annotations

import io
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import time
import warnings
import zipfile
from datetime import date, datetime, time as dtime
from html.parser import HTMLParser
from xml.etree import ElementTree as ET

try:  # package import (repo root) / flat import (Docker: /app)
    from .attachments import DOC_MAX, AttachmentError
    from .attachments import DOC_MIME as MIME
except ImportError:
    from attachments import DOC_MAX, AttachmentError  # type: ignore[no-redef]
    from attachments import DOC_MIME as MIME  # type: ignore[no-redef]

# ── limits (docs/WEBCHAT.md WC4) ───────────────────────────────────────────
ZIP_TOTAL_MAX = 100 * 1024 * 1024     # sum of uncompressed member sizes
ZIP_MEMBERS_MAX = 5_000
ZIP_RATIO_MAX = 200                   # per member, once it is >= 1 MiB unpacked
ZIP_RATIO_FLOOR = 1024 * 1024
SHEETS_MAX = 50
ROWS_MAX = 20_000
COLS_MAX = 200
PDF_PAGES_MAX = 500
TEXT_MAX = 400_000                    # extracted chars
BUDGET_S = 30.0                       # wall clock for one extraction
CONVERTER_TIMEOUT_S = 20.0            # antiword / catdoc / catppt

DOC_EXTS = frozenset(MIME)
SPREADSHEET_EXTS = frozenset({"xlsx", "xlsm", "xls", "ods"})

_LABEL = {"pdf": "a PDF", "docx": "a Word document", "docm": "a Word document",
          "xlsx": "an Excel workbook", "xlsm": "an Excel workbook",
          "xls": "an Excel 97-2003 workbook", "ods": "an OpenDocument spreadsheet",
          "odt": "an OpenDocument text", "odp": "an OpenDocument presentation",
          "pptx": "a PowerPoint presentation", "epub": "an EPUB book",
          "rtf": "an RTF document", "doc": "a Word 97-2003 document",
          "ppt": "a PowerPoint 97-2003 presentation"}

_ZIP_MAGIC = b"PK\x03\x04"
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


class _Full(Exception):
    """Internal: the output reached TEXT_MAX."""


class Budget:
    """Cooperative wall-clock budget; extractors call check() in loops."""

    def __init__(self, seconds: float = BUDGET_S):
        self.deadline = time.monotonic() + seconds

    def check(self) -> None:
        if time.monotonic() > self.deadline:
            raise AttachmentError(422, "the document took too long to read "
                                       f"(over {int(BUDGET_S)} s)")


class Out:
    """Accumulates output text; raises _Full once TEXT_MAX is reached."""

    def __init__(self, budget: Budget | None = None, limit: int | None = None):
        self.parts: list[str] = []
        self.n = 0
        self.limit = TEXT_MAX if limit is None else limit
        self.full = False
        self.budget = budget or Budget()

    def add(self, s: str) -> None:
        if not s:
            return
        if self.n + len(s) > self.limit:
            self.parts.append(s[: self.limit - self.n])
            self.n = self.limit
            self.full = True
            raise _Full()
        self.parts.append(s)
        self.n += len(s)

    def line(self, s: str = "") -> None:
        self.add(s + "\n")

    def text(self) -> str:
        return "".join(self.parts)


def _fmt_limit_note() -> str:
    return f"\n[extraction stopped at {TEXT_MAX:,} chars]"


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ── content checks ─────────────────────────────────────────────────────────

def _mismatch(ext: str, extra: str = "") -> AttachmentError:
    return AttachmentError(422, f"this .{ext} file is not {_LABEL.get(ext, 'a document')} "
                                f"(checked by content, not by name){extra}")


def check_magic(data: bytes, ext: str) -> None:
    """Raise 422 unless `data` starts like the container its extension
    promises (zip / OLE / PDF / RTF). Structure is checked later, per format."""
    if ext == "pdf":
        ok = b"%PDF-" in data[:1024]
    elif ext == "rtf":
        ok = data.lstrip()[:5] == b"{\\rtf"
    elif ext in ("doc", "xls", "ppt"):
        ok = data.startswith(_OLE_MAGIC)
    else:
        ok = data.startswith(_ZIP_MAGIC)
    if not ok:
        hint = ""
        if ext == "doc" and data.lstrip()[:5] == b"{\\rtf":
            hint = "; it is RTF — rename it to .rtf"
        elif ext in ("doc", "xls", "ppt") and data.startswith(_ZIP_MAGIC):
            hint = f"; it looks like a newer format — rename it to .{ext}x"
        raise _mismatch(ext, hint)


# ── zip guard ──────────────────────────────────────────────────────────────

_XML_SUFFIXES = (".xml", ".rels", ".opf", ".ncx", ".svg")
_HTML_SUFFIXES = (".xhtml", ".html", ".htm")


def _scan_markup(zf: zipfile.ZipFile, info: zipfile.ZipInfo, budget: Budget,
                 allow_doctype: bool) -> None:
    """Stream one member and refuse DTDs/entities (and UTF-16 XML, whose
    declarations a byte scan would miss)."""
    tail = b""
    first = True
    with zf.open(info) as fh:
        while True:
            budget.check()
            chunk = fh.read(1 << 20)
            if not chunk:
                break
            if first:
                first = False
                if chunk[:2] in (b"\xff\xfe", b"\xfe\xff") or chunk[:2] in (b"\x00<", b"<\x00"):
                    raise AttachmentError(422, "UTF-16 XML inside documents is not supported")
            window = (tail + chunk).upper()
            if b"<!ENTITY" in window or (not allow_doctype and b"<!DOCTYPE" in window):
                raise AttachmentError(422, "the document contains a DOCTYPE/ENTITY "
                                           "declaration, which is refused for safety")
            tail = window[-16:]


def open_zip(data: bytes, ext: str, budget: Budget) -> zipfile.ZipFile:
    """A checked ZipFile: member count, total uncompressed size, ratio and
    markup declarations all verified before any parser sees a byte."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        infos = zf.infolist()
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError):
        raise _mismatch(ext, "; the zip container is damaged") from None
    if len(infos) > ZIP_MEMBERS_MAX:
        raise AttachmentError(413, f"the document has too many parts "
                                   f"({len(infos):,} > {ZIP_MEMBERS_MAX:,})")
    total = 0
    for i in infos:
        if i.flag_bits & 0x1:
            raise AttachmentError(422, "encrypted documents are not supported")
        total += i.file_size
        if i.file_size >= ZIP_RATIO_FLOOR and i.file_size > ZIP_RATIO_MAX * max(i.compress_size, 1):
            raise AttachmentError(422, "the document looks like a zip bomb "
                                       "(compression ratio too high)")
    if total > ZIP_TOTAL_MAX:
        raise AttachmentError(413, "the document unpacks to more than "
                                   f"{ZIP_TOTAL_MAX // (1024 * 1024)} MiB")
    for i in infos:
        name = i.filename.lower()
        if i.is_dir():
            continue
        if name.endswith(_XML_SUFFIXES):
            _scan_markup(zf, i, budget, allow_doctype=False)
        elif name.endswith(_HTML_SUFFIXES):
            _scan_markup(zf, i, budget, allow_doctype=True)
    return zf


def _read(zf: zipfile.ZipFile, name: str) -> bytes | None:
    try:
        return zf.read(name)
    except KeyError:
        return None
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError):
        raise AttachmentError(422, f"the document part '{name}' is damaged") from None


def _xml(data: bytes):
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        raise AttachmentError(422, "the document's XML is damaged") from None


def _iterparse(zf: zipfile.ZipFile, name: str):
    try:
        fh = zf.open(name)
    except KeyError:
        raise AttachmentError(422, f"the document has no '{name}'") from None
    try:
        yield from ET.iterparse(fh, events=("start", "end"))
    except ET.ParseError:
        raise AttachmentError(422, "the document's XML is damaged") from None
    finally:
        fh.close()


# ── shared Markdown helpers ────────────────────────────────────────────────

def _cell(v) -> str:
    """One spreadsheet value as table text."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, datetime):
        if v.time() == dtime(0, 0):
            return v.date().isoformat()
        return v.isoformat(sep=" ", timespec="seconds")
    if isinstance(v, (date, dtime)):
        return v.isoformat()
    if isinstance(v, float):
        if v.is_integer() and abs(v) < 1e15:
            return str(int(v))
        return repr(v)
    return str(v)


def _md_cell(s: str) -> str:
    s = " ".join(str(s).split())
    return s.replace("\\", "\\\\").replace("|", "\\|")


def md_table(rows: list[list[str]]) -> str:
    """Markdown table; the first row is the header. Rows padded to width."""
    width = max((len(r) for r in rows), default=0)
    if not width:
        return ""
    norm = [[_md_cell(c) for c in r] + [""] * (width - len(r)) for r in rows]
    lines = ["| " + " | ".join(norm[0]) + " |",
             "|" + "|".join([" --- "] * width) + "|"]
    lines += ["| " + " | ".join(r) + " |" for r in norm[1:]]
    return "\n".join(lines)


def _trim_grid(rows: list[list[str]]) -> list[list[str]]:
    """Drop trailing empty rows and trailing empty columns."""
    while rows and not any(c.strip() for c in rows[-1]):
        rows.pop()
    width = 0
    for r in rows:
        for i in range(len(r) - 1, -1, -1):
            if r[i].strip():
                width = max(width, i + 1)
                break
    return [r[:width] for r in rows]


def _sheet_block(out: Out, name: str, rows: list[list[str]], notes: list[str]) -> None:
    out.line(f"## Sheet: {name}")
    out.line()
    rows = _trim_grid(rows)
    if rows:
        out.line(md_table(rows))
    else:
        out.line("(empty sheet)")
    for n in notes:
        out.line(n)
    out.line()


def _sheet_count_note(out: Out, total: int) -> None:
    if total > SHEETS_MAX:
        out.line(f"[{total - SHEETS_MAX} more sheets not shown — limit {SHEETS_MAX}]")


# ── PDF ────────────────────────────────────────────────────────────────────

def extract_pdf(data: bytes, out: Out) -> None:
    try:
        from pypdf import PdfReader
    except ImportError:  # pragma: no cover - dependency of the hub image
        raise AttachmentError(415, "PDF support needs pypdf on the hub") from None
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            try:
                ok = reader.decrypt("")
            except Exception:
                ok = 0
            if not ok:
                raise AttachmentError(422, "the PDF is encrypted (password protected)")
        pages = reader.pages
        total = len(pages)
    except AttachmentError:
        raise
    except Exception:
        raise _mismatch("pdf", "; it could not be read") from None
    any_text = False
    for n in range(min(total, PDF_PAGES_MAX)):
        out.budget.check()
        try:
            text = pages[n].extract_text() or ""
        except Exception:
            text = ""
        text = _tidy(text)
        if text:
            any_text = True
        out.line(f"--- page {n + 1} ---")
        out.line(text)
        out.line()
    if not any_text:
        raise AttachmentError(422, "the PDF has no text layer (scanned PDF?)")
    if total > PDF_PAGES_MAX:
        out.line(f"[{total - PDF_PAGES_MAX} more pages not shown — limit {PDF_PAGES_MAX}]")


# ── Word (docx / docm) ─────────────────────────────────────────────────────

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_para(p) -> tuple[str, str]:
    style = ""
    pieces: list[str] = []
    for node in p.iter():
        t = node.tag
        if t == _W + "pStyle":
            style = node.get(_W + "val", "")
        elif t == _W + "t":
            pieces.append(node.text or "")
        elif t == _W + "tab":
            pieces.append("\t")
        elif t in (_W + "br", _W + "cr"):
            pieces.append("\n")
    text = "".join(pieces)
    text = "\n".join(" ".join(line.split()) for line in text.split("\n")).strip()
    return text, style


def _heading_level(style: str) -> int:
    s = style.replace(" ", "").lower()
    if s == "title":
        return 1
    m = re.fullmatch(r"heading([1-9])", s)
    return min(int(m.group(1)), 6) if m else 0


def _docx_table(tbl) -> list[list[str]]:
    rows = []
    for tr in tbl.iter(_W + "tr"):
        row = []
        for tc in tr.findall(_W + "tc"):
            paras = [_docx_para(p)[0] for p in tc.iter(_W + "p")]
            row.append(" ".join(x for x in paras if x))
        rows.append(row)
    return rows


def extract_docx(data: bytes, out: Out, ext: str = "docx") -> None:
    zf = open_zip(data, ext, out.budget)
    if "word/document.xml" not in zf.namelist():
        raise _mismatch(ext)
    depth = 0
    for ev, el in _iterparse(zf, "word/document.xml"):
        if ev == "start":
            depth += 1
            continue
        depth -= 1
        if depth != 2:          # direct children of w:body
            continue
        out.budget.check()
        if el.tag == _W + "p":
            text, style = _docx_para(el)
            if text:
                lvl = _heading_level(style)
                out.line(("#" * lvl + " " + text) if lvl else text)
                out.line()
        elif el.tag == _W + "tbl":
            rows = _docx_table(el)
            if rows:
                out.line(md_table(rows))
                out.line()
        el.clear()


# ── Excel (xlsx / xlsm / xls) ──────────────────────────────────────────────

def extract_xlsx(data: bytes, out: Out, ext: str = "xlsx") -> None:
    zf = open_zip(data, ext, out.budget)
    if "xl/workbook.xml" not in zf.namelist():
        raise _mismatch(ext)
    zf.close()
    try:
        import openpyxl
    except ImportError:  # pragma: no cover
        raise AttachmentError(415, "Excel support needs openpyxl on the hub") from None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True,
                                        keep_vba=False, keep_links=False)
    except Exception:
        raise _mismatch(ext, "; it could not be read") from None
    try:
        sheets = wb.worksheets
        for ws in sheets[:SHEETS_MAX]:
            rows: list[list[str]] = []
            notes: list[str] = []
            wide = False
            for r, row in enumerate(ws.iter_rows(values_only=True)):
                if r % 200 == 0:
                    out.budget.check()
                if r >= ROWS_MAX:
                    notes.append(f"[rows after {ROWS_MAX:,} not shown]")
                    break
                vals = list(row)
                if len(vals) > COLS_MAX:
                    wide = wide or any(v is not None for v in vals[COLS_MAX:])
                    vals = vals[:COLS_MAX]
                rows.append([_cell(v) for v in vals])
            if wide:
                notes.append(f"[columns after {COLS_MAX} not shown]")
            _sheet_block(out, ws.title, rows, notes)
        _sheet_count_note(out, len(sheets))
    finally:
        wb.close()


def extract_xls(data: bytes, out: Out) -> None:
    if not data.startswith(_OLE_MAGIC) or not (
            "Workbook".encode("utf-16-le") in data or "Book".encode("utf-16-le") in data):
        raise _mismatch("xls")
    try:
        import xlrd
    except ImportError:  # pragma: no cover
        raise AttachmentError(415, "xls support needs xlrd on the hub") from None
    try:
        book = xlrd.open_workbook(file_contents=data, on_demand=True,
                                  logfile=io.StringIO())
    except Exception:
        raise _mismatch("xls", "; it could not be read") from None
    try:
        total = book.nsheets
        for si in range(min(total, SHEETS_MAX)):
            out.budget.check()
            sh = book.sheet_by_index(si)
            notes: list[str] = []
            nrows, ncols = sh.nrows, sh.ncols
            if nrows > ROWS_MAX:
                notes.append(f"[rows after {ROWS_MAX:,} not shown]")
            if ncols > COLS_MAX:
                notes.append(f"[columns after {COLS_MAX} not shown]")
            rows = []
            for r in range(min(nrows, ROWS_MAX)):
                if r % 200 == 0:
                    out.budget.check()
                row = []
                for c in range(min(ncols, COLS_MAX)):
                    cell = sh.cell(r, c)
                    if cell.ctype == xlrd.XL_CELL_DATE:
                        try:
                            v = _cell(xlrd.xldate_as_datetime(cell.value, book.datemode))
                        except Exception:
                            v = _cell(cell.value)
                    elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                        v = _cell(bool(cell.value))
                    elif cell.ctype == xlrd.XL_CELL_ERROR:
                        v = "#ERROR"
                    elif cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                        v = ""
                    else:
                        v = _cell(cell.value)
                    row.append(v)
                rows.append(row)
            _sheet_block(out, sh.name, rows, notes)
            book.unload_sheet(si)
        _sheet_count_note(out, total)
    finally:
        book.release_resources()


# ── OpenDocument (odt / ods / odp) ─────────────────────────────────────────

_ODF_NS = {
    "office": "urn:oasis:names:tc:opendocument:xmlns:office:1.0",
    "text": "urn:oasis:names:tc:opendocument:xmlns:text:1.0",
    "table": "urn:oasis:names:tc:opendocument:xmlns:table:1.0",
    "draw": "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0",
    "presentation": "urn:oasis:names:tc:opendocument:xmlns:presentation:1.0",
}


def _q(prefix: str, local: str) -> str:
    return "{" + _ODF_NS[prefix] + "}" + local


_ODF_MIME = {"odt": "application/vnd.oasis.opendocument.text",
             "ods": "application/vnd.oasis.opendocument.spreadsheet",
             "odp": "application/vnd.oasis.opendocument.presentation"}


def _odf_inline(el) -> str:
    """Text of a text:p / text:h with text:s, text:tab, text:line-break;
    annotations (comments) skipped."""
    parts: list[str] = []

    def walk(node):
        if node.tag == _q("office", "annotation"):
            return
        if node.text:
            parts.append(node.text)
        for ch in node:
            t = ch.tag
            if t == _q("text", "s"):
                parts.append(" " * min(int(ch.get(_q("text", "c"), "1") or 1), 100))
            elif t == _q("text", "tab"):
                parts.append("\t")
            elif t == _q("text", "line-break"):
                parts.append("\n")
            else:
                walk(ch)
            if ch.tail:
                parts.append(ch.tail)

    walk(el)
    return "".join(parts).strip()


def _odf_paras(el) -> str:
    """All paragraph text below `el`, one paragraph per line."""
    out = []
    for node in el.iter():
        if node.tag in (_q("text", "p"), _q("text", "h")):
            t = _odf_inline(node)
            if t:
                out.append(t)
    return "\n".join(out)


def _rep(el, attr: str) -> int:
    try:
        return max(1, int(el.get(_q("table", attr), "1") or 1))
    except ValueError:
        return 1


def _odf_table_rows(tbl, budget: Budget, limit_rows: int = ROWS_MAX,
                    limit_cols: int = COLS_MAX) -> tuple[list[list[str]], list[str]]:
    """Rows of a table:table, expanding *-repeated attributes LAZILY so a
    million repeated empty rows/cells never materialise."""
    rows: list[list[str]] = []
    notes: list[str] = []
    pending_empty_rows = 0
    wide = False
    row_els = [r for r in tbl.iter(_q("table", "table-row"))]
    for n, tr in enumerate(row_els):
        if n % 200 == 0:
            budget.check()
        cells: list[str] = []
        pending_empty = 0
        for tc in tr:
            if tc.tag not in (_q("table", "table-cell"), _q("table", "covered-table-cell")):
                continue
            rep = _rep(tc, "number-columns-repeated")
            text = _odf_paras(tc)
            if not text:
                pending_empty += rep
                continue
            if len(cells) + pending_empty >= limit_cols:
                wide = True
                break
            cells.extend([""] * pending_empty)
            pending_empty = 0
            for _ in range(rep):
                if len(cells) >= limit_cols:
                    wide = True
                    break
                cells.append(text)
        rrep = _rep(tr, "number-rows-repeated")
        if not cells:
            pending_empty_rows += rrep
            continue
        for _ in range(pending_empty_rows):
            if len(rows) >= limit_rows:
                break
            rows.append([])
        pending_empty_rows = 0
        for _ in range(min(rrep, 10_000)):
            if len(rows) >= limit_rows:
                notes.append(f"[rows after {limit_rows:,} not shown]")
                break
            rows.append(list(cells))
        if len(rows) >= limit_rows and notes:
            break
    if wide:
        notes.append(f"[columns after {limit_cols} not shown]")
    return rows, notes


def _odf_root(data: bytes, ext: str, out: Out):
    zf = open_zip(data, ext, out.budget)
    mt = (_read(zf, "mimetype") or b"").decode("ascii", "replace").strip()
    if mt and mt != _ODF_MIME[ext]:
        raise _mismatch(ext)
    content = _read(zf, "content.xml")
    if content is None:
        raise _mismatch(ext)
    root = _xml(content)
    body = root.find(_q("office", "body"))
    if body is None:
        raise _mismatch(ext)
    return body


def extract_odt(data: bytes, out: Out) -> None:
    body = _odf_root(data, "odt", out)
    text = body.find(_q("office", "text"))
    if text is None:
        raise _mismatch("odt")

    def block(el, list_depth=0):
        out.budget.check()
        t = el.tag
        if t == _q("text", "h"):
            try:
                lvl = int(el.get(_q("text", "outline-level"), "1") or 1)
            except ValueError:
                lvl = 1
            s = _odf_inline(el)
            if s:
                out.line("#" * max(1, min(lvl, 6)) + " " + s)
                out.line()
        elif t == _q("text", "p"):
            s = _odf_inline(el)
            if s:
                out.line(s)
                out.line()
        elif t == _q("text", "list"):
            for item in el:
                if item.tag in (_q("text", "list-item"), _q("text", "list-header")):
                    for ch in item:
                        if ch.tag == _q("text", "list"):
                            block(ch, list_depth + 1)
                        else:
                            s = _odf_paras(ch)
                            if s:
                                out.line("  " * list_depth + "- " + s.replace("\n", " "))
            if list_depth == 0:
                out.line()
        elif t == _q("table", "table"):
            rows, notes = _odf_table_rows(el, out.budget)
            rows = _trim_grid(rows)
            if rows:
                out.line(md_table(rows))
            for n in notes:
                out.line(n)
            out.line()
        elif t in (_q("text", "section"), _q("text", "soft-page-break")) or len(el):
            for ch in el:
                block(ch, list_depth)

    for el in text:
        block(el)


def extract_ods(data: bytes, out: Out) -> None:
    body = _odf_root(data, "ods", out)
    sheet_root = body.find(_q("office", "spreadsheet"))
    if sheet_root is None:
        raise _mismatch("ods")
    tables = sheet_root.findall(_q("table", "table"))
    for tbl in tables[:SHEETS_MAX]:
        rows, notes = _odf_table_rows(tbl, out.budget)
        _sheet_block(out, tbl.get(_q("table", "name"), "Sheet"), rows, notes)
    _sheet_count_note(out, len(tables))


def extract_odp(data: bytes, out: Out) -> None:
    body = _odf_root(data, "odp", out)
    pres = body.find(_q("office", "presentation"))
    if pres is None:
        raise _mismatch("odp")
    for n, page in enumerate(pres.findall(_q("draw", "page")), 1):
        out.budget.check()
        out.line(f"## Slide {n}")
        notes = page.find(_q("presentation", "notes"))
        for frame in page:
            if frame is notes:
                continue
            s = _odf_paras(frame)
            if s:
                out.line(s)
        if notes is not None:
            s = _odf_paras(notes)
            if s:
                out.line("Notes: " + s.replace("\n", " "))
        out.line()


# ── PowerPoint (pptx) ──────────────────────────────────────────────────────

_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def _rels(zf, path: str) -> dict:
    """{rId: (target path, type)} for a part's .rels file."""
    d, base = posixpath.split(path)
    raw = _read(zf, posixpath.join(d, "_rels", base + ".rels"))
    if raw is None:
        return {}
    out = {}
    for rel in _xml(raw).findall(_REL + "Relationship"):
        tgt = rel.get("Target", "")
        if rel.get("TargetMode") == "External":
            continue
        full = posixpath.normpath(tgt.lstrip("/") if tgt.startswith("/")
                                  else posixpath.join(d, tgt))
        out[rel.get("Id")] = (full, rel.get("Type", ""))
    return out


def _a_paras(root, skip_ph=()) -> list[str]:
    lines = []
    for sp in root.iter():
        if sp.tag not in (_P + "sp", _P + "graphicFrame"):
            continue
        ph = sp.find(f"{_P}nvSpPr/{_P}nvPr/{_P}ph")
        if ph is not None and ph.get("type") in skip_ph:
            continue
        for p in sp.iter(_A + "p"):
            s = "".join((t.text or "") if t.tag == _A + "t" else "\n"
                        for t in p.iter() if t.tag in (_A + "t", _A + "br")).strip()
            if s:
                lines.append(s)
    return lines


def extract_pptx(data: bytes, out: Out) -> None:
    zf = open_zip(data, "pptx", out.budget)
    names = set(zf.namelist())
    if "ppt/presentation.xml" not in names:
        raise _mismatch("pptx")
    pres = _xml(_read(zf, "ppt/presentation.xml"))
    rels = _rels(zf, "ppt/presentation.xml")
    slides = []
    lst = pres.find(_P + "sldIdLst")
    for sid in (() if lst is None else lst):
        rid = sid.get(_R + "id")
        if rid in rels and rels[rid][0] in names:
            slides.append(rels[rid][0])
    if not slides:   # fall back to file order slide1, slide2, …
        slides = sorted((n for n in names if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                        key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
    for n, path in enumerate(slides, 1):
        out.budget.check()
        out.line(f"## Slide {n}")
        root = _xml(_read(zf, path) or b"<x/>")
        for s in _a_paras(root):
            out.line(s)
        for tgt, typ in _rels(zf, path).values():
            if typ.endswith("/notesSlide") and tgt in names:
                notes = _a_paras(_xml(_read(zf, tgt) or b"<x/>"),
                                 skip_ph=("sldNum", "sldImg", "hdr", "ftr", "dt"))
                if notes:
                    out.line("Notes: " + " ".join(notes))
        out.line()


# ── EPUB ───────────────────────────────────────────────────────────────────

_OPF = "{http://www.idpf.org/2007/opf}"
_CONTAINER = "{urn:oasis:names:tc:opendocument:xmlns:container}"
_BLOCK_TAGS = {"p", "div", "li", "tr", "br", "section", "article", "blockquote",
               "pre", "dt", "dd", "figcaption", "table", "ul", "ol", "hr"}


class _HtmlText(HTMLParser):
    """XHTML -> text: headings as '#', block tags as newlines, script/style/
    nav skipped. HTMLParser never expands DTD entities (only the fixed HTML
    set), so a DOCTYPE in XHTML is harmless; <!ENTITY was refused earlier."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0
        self.heading = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower().split(":")[-1]
        if tag in ("script", "style", "nav", "head"):
            self.skip += 1
        elif re.fullmatch(r"h[1-6]", tag):
            self.heading = int(tag[1])
            self.parts.append("\n\n" + "#" * self.heading + " ")
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" ")

    def handle_startendtag(self, tag, attrs):
        if tag.lower() in ("br", "hr"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        tag = tag.lower().split(":")[-1]
        if tag in ("script", "style", "nav", "head"):
            self.skip = max(0, self.skip - 1)
        elif re.fullmatch(r"h[1-6]", tag):
            self.heading = 0
            self.parts.append("\n\n")
        elif tag in _BLOCK_TAGS:
            self.parts.append("\n")

    def handle_data(self, data):
        if self.skip:
            return
        if self.heading:
            data = " ".join(data.split())
            if data:
                self.parts.append(data + " ")
            return
        self.parts.append(re.sub(r"[ \t\r\n]+", " ", data))

    def text(self) -> str:
        lines = [ln.strip() for ln in "".join(self.parts).split("\n")]
        return _tidy("\n".join(lines))


def extract_epub(data: bytes, out: Out) -> None:
    zf = open_zip(data, "epub", out.budget)
    container = _read(zf, "META-INF/container.xml")
    if container is None:
        raise _mismatch("epub")
    rf = _xml(container).find(f"{_CONTAINER}rootfiles/{_CONTAINER}rootfile")
    opf_path = (rf.get("full-path") if rf is not None else "") or ""
    opf_raw = _read(zf, opf_path) if opf_path else None
    if opf_raw is None:
        raise _mismatch("epub", "; it has no package (OPF) file")
    opf = _xml(opf_raw)
    opf_dir = posixpath.dirname(opf_path)
    manifest = {}
    man = opf.find(_OPF + "manifest")
    for item in (() if man is None else man):
        href = item.get("href") or ""
        manifest[item.get("id")] = (posixpath.normpath(posixpath.join(opf_dir, href)),
                                    item.get("media-type", ""))
    title_el = opf.find(f"{_OPF}metadata/{{http://purl.org/dc/elements/1.1/}}title")
    title = (title_el.text or "").strip() if title_el is not None else ""
    if title:
        out.line("# " + title)
        out.line()
    seen = set()
    spine = opf.find(_OPF + "spine")
    for ref in (() if spine is None else spine):
        out.budget.check()
        item = manifest.get(ref.get("idref"))
        if not item or item[0] in seen:
            continue
        seen.add(item[0])
        if "html" not in item[1] and not item[0].lower().endswith(_HTML_SUFFIXES):
            continue
        raw = _read(zf, item[0])
        if raw is None:
            continue
        p = _HtmlText()
        try:
            p.feed(raw.decode("utf-8", errors="replace"))
            p.close()
        except Exception:
            continue
        text = p.text()
        if text:
            out.line(text)
            out.line()


# ── RTF (stdlib; port of riko/reading/extractors/rtf.py's approach) ───────

_RTF_DROP = re.compile(
    r"{\\(?:footnote|header|footer|headerl|headerr|headerf|footerl|footerf|"
    r"footnote[ld]|stylesheet|colortbl|info|fonts?tbl|generator|listtable|"
    r"listoverridetable|pict|themedata|colorschememapping|latentstyles|"
    r"xmlnstbl|datastore|rsidtbl|mmathPr|wgrffmtfilter\w*|filetbl)\b")

# destinations whose whole group is ignored when they open a group
_RTF_DESTS = frozenset("""aftncn aftnsep aftnsepc annotation atnauthor atndate atnicn atnid
atnparent atnref atntime atrfend atrfstart author background bkmkend bkmkstart blipuid
buptim category colorschememapping colortbl comment company creatim datafield datastore
defchp defpap do doccomm docvar dptxbxtext ebcend ebcstart factoidname falt fchars ffdeftext
ffentrymcr ffexitmcr ffformat ffhelptext ffl ffname ffstattext fldinst fldtype fname
fontemb fontfile fonttbl footer footerf footerl footerr footnote formfield ftncn ftnsep
ftnsepc g generator gridtbl header headerf headerl headerr hl hlfr hlinkbase hlloc hlsrc
hsv htmltag info keycode keywords latentstyles lchars levelnumbers leveltext lfolevel
linkval list listlevel listname listoverride listoverridetable listpicture liststylename
listtable listtext lsdlockedexcept macc maccPr mailmerge maln malnScr manager margPr mbar
mbarPr mbaseJc mbegChr mborderBox mborderBoxPr mbox mboxPr mchr mcount mctrlPr md mdeg
mdegHide mden mdiff mdPr me mendChr meqArr meqArrPr mf mfName mfPr mfunc mfuncPr mgroupChr
mgroupChrPr mgrow mhideBot mhideLeft mhideRight mhideTop mhtmltag mlim mlimloc mlimlow
mlimlowPr mlimupp mlimuppPr mm mmaddfieldname mmath mmathPict mmathPr mmaxdist mmc
mmcJc mmconnectstr mmconnectstrdata mmcPr mmcs mmdatasource mmheadersource mmmailsubject
mmodso mmodsofilter mmodsofldmpdata mmodsomappedname mmodsoname mmodsorecipdata
mmodsosort mmodsosrc mmodsotable mmodsoudl mmodsoudldata mmodsouniquetag mmPr mmquery
mmr mnary mnaryPr mnoBreak mnum mobjDist moMath moMathPara moMathParaPr mopEmu mphant
mphantPr mplcHide mpos mr mrad mradPr mrPr msepChr mshow mshp msPre msPrePr msSub
msSubPr msSubSup msSubSupPr msSup msSupPr mstrikeBLTR mstrikeH mstrikeTLBR mstrikeV msub
msubHide msup msupHide mtransp mtype mvertJc mvfmf mvfml mvtof mvtol mzeroAsc mzeroDesc
mzeroWid nesttableprops nextfile nonesttables objalias objclass objdata object objname
objsect objtime oldcprops oldpprops oldsprops oldtprops oleclsid operator panose password
passwordhash pgp pgptbl picprop pict pn pnseclvl pntext pntxta pntxtb printim private
propname protend protstart protusertbl pxe result revtbl revtim rsidtbl rxe shp shpgrp
shpinst shppict shprslt shptxt sn sp staticval stylesheet subject sv svb tc template
themedata title txe ud upr userprops wgrffmtfilter windowcaption writereservation
writereservhash xe xform xmlattrname xmlattrvalue xmlclose xmlname xmlnstbl
xmlopen""".split())

_RTF_SPECIAL = {"par": "\n", "sect": "\n\n", "page": "\n\n", "line": "\n", "tab": "\t",
                "emdash": "\u2014", "endash": "\u2013", "emspace": "\u2003",
                "enspace": "\u2002", "qmspace": "\u2005", "bullet": "\u2022",
                "lquote": "\u2018", "rquote": "\u2019", "ldblquote": "\u201c",
                "rdblquote": "\u201d", "row": "\n", "cell": " | ", "nestcell": " | ",
                "~": "\u00a0", "-": "", "_": "\u2011"}

_RTF_TOKEN = re.compile(
    r"\\([a-z]{1,32})(-?\d{1,10})?[ ]?|\\'([0-9a-f]{2})|\\([^a-z])|([{}])|[\r\n]+|(.)",
    re.IGNORECASE | re.DOTALL)


def _rtf_drop_groups(rtf: str) -> str:
    """Balanced-brace removal of every dropped destination group."""
    out: list[str] = []
    i, n = 0, len(rtf)
    while i < n:
        m = _RTF_DROP.match(rtf, i)
        if m:
            depth, j = 1, i + 1
            while j < n and depth:
                c = rtf[j]
                if c == "\\":
                    j += 1
                elif c == "{":
                    depth += 1
                elif c == "}":
                    depth -= 1
                j += 1
            i = j
            continue
        nxt = rtf.find("{", i + 1)
        if nxt < 0:
            out.append(rtf[i:])
            break
        out.append(rtf[i:nxt])
        i = nxt
    return "".join(out)


def rtf_to_text(rtf: str, budget: Budget | None = None) -> str:
    """Plain text from RTF: groups, \\uN (with \\ucN skip), \\'hh in the
    document's ANSI code page, ignorable destinations dropped."""
    m = re.search(r"\\ansicpg(\d+)", rtf[:4096])
    codepage = f"cp{m.group(1)}" if m else "cp1252"
    try:
        "".encode(codepage)
    except LookupError:
        codepage = "cp1252"
    rtf = _rtf_drop_groups(rtf)
    stack: list[tuple[int, bool]] = []
    ignorable = False
    ucskip = 1
    curskip = 0
    out: list[str] = []
    hexbuf = bytearray()

    def flush_hex():
        if hexbuf:
            out.append(bytes(hexbuf).decode(codepage, errors="replace"))
            hexbuf.clear()

    for n, match in enumerate(_RTF_TOKEN.finditer(rtf)):
        if budget is not None and n % 50_000 == 0:
            budget.check()
        word, arg, hexc, char, brace, tchar = match.groups()
        if hexc is None:
            flush_hex()
        if brace:
            curskip = 0
            if brace == "{":
                stack.append((ucskip, ignorable))
            elif stack:
                ucskip, ignorable = stack.pop()
        elif char:
            curskip = 0
            if char == "*":
                ignorable = True
            elif not ignorable:
                if char in "{}\\":
                    out.append(char)
                else:
                    out.append(_RTF_SPECIAL.get(char, ""))
        elif word:
            curskip = 0
            if word in _RTF_DESTS:
                ignorable = True
            elif ignorable:
                pass
            elif word in _RTF_SPECIAL:
                out.append(_RTF_SPECIAL[word])
            elif word == "uc":
                ucskip = int(arg or 1)
            elif word == "u":
                c = int(arg or 0)
                if c < 0:
                    c += 0x10000
                try:
                    out.append(chr(c))
                except ValueError:
                    pass
                curskip = ucskip
        elif hexc:
            if curskip > 0:
                curskip -= 1
            elif not ignorable:
                hexbuf.append(int(hexc, 16))
        elif tchar:
            if curskip > 0:
                curskip -= 1
            elif not ignorable:
                out.append(tchar)
    flush_hex()
    return "".join(out)


def extract_rtf(data: bytes, out: Out) -> None:
    text = rtf_to_text(data.decode("latin-1"), out.budget)
    lines = [re.sub(r" +", " ", ln).strip() for ln in text.split("\n")]
    out.add(_tidy("\n".join(lines)))


# ── legacy binaries: doc (antiword, fallback catdoc) / ppt fallback (catppt) ─

def _which(name: str) -> str | None:
    return shutil.which(name)


def _run(argv: list[str], timeout: float):
    """THE subprocess call (tests monkeypatch it): argv list, never a shell,
    no stdin, captured output, a timeout."""
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                          timeout=timeout, shell=False, check=False,
                          env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                               "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"})


def _converters(ext: str) -> list[tuple[str, list[str]]]:
    if ext == "doc":
        return [("antiword", ["-m", "UTF-8.txt", "-w", "0"]),
                ("catdoc", ["-d", "utf-8", "-w"])]
    return [("catppt", ["-d", "utf-8"])]


def convert_legacy(data: bytes, ext: str, budget: Budget,
                   prior: list[str] | None = None) -> str:
    """Text of a .doc/.ppt via the first installed converter that works.
    The input is written into a private (0700) temp dir that is removed
    afterwards; only fixed argv + that path reach the binary. `prior` are
    earlier failures (the native .ppt reader) kept for the 422 message;
    with them, a missing converter is a 422 rather than a 415."""
    stream = "WordDocument" if ext == "doc" else "PowerPoint Document"
    if stream.encode("utf-16-le") not in data:
        raise _mismatch(ext)
    tools = [(name, args, _which(name)) for name, args in _converters(ext)]
    installed = [(n, a, b) for n, a, b in tools if b]
    errors = list(prior or [])
    if not installed:
        if errors:
            raise AttachmentError(422, f"could not read the .{ext} file "
                                       f"({'; '.join(errors)})")
        raise AttachmentError(415, f"this .{ext} file needs antiword on the hub, "
                                   "which is not installed")
    with tempfile.TemporaryDirectory(prefix="riko-doc-") as tmp:
        os.chmod(tmp, 0o700)
        src = os.path.join(tmp, "input." + ext)
        with open(src, "wb") as fh:
            fh.write(data)
        for name, args, binary in installed:
            budget.check()
            left = max(1.0, min(CONVERTER_TIMEOUT_S, budget.deadline - time.monotonic()))
            try:
                res = _run([binary, *args, src], left)
            except subprocess.TimeoutExpired:
                raise AttachmentError(422, f"{name} took too long to read the "
                                           "document") from None
            except OSError as e:
                errors.append(f"{name}: {e.strerror or e}")
                continue
            stdout = res.stdout or b""
            if isinstance(stdout, str):
                stdout = stdout.encode("utf-8", "replace")
            text = stdout.decode("utf-8", errors="replace")
            if res.returncode == 0 and text.strip():
                return text
            err = res.stderr or b""
            if isinstance(err, bytes):
                err = err.decode("utf-8", "replace")
            errors.append(f"{name}: {(err.strip().splitlines() or ['no text'])[-1][:120]}")
    raise AttachmentError(422, f"could not read the .{ext} file ({'; '.join(errors)})")


# ── native .ppt ([MS-PPT] record tree inside the OLE2 file) ───────────────
#
# catppt (catdoc 0.95) prints nothing for many real .ppt files, so the text
# is read here: the 'PowerPoint Document' stream is a tree of records with an
# 8-byte header (recVer:4 | recInstance:12 as u16, recType u16, recLen u32;
# recVer 0xF = container). Slides are found through the persist directory
# (Current User -> UserEditAtom chain -> PersistDirectoryAtom) and the
# DocumentContainer's SlideListWithText (instance 0 = slides, 2 = notes), so
# masters, layouts and stale fast-save copies are never read. A file without a
# usable persist directory falls back to every slide container in stream order.

PPT_RECORDS_MAX = 500_000          # records walked in one file
PPT_DEPTH_MAX = 32                 # container nesting
PPT_EDITS_MAX = 1_000              # UserEditAtom chain length

_RT_DOCUMENT = 0x03E8
_RT_SLIDE = 0x03EE
_RT_SLIDE_ATOM = 0x03EF
_RT_NOTES = 0x03F0
_RT_SLIDE_PERSIST = 0x03F3
_RT_MAIN_MASTER = 0x03F8
_RT_TEXT_HEADER = 0x0F9F
_RT_TEXT_CHARS = 0x0FA0
_RT_TEXT_BYTES = 0x0FA8
_RT_SLWT = 0x0FF0
_RT_USER_EDIT = 0x0FF5
_RT_CURRENT_USER = 0x0FF6
_RT_PERSIST_DIR = 0x1772

_TT_NOTES = 2                      # TextHeaderAtom.textType
_PPT_BOILERPLATE = frozenset(s.casefold() for s in (
    "Click to edit Master title style", "Click to edit Master subtitle style",
    "Click to edit Master text styles", "Click to edit the outline text format",
    "Second level", "Third level", "Fourth level", "Fifth level",
    "Sixth Outline Level", "Seventh Outline Level", "Eighth Outline Level",
    "Ninth Outline Level", "Click to add title", "Click to add text",
    "Click to add subtitle", "Click to add notes", "Click to edit the notes format",
    "<header>", "<footer>", "<date/time>", "<number>", "<#>", "*"))


class _PptBroken(Exception):
    """Internal: the PowerPoint record tree is damaged (a 422 reason)."""


class _PptWalker:
    """Bounds-checked [MS-PPT] record reader over one stream."""

    def __init__(self, stream: bytes, budget: Budget):
        self.s = stream
        self.budget = budget
        self.count = 0

    def header(self, off: int, end: int) -> tuple[int, int, int, int]:
        """(recVer, recInstance, recType, recLen) of the record at `off`,
        which must lie fully inside [off, end)."""
        if off + 8 > end:
            raise _PptBroken("record header past the end of its container")
        vi, rtype, rlen = int.from_bytes(self.s[off:off + 2], "little"), \
            int.from_bytes(self.s[off + 2:off + 4], "little"), \
            int.from_bytes(self.s[off + 4:off + 8], "little")
        if rlen > end - off - 8:
            raise _PptBroken(f"record length {rlen:,} runs past the end of the stream")
        self.count += 1
        if self.count > PPT_RECORDS_MAX:
            raise AttachmentError(413, "the presentation has too many records "
                                       f"(> {PPT_RECORDS_MAX:,})")
        if self.count % 2_000 == 0:
            self.budget.check()
        return vi & 0xF, vi >> 4, rtype, rlen

    def children(self, start: int, end: int):
        """(ver, inst, type, body_offset, length) of each record in [start, end)."""
        off = start
        while off < end:
            ver, inst, rtype, rlen = self.header(off, end)
            yield ver, inst, rtype, off + 8, rlen
            off += 8 + rlen

    def record_at(self, off: int):
        if not 0 <= off <= len(self.s) - 8:
            raise _PptBroken("an offset points outside the stream")
        ver, inst, rtype, rlen = self.header(off, len(self.s))
        return ver, inst, rtype, off + 8, rlen

    def u32(self, off: int) -> int:
        if off + 4 > len(self.s):
            raise _PptBroken("an atom is shorter than its fields")
        return int.from_bytes(self.s[off:off + 4], "little")

    def texts(self, start: int, end: int, depth: int = 0,
              ttype: int | None = None, skip_notes: bool = False):
        """(textType, text) of every TextCharsAtom / TextBytesAtom below
        [start, end), in stream order; nested containers are walked."""
        if depth > PPT_DEPTH_MAX:
            raise AttachmentError(422, "the document is nested too deeply")
        for ver, inst, rtype, body, rlen in self.children(start, end):
            if ver == 0xF:
                yield from self.texts(body, body + rlen, depth + 1, ttype, skip_notes)
            elif rtype == _RT_TEXT_HEADER and rlen >= 4:
                ttype = self.u32(body)
            elif rtype in (_RT_TEXT_CHARS, _RT_TEXT_BYTES):
                if skip_notes and ttype == _TT_NOTES:
                    continue
                raw = self.s[body:body + rlen]
                if rtype == _RT_TEXT_CHARS:
                    txt = raw[: rlen - rlen % 2].decode("utf-16-le", "replace")
                else:
                    txt = raw.decode("latin-1")
                yield ttype, txt


def _ppt_lines(text: str) -> list[str]:
    """Paragraphs of one text atom ('\\r' = paragraph, '\\v' = line break),
    control characters dropped, master boilerplate removed."""
    text = text.replace("\x0b", "\n").replace("\r", "\n")
    text = re.sub(r"[\x00-\x08\x0c\x0e-\x1f\ufffe\uffff]", "", text)
    lines = []
    for ln in text.split("\n"):
        ln = re.sub(r"[ \t]+", " ", ln).strip()
        if ln and ln.casefold() not in _PPT_BOILERPLATE:
            lines.append(ln)
    return lines


def _ppt_persist_map(w: _PptWalker, current_user: bytes | None) -> tuple[dict, int] | None:
    """persistId -> stream offset, plus the DocumentContainer's persist id,
    from the newest UserEditAtom back along its chain; None when the file
    has no usable Current User / edit chain (the caller falls back)."""
    if not current_user or len(current_user) < 20:
        return None
    if int.from_bytes(current_user[2:4], "little") != _RT_CURRENT_USER:
        return None
    off = int.from_bytes(current_user[16:20], "little")
    pmap: dict[int, int] = {}
    doc_ref = None
    seen = set()
    while off and len(seen) < PPT_EDITS_MAX:
        if off in seen:
            raise _PptBroken("the edit chain loops")
        seen.add(off)
        _v, _i, rtype, body, rlen = w.record_at(off)
        if rtype != _RT_USER_EDIT or rlen < 20:
            return None
        if doc_ref is None:
            doc_ref = w.u32(body + 16)
        last, pdir = w.u32(body + 8), w.u32(body + 12)
        _v, _i, rtype, pbody, plen = w.record_at(pdir)
        if rtype != _RT_PERSIST_DIR:
            return None
        p, pend = pbody, pbody + plen
        while p + 4 <= pend:
            if len(pmap) % 5_000 == 4_999:
                w.budget.check()
            word = w.u32(p)
            first, n = word & 0xFFFFF, word >> 20
            p += 4
            if p + 4 * n > pend:
                raise _PptBroken("the persist directory runs past its record")
            for k in range(n):
                pmap.setdefault(first + k, w.u32(p + 4 * k))   # newest edit wins
            p += 4 * n
        off = last
    if doc_ref is None or doc_ref not in pmap:
        return None
    return pmap, doc_ref


def _ppt_slides(w: _PptWalker, current_user: bytes | None):
    """[(slide texts, notes texts)] in presentation order, or None when the
    persist structures are missing (the caller then reads stream order)."""
    found = _ppt_persist_map(w, current_user)
    if found is None:
        return None
    pmap, doc_ref = found
    _v, _i, rtype, dbody, dlen = w.record_at(pmap[doc_ref])
    if rtype != _RT_DOCUMENT:
        return None
    slides: list[dict] = []           # {"ref", "outline": [...]}
    notes_by_id: dict[int, int] = {}  # notes slideId -> persist ref
    for ver, inst, rtype, body, rlen in w.children(dbody, dbody + dlen):
        if rtype != _RT_SLWT or ver != 0xF or inst not in (0, 2):
            continue
        cur = None
        ttype = None
        for _v2, _i2, rt2, b2, l2 in w.children(body, body + rlen):
            if rt2 == _RT_SLIDE_PERSIST and l2 >= 16:
                ref, slide_id = w.u32(b2), w.u32(b2 + 12)
                if inst == 2:
                    notes_by_id[slide_id] = ref
                    cur = None
                else:
                    cur = {"ref": ref, "outline": []}
                    slides.append(cur)
            elif cur is not None and rt2 == _RT_TEXT_HEADER and l2 >= 4:
                ttype = w.u32(b2)
            elif cur is not None and rt2 in (_RT_TEXT_CHARS, _RT_TEXT_BYTES):
                raw = w.s[b2:b2 + l2]
                txt = (raw[: l2 - l2 % 2].decode("utf-16-le", "replace")
                       if rt2 == _RT_TEXT_CHARS else raw.decode("latin-1"))
                cur["outline"].append((ttype, txt))
    result = []
    for sl in slides:
        texts = list(sl["outline"])
        notes: list = []
        off = pmap.get(sl["ref"])
        if off is not None:
            _v, _i, rtype, body, rlen = w.record_at(off)
            if rtype == _RT_SLIDE:
                texts += list(w.texts(body, body + rlen, skip_notes=True))
                for _v2, _i2, rt2, b2, l2 in w.children(body, body + rlen):
                    if rt2 == _RT_SLIDE_ATOM and l2 >= 20:
                        nref = notes_by_id.get(w.u32(b2 + 16))
                        noff = pmap.get(nref) if nref is not None else None
                        if noff is not None:
                            _v3, _i3, rt3, b3, l3 = w.record_at(noff)
                            if rt3 == _RT_NOTES:
                                notes = [t for tt, t in w.texts(b3, b3 + l3)
                                         if tt in (None, _TT_NOTES)]
                        break
        result.append(([t for _tt, t in texts], notes))
    return result


def _ppt_stream_order(w: _PptWalker) -> list[str]:
    """Fallback: text of every slide container (and the slides' outline
    list) in stream order; masters and notes are skipped."""
    out: list[str] = []

    def walk(start, end, depth):
        if depth > PPT_DEPTH_MAX:
            raise AttachmentError(422, "the document is nested too deeply")
        for ver, inst, rtype, body, rlen in w.children(start, end):
            if rtype in (_RT_SLIDE, _RT_SLWT) and ver == 0xF and not (
                    rtype == _RT_SLWT and inst != 0):
                out.extend(t for _tt, t in w.texts(body, body + rlen, depth + 1,
                                                    skip_notes=True))
            elif ver == 0xF and rtype not in (_RT_MAIN_MASTER, _RT_NOTES):
                walk(body, body + rlen, depth + 1)
    walk(0, len(w.s), 0)
    return out


def ppt_text(stream: bytes, current_user: bytes | None, out: Out) -> bool:
    """Write the text of a 'PowerPoint Document' stream into `out` as
    `## Slide N` blocks (presentation order) or, without a usable persist
    directory, one block in stream order. Exact repeats within a slide are
    dropped. Returns False when no text was found; raises _PptBroken."""
    w = _PptWalker(stream, out.budget)
    slides = _ppt_slides(w, current_user)
    if slides is not None and any(t or n for t, n in slides):
        wrote = False
        for n, (texts, notes) in enumerate(slides, 1):
            lines = list(dict.fromkeys(ln for t in texts for ln in _ppt_lines(t)))
            note_lines = list(dict.fromkeys(ln for t in notes for ln in _ppt_lines(t)))
            out.line(f"## Slide {n}")
            for ln in lines:
                out.line(ln)
            if note_lines:
                out.line("Notes: " + " ".join(note_lines))
            out.line()
            wrote = wrote or bool(lines or note_lines)
        return wrote
    w.count = 0
    lines = list(dict.fromkeys(ln for t in _ppt_stream_order(w) for ln in _ppt_lines(t)))
    for ln in lines:
        out.line(ln)
    return bool(lines)


def _ppt_damaged() -> AttachmentError:
    return AttachmentError(422, "could not read the .ppt file (its OLE2 container "
                                "is damaged or truncated)")


def extract_ppt(data: bytes, out: Out) -> None:
    """Native reader first; catppt only when it finds no text (or the
    record tree is damaged and catppt happens to be installed)."""
    try:
        import olefile
    except ImportError:  # pragma: no cover
        olefile = None
    reason = "the native reader is unavailable (olefile missing)"
    if olefile is not None:
        try:
            ole = olefile.OleFileIO(io.BytesIO(data))
        except Exception:
            raise _ppt_damaged() from None
        try:
            if not ole.exists("PowerPoint Document"):
                raise _mismatch("ppt")
            stream = ole.openstream("PowerPoint Document").read()
            cur = (ole.openstream("Current User").read(4096)
                   if ole.exists("Current User") else None)
        except AttachmentError:
            raise
        except Exception:
            raise _ppt_damaged() from None
        finally:
            ole.close()
        mark = len(out.parts), out.n
        try:
            if ppt_text(stream, cur, out):
                return
            reason = "no text in the slides"
        except _PptBroken as e:
            reason = f"damaged slide records: {e}"
        del out.parts[mark[0]:]
        out.n = mark[1]
    text = convert_legacy(data, "ppt", out.budget, prior=[reason])
    lines = [ln.rstrip() for ln in text.replace("\r", "\n").split("\n")]
    out.add(_tidy("\n".join(lines)))


def extract_legacy(data: bytes, out: Out, ext: str) -> None:
    if ext == "ppt":
        extract_ppt(data, out)
        return
    text = convert_legacy(data, ext, out.budget)
    lines = [ln.rstrip() for ln in text.replace("\r", "\n").split("\n")]
    out.add(_tidy("\n".join(lines)))


# ── entry point ────────────────────────────────────────────────────────────

def extract(data: bytes, ext: str, *, budget_s: float = BUDGET_S) -> str:
    """Extracted text of one document, at most TEXT_MAX chars (+ a note when
    cut). Raises AttachmentError (413/415/422)."""
    ext = (ext or "").lower().lstrip(".")
    if ext not in DOC_EXTS:
        raise AttachmentError(415, f"unsupported document type '.{ext}'")
    if len(data) > DOC_MAX:
        raise AttachmentError(413, "documents are limited to 20 MiB")
    check_magic(data, ext)
    out = Out(Budget(budget_s))
    try:
        if ext == "pdf":
            extract_pdf(data, out)
        elif ext in ("docx", "docm"):
            extract_docx(data, out, ext)
        elif ext in ("xlsx", "xlsm"):
            extract_xlsx(data, out, ext)
        elif ext == "xls":
            extract_xls(data, out)
        elif ext == "odt":
            extract_odt(data, out)
        elif ext == "ods":
            extract_ods(data, out)
        elif ext == "odp":
            extract_odp(data, out)
        elif ext == "pptx":
            extract_pptx(data, out)
        elif ext == "epub":
            extract_epub(data, out)
        elif ext == "rtf":
            extract_rtf(data, out)
        else:
            extract_legacy(data, out, ext)
    except _Full:
        pass
    except AttachmentError:
        raise
    except RecursionError:
        raise AttachmentError(422, "the document is nested too deeply") from None
    except MemoryError:
        raise AttachmentError(413, "the document is too large to read") from None
    except Exception as e:  # a parser's own error on a damaged file
        raise AttachmentError(422, f"could not read the .{ext} file "
                                   f"({type(e).__name__})") from None
    text = out.text()
    if out.full:
        return text.rstrip() + _fmt_limit_note()
    text = _tidy(text)
    if not text:
        raise AttachmentError(422, f"no text found in the .{ext} file")
    return text
