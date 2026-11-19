"""Plain-text extractor: blank-line paragraphs, "Chapter N" heading lines."""

from __future__ import annotations

import re

from ._base import (Chapter, Extractor, clean_ws, is_heading_line, para,
                    stream_lines, strip_footnote_marks)

# lone page furniture ("Page 5", "- 12 -", "3/240") is dropped per contract
_PAGE_LINE = re.compile(
    r"^\s*(?:[-–—\s]*\d{1,5}[-–—\s]*|page\s+\d+(?:\s+of\s+\d+)?"
    r"|\d+\s*/\s*\d+)\s*$", re.IGNORECASE)


def _is_page_line(line: str) -> bool:
    return bool(_PAGE_LINE.match(line))


def _paragraph_iter(path):
    """Yield para dicts, streaming line by line — O(paragraph) memory."""
    buf: list[str] = []

    def flush():
        if buf:
            text = clean_ws(strip_footnote_marks(" ".join(buf)
                                                 if len(buf) > 1 else buf[0]))
            # join wrapped lines inside a paragraph into one flow
            text = " ".join(text.split())
            if text:
                yield para(text)
            buf.clear()

    for line in stream_lines(path):
        stripped = line.strip()
        if not stripped:
            yield from flush()
            continue
        if _is_page_line(stripped):
            continue
        if is_heading_line(stripped):
            yield from flush()
            yield para(stripped, "heading")
            continue
        buf.append(stripped)
    yield from flush()


def _chapter_list(path):
    """Scan for heading lines once (cheap, streaming) -> chapter boundaries.
    Line offsets are recorded, paragraphs load lazily from the same scan."""
    bounds: list[tuple[int, str]] = []   # (start_line_index, title)
    idx = 0
    for line in stream_lines(path):
        s = line.strip()
        if s and is_heading_line(s):
            bounds.append((idx, s))
        idx += 1
    if len(bounds) < 2:
        return [Chapter(0, "Chapter 1", lambda: _paragraph_iter(path))]
    chapters = []
    if bounds[0][0] > 0:
        chapters.append(Chapter(0, "Front matter",
                                lambda e=bounds[0][0]: _range_iter(path, 0, e)))
    for i, (start, title) in enumerate(bounds):
        end = bounds[i + 1][0] if i + 1 < len(bounds) else idx
        chapters.append(Chapter(len(chapters), title,
                                lambda s=start, e=end: _range_iter(path, s, e)))
    return chapters


def _range_iter(path, start, end):
    for i, line in enumerate(stream_lines(path)):
        if i >= end:
            break
        if i < start:
            continue
        s = line.strip()
        if is_heading_line(s):
            yield para(s, "heading")
        elif s and not _is_page_line(s):
            yield from _flow([s])


def _flow(lines):
    # merge consecutive non-blank lines into flowed paragraphs
    buf: list[str] = []
    for ln in lines:
        if not ln.strip():
            yield from _emit(buf)
            buf = []
        else:
            buf.append(ln.strip())
    yield from _emit(buf)


def _emit(buf):
    if buf:
        text = " ".join(" ".join(buf).split())
        text = clean_ws(strip_footnote_marks(text))
        if text:
            yield para(text)


class TextExtractor(Extractor):
    format = "txt"

    def chapters(self):
        return _chapter_list(self.path)


# ── in-memory variants (rtf / legacy .doc come out of a converter as text) ──

def _paragraphs_from_lines(lines):
    buf: list[str] = []
    for line in lines:
        s = line.strip()
        if not s:
            yield from _emit(buf)
            buf = []
            continue
        if is_heading_line(s):
            yield from _emit(buf)
            buf = []
            yield para(s, "heading")
            continue
        buf.append(s)
    yield from _emit(buf)


def _chapter_from_text(text: str) -> list[Chapter]:
    lines = text.splitlines()
    bounds = [(i, ln.strip()) for i, ln in enumerate(lines)
              if ln.strip() and is_heading_line(ln.strip())]
    if len(bounds) < 2:
        return [Chapter(0, "Chapter 1",
                        lambda ls=tuple(lines): _paragraphs_from_lines(ls))]
    chapters: list[Chapter] = []
    if bounds[0][0] > 0:
        chapters.append(Chapter(0, "Front matter",
                                lambda ls=tuple(lines[:bounds[0][0]]):
                                _paragraphs_from_lines(ls)))
    for i, (start, title) in enumerate(bounds):
        end = bounds[i + 1][0] if i + 1 < len(bounds) else len(lines)
        chapters.append(Chapter(len(chapters), title,
                                lambda ls=tuple(lines[start:end]):
                                _paragraphs_from_lines(ls)))
    return chapters


def _paragraph_iter_from_text(text: str):
    return _paragraphs_from_lines(text.splitlines())
