"""Markdown extractor: chapters at #/## headings, audio-friendly cleanup.

Stripped per docs/READ_ALOUD.md: front-matter, wikilink syntax ([[Page|text]]
-> text), emphasis/link/image markup, footnote marks and definitions.
Tables -> "(a table follows: N rows)", fenced code -> "(code skipped)".
"""

from __future__ import annotations

import re

from ._base import (CODE_SKIPPED, Chapter, Extractor, para, stream_lines,
                    strip_footnote_marks)

_FRONT = re.compile(r"^---\s*$")
_WIKILINK = re.compile(r"\[\[([^\]|#]+)(?:\|([^\]]+))?\]\]")
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_EMPH = re.compile(r"(\*\*|__|\*|_|~~|`+)")
_HEAD = re.compile(r"^(#{1,6})\s+(.*)$")
_SETPIC = re.compile(r"^\s*[:=-]{3,}\s*$")
_TABLE_ROW = re.compile(r"^\s*\|.*\|?\s*$")
_TABLE_SEP = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
_FOOTNOTE_DEF = re.compile(r"^\[\^[^\]]+\]:")
_HTML_TAG = re.compile(r"</?[a-zA-Z][^>]*>")


def clean_inline(text: str) -> str:
    text = _IMAGE.sub("", text)
    text = _WIKILINK.sub(lambda m: (m.group(2) or m.group(1)).strip(), text)
    text = _LINK.sub(r"\1", text)
    text = _FOOTNOTE_DEF.sub("", text)
    text = _HTML_TAG.sub("", text)
    text = _EMPH.sub("", text)
    return strip_footnote_marks(text).strip()


def _parse(md_lines):
    """Turn markdown lines into (is_heading, text) block items."""
    items = []
    in_front = False
    fence: str | None = None
    seen_content = False
    code_run = False
    table_rows = 0
    para_buf: list[str] = []

    def flush_para():
        nonlocal para_buf
        if para_buf:
            text = clean_inline(" ".join(para_buf))
            text = " ".join(text.split())
            if text:
                items.append((False, text))
            para_buf = []

    def flush_table():
        nonlocal table_rows
        if table_rows:
            items.append((False, f"(a table follows: {table_rows} rows)"))
            table_rows = 0

    def flush_code():
        nonlocal code_run
        if code_run:
            items.append((False, CODE_SKIPPED))
            code_run = False

    for raw in md_lines:
        line = raw.rstrip("\n")
        if not seen_content and _FRONT.match(line):
            if not in_front:
                in_front = True
                continue
            in_front = False
            continue
        if in_front:
            continue
        stripped = line.strip()
        if stripped:
            seen_content = True
        m = re.match(r"^(```+|~~~+)", stripped)
        if m:
            flush_para()
            flush_table()
            if fence is None:
                fence = m.group(1)[:3]
                code_run = True
            elif stripped.startswith(fence):
                fence = None
                flush_code()
            continue
        if fence is not None:
            continue  # inside a fenced block: skipped
        if stripped.startswith(("    ", "\t")) and not para_buf and stripped:
            flush_para()
            flush_table()
            if not code_run:
                items.append((False, CODE_SKIPPED))
            code_run = True
            continue
        if not stripped:
            flush_para()
            flush_table()
            flush_code()
            continue
        if _SETPIC.match(stripped):
            continue
        hm = _HEAD.match(stripped)
        if hm:
            flush_para()
            flush_table()
            flush_code()
            text = clean_inline(hm.group(2))
            if text:
                items.append((True, text))
            continue
        if _TABLE_ROW.match(stripped) and not _TABLE_SEP.match(stripped):
            flush_para()
            flush_code()
            table_rows += 1
            continue
        if _TABLE_SEP.match(stripped) and table_rows:
            continue
        if _FOOTNOTE_DEF.match(stripped):
            flush_para()
            continue
        flush_table()
        flush_code()
        para_buf.append(stripped)
    flush_para()
    flush_table()
    flush_code()
    return items


class MarkdownExtractor(Extractor):
    format = "md"

    def _items(self):
        return _parse(stream_lines(self.path))

    def title(self):
        for is_head, text in self._items():
            if is_head:
                return text
        return self.path.stem

    def chapters(self):
        items = self._items()
        heads = [i for i, (h, _) in enumerate(items) if h]
        if not heads:
            return [Chapter(0, self.path.stem, lambda: _paras(items))]
        chapters = []
        starts = ([0] if heads[0] > 0 else []) + heads
        for n, h in enumerate(starts):
            end = starts[n + 1] if n + 1 < len(starts) else len(items)
            seg = items[h:end]
            title = seg[0][1] if seg and seg[0][0] else f"Chapter {n + 1}"
            chapters.append(Chapter(n, title, lambda s=seg: _paras(s)))
        return chapters


def _paras(items):
    for is_head, text in items:
        yield para(text, "heading" if is_head else "para")
