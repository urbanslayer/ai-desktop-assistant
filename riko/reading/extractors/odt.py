"""ODT extractor: zipfile + iterparse over content.xml.

text:h (outline 1-2) -> chapter titles, text:p -> paragraphs, text:table ->
"(a table follows: N rows)", annotations (notes/footnotes) and drawing text
skipped, inline footnote references dropped. Title from meta.xml dc:title.
"""

from __future__ import annotations

import zipfile
from xml.etree import ElementTree as ET

from ._base import CODE_SKIPPED, Chapter, Extractor, para

_TEXT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
_OFFICE = "{urn:oasis:names:tc:opendocument:xmlns:office:1.0}"
_META = "{urn:oasis:names:tc:opendocument:xmlns:meta:1.0}"
_DC = "{http://purl.org/dc/elements/1.1/}"
_STYLE = "{urn:oasis:names:tc:opendocument:xmlns:style:1.0}"
_FO = "{urn:oasis:names:tc:opendocument:xmlns:xsl-fo-compatible:1.0}"

_SKIP_TAGS = {_TEXT + "note", _TEXT + "annotation"}
_PREFORMATTED = {_TEXT + "p"}


def _collect_text(el, skip=_SKIP_TAGS) -> str:
    pieces: list[str] = []
    if el.text:
        pieces.append(el.text)
    stack = [(el, iter(el))]
    # manual DFS so we can skip note subtrees without recursion limits
    while stack:
        cur, it = stack[-1]
        advanced = False
        for child in it:
            if child.tag in skip:
                continue
            if child.text:
                pieces.append(child.text)
            stack.append((child, iter(child)))
            advanced = True
            break
        if not advanced:
            stack.pop()
            parent = cur
            if parent.tail and stack:
                pieces.append(parent.tail)
    return "".join(pieces)


def _iter_blocks(zf):
    with zf.open("content.xml") as fh:
        root = ET.fromstring(fh.read())
    body = root.find(_OFFICE + "body")
    text_el = body.find(_OFFICE + "text") if body is not None else None
    if text_el is None:
        return
    for el in text_el:
        tag = el.tag
        if tag == _TEXT + "h":
            level = el.get(_TEXT + "outline-level", "1")
            text = " ".join(_collect_text(el).split())
            if text:
                yield ("h" if level in ("1", "2") else "p", text)
        elif tag == _TEXT + "p":
            style = el.get(_TEXT + "style-name", "")
            text = " ".join(_collect_text(el).split())
            if not text:
                continue
            if "code" in style.lower() or "preformatted" in style.lower():
                yield ("p", CODE_SKIPPED)
            else:
                yield ("p", text)
        elif tag in (_TEXT + "table", _TEXT + "list-table"):
            rows = sum(1 for c in el if c.tag.endswith("}table-row"))
            yield ("p", f"(a table follows: {max(rows, 1)} rows)")
        elif tag == _TEXT + "list":
            for item in el.iter(_TEXT + "list-item"):
                for p in item.iter(_TEXT + "p"):
                    text = " ".join(_collect_text(p).split())
                    if text:
                        yield ("p", text)


class OdtExtractor(Extractor):
    format = "odt"

    def _items(self):
        with zipfile.ZipFile(self.path) as zf:
            return list(_iter_blocks(zf))

    def title(self):
        try:
            with zipfile.ZipFile(self.path) as zf:
                root = ET.fromstring(zf.read("meta.xml"))
                t = root.find(f".//{_DC}title")
                if t is not None and (t.text or "").strip():
                    return (t.text or "").strip()
        except (KeyError, ET.ParseError):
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
