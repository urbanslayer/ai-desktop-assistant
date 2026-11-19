"""HTML extractor (html.parser): blocks -> paragraphs, h1/h2 -> chapters.

head/script/style/title skipped, img skipped, sup footnote marks stripped,
<table> -> "(a table follows: N rows)", <pre> -> "(code skipped)".
"""

from __future__ import annotations

from html.parser import HTMLParser

from ._base import CODE_SKIPPED, Chapter, Extractor, para, strip_footnote_marks

_SKIP = {"head", "script", "style", "title", "noscript", "svg"}
_BLOCK = {"p", "div", "li", "blockquote", "section", "article", "br", "hr",
          "tr", "dd", "dt", "figcaption", "summary"}
_INLINE_SKIP = {"sup", "sub"}


class _BlockParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.items: list[tuple[str, str]] = []  # ("h", text) | ("p", text)
        self._skip_depth = 0
        self._pre_depth = 0
        self._table_depth = 0
        self._table_rows = 0
        self._buf: list[str] = []
        self._in_block = False
        self._inline_skip = 0   # inside <sup>/<sub>: footnote marks, dropped

    def _flush(self):
        text = " ".join("".join(self._buf).split())
        self._buf = []
        self._in_block = False
        if text:
            self.items.append(("p", strip_footnote_marks(text)))

    def handle_starttag(self, tag, attrs):
        if tag in _SKIP:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "img":
            return
        if tag == "pre":
            self._flush()
            self._pre_depth += 1
            return
        if tag in ("table",):
            self._flush()
            self._table_depth += 1
            self._table_rows = 0
            return
        if tag == "tr" and self._table_depth:
            self._table_rows += 1
            return
        if tag in _INLINE_SKIP:
            self._inline_skip += 1
            return
        if tag in _BLOCK or tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            self._flush()
            self._in_block = True

    def handle_endtag(self, tag):
        if tag in _INLINE_SKIP:
            self._inline_skip = max(0, self._inline_skip - 1)
            return
        if tag in _SKIP:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if tag == "pre":
            if self._pre_depth:
                self._pre_depth -= 1
            if self._pre_depth == 0:
                self.items.append(("p", CODE_SKIPPED))
            return
        if tag == "table" and self._table_depth:
            self._table_depth -= 1
            if self._table_depth == 0 and self._table_rows:
                self.items.append(("p", f"(a table follows: {self._table_rows} rows)"))
                self._table_rows = 0
            return
        if tag in ("h1", "h2", "h3", "h4", "h5", "h6"):
            text = " ".join("".join(self._buf).split())
            self._buf = []
            if text:
                self.items.append(("h" if tag in ("h1", "h2") else "p",
                                   strip_footnote_marks(text)))
            return
        if tag in _BLOCK:
            self._flush()

    def handle_data(self, data):
        if (self._skip_depth or self._pre_depth or self._table_depth
                or self._inline_skip):
            return
        if data:
            self._buf.append(data)


def _read_blocks(path) -> list[tuple[str, str]]:
    parser = _BlockParser()
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        while True:
            chunk = fh.read(1024 * 256)
            if not chunk:
                break
            parser.feed(chunk)
    parser.close()
    parser._flush()
    return parser.items


class HtmlExtractor(Extractor):
    format = "html"

    def _blocks(self):
        return _read_blocks(self.path)

    def title(self):
        with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(65536)
        import re
        m = re.search(r"<title[^>]*>(.*?)</title>", head, re.IGNORECASE | re.S)
        if m and m.group(1).strip():
            return m.group(1).strip()
        return self.path.stem

    def chapters(self):
        blocks = self._blocks()
        heads = [i for i, (k, _) in enumerate(blocks) if k == "h"]
        if not heads:
            return [Chapter(0, self.title(), lambda: _paras(blocks))]
        chapters = []
        starts = ([0] if heads[0] > 0 else []) + heads
        for n, h in enumerate(starts):
            end = starts[n + 1] if n + 1 < len(starts) else len(blocks)
            seg = blocks[h:end]
            title = seg[0][1] if seg and seg[0][0] == "h" else f"Part {n + 1}"
            chapters.append(Chapter(n, title, lambda s=seg: _paras(s)))
        return chapters


def _paras(blocks):
    for kind, text in blocks:
        yield para(text, "heading" if kind == "h" else "para")
