"""docx extractor: zipfile + iterparse over word/document.xml.

w:pStyle Heading* -> chapter titles; w:tbl -> "(a table follows: N rows)";
footnote refs dropped; hyperlinks concatenated; title from docProps.
"""

from __future__ import annotations

import re
import zipfile
from xml.etree import ElementTree as ET

from ._base import CODE_SKIPPED, Chapter, Extractor, para

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DC = "{http://purl.org/dc/elements/1.1/}"


def _para_parts(p_el):
    """(text, style) for one w:p: runs concatenated, footnote refs dropped."""
    style = ""
    pieces: list[str] = []
    for node in p_el.iter():
        tag = node.tag
        if tag == _W + "pStyle":
            style = node.get(_W + "val", "")
        elif tag == _W + "t":
            pieces.append(node.text or "")
        elif tag == _W + "tab":
            pieces.append(" ")
        elif tag == _W + "br":
            pieces.append(" ")
    return " ".join("".join(pieces).split()), style


def _iter_blocks(zf):
    """Yield ("h", text) / ("p", text) items, streaming document.xml."""
    with zf.open("word/document.xml") as fh:
        depth_p = 0
        depth_tbl = 0
        cur_p = None
        for event, el in ET.iterparse(fh, events=("start", "end")):
            if event == "start":
                if el.tag == _W + "p":
                    depth_p += 1
                    if depth_p == 1:
                        cur_p = el
                elif el.tag == _W + "tbl":
                    depth_tbl += 1
                    if depth_tbl == 1 and cur_p is None:
                        pass
            else:
                if el.tag == _W + "tbl" and depth_tbl:
                    depth_tbl -= 1
                    if depth_tbl == 0:
                        rows = len(list(el.iter(_W + "tr")))
                        yield ("p", f"(a table follows: {rows} rows)")
                        el.clear()
                elif el.tag == _W + "p" and depth_p:
                    depth_p -= 1
                    if depth_p == 0 and cur_p is not None and depth_tbl == 0:
                        text, style = _para_parts(cur_p)
                        if text:
                            kind = ("h" if re.match(r"heading\s*[12]$|^heading[12]$",
                                                    style, re.IGNORECASE)
                                    else "p")
                            if style.lower().startswith(("code", "preformatted")):
                                yield ("p", CODE_SKIPPED)
                            else:
                                yield (kind, text)
                        cur_p = None
                    el.clear()


class DocxExtractor(Extractor):
    format = "docx"

    def _zf(self):
        return zipfile.ZipFile(self.path)

    def _items(self):
        with self._zf() as zf:
            return list(_iter_blocks(zf))

    def title(self):
        try:
            with self._zf() as zf:
                root = ET.fromstring(zf.read("docProps/core.xml"))
                t = root.find(_DC + "title")
                if t is not None and (t.text or "").strip():
                    return (t.text or "").strip()
        except (KeyError, ET.ParseError, Exception):
            pass
        return self.path.stem

    def chapters(self):
        items = self._items()
        heads = [i for i, (k, _) in enumerate(items) if k == "h"]
        if not heads:
            return [Chapter(0, self.title(), lambda: _paras(items))]
        chapters = []
        starts = ([0] if heads[0] > 0 else []) + heads
        for n, h in enumerate(starts):
            end = starts[n + 1] if n + 1 < len(starts) else len(items)
            seg = items[h:end]
            title = seg[0][1] if seg and seg[0][0] == "h" else f"Part {n + 1}"
            chapters.append(Chapter(n, title, lambda s=seg: _paras(s)))
        return chapters


def _paras(items):
    for kind, text in items:
        yield para(text, "heading" if kind == "h" else "para")
