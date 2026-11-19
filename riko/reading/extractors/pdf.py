"""PDF extractor: pypdf (BSD), page by page; outline chapters if present.

Running headers/footers (a line repeated across >=60% of pages) and pure
page-number lines are dropped; no text layer -> clear error (OCR is out of
scope per docs/READ_ALOUD.md).
"""

from __future__ import annotations

import re

from ._base import Chapter, Extractor, para

_PAGENUM = re.compile(r"^\s*(?:[-–—\s]*\d{1,5}[-–—\s]*|page\s+\d+(?:\s+of\s+\d+)?"
                      r"|\d+\s*/\s*\d+)\s*$", re.IGNORECASE)


def _page_text(reader, page_index: int) -> str:
    try:
        return reader.pages[page_index].extract_text() or ""
    except Exception:
        return ""


def _furniture(all_lines: list[list[str]]) -> set[str]:
    """Lines that appear as the first/last line of most pages."""
    n = len(all_lines)
    if n < 3:
        return set()
    first = {}
    last = {}
    for lines in all_lines:
        if lines:
            first[lines[0]] = first.get(lines[0], 0) + 1
            last[lines[-1]] = last.get(lines[-1], 0) + 1
    out = set()
    for table in (first, last):
        for line, count in table.items():
            if count >= max(3, int(n * 0.6)):
                out.add(line)
    return out


def _outline(reader):
    """[(title, page_index)] flattened, sorted by page."""
    out: list[tuple[str, int]] = []

    def walk(items):
        for it in items:
            if isinstance(it, list):
                walk(it)
                continue
            try:
                page = reader.get_destination_page_number(it)
            except Exception:
                continue
            title = (getattr(it, "title", "") or "").strip()
            if title and page is not None:
                out.append((title, page))
    try:
        walk(reader.outline or [])
    except Exception:
        return []
    out.sort(key=lambda t: t[1])
    return out


class PdfExtractor(Extractor):
    format = "pdf"

    def _reader(self):
        from pypdf import PdfReader
        return PdfReader(str(self.path))

    def title(self):
        try:
            r = self._reader()
            meta = r.metadata
            t = (meta.title or "").strip() if meta else ""
            if t:
                return t
        except Exception:
            pass
        return self.path.stem

    def _pages_text(self):
        r = self._reader()
        pages = [_page_text(r, i) for i in range(len(r.pages))]
        if not any(p.strip() for p in pages):
            raise ValueError(
                f"{self.path.name}: no text layer (scanned PDF — OCR is out "
                "of scope for read-aloud)")
        all_lines = [[ln.strip() for ln in p.splitlines() if ln.strip()]
                     for p in pages]
        drop = _furniture(all_lines)
        cleaned = []
        for lines in all_lines:
            kept = [ln for ln in lines if ln not in drop and not _PAGENUM.match(ln)]
            cleaned.append(kept)
        return cleaned

    def chapters(self):
        pages = self._pages_text()
        bounds = _outline(self._reader())

        def chapter_paras(start, end):
            for idx in range(start, min(end, len(pages))):
                buf: list[str] = []
                for line in pages[idx]:
                    if re.match(r"^(chapter|part|book)\s+\S", line, re.IGNORECASE) \
                            and len(line) < 60:
                        if buf:
                            yield para(" ".join(buf))
                            buf = []
                        yield para(line, "heading")
                        continue
                    buf.append(line)
                if buf:
                    # one page block is one flowed paragraph per blank-free run
                    text = " ".join(buf)
                    yield para(" ".join(text.split()))

        if bounds:
            chapters = []
            if bounds[0][1] > 0:
                chapters.append(Chapter(0, "Front matter",
                                        lambda e=bounds[0][1]: chapter_paras(0, e)))
            for i, (title, start) in enumerate(bounds):
                end = bounds[i + 1][1] if i + 1 < len(bounds) else len(pages)
                if end <= start:
                    continue
                chapters.append(Chapter(len(chapters), title,
                                        lambda s=start, e=end: chapter_paras(s, e)))
            if chapters:
                return chapters
        return [Chapter(i, f"Page {i + 1}",
                        lambda k=i: chapter_paras(k, k + 1))
                for i in range(len(pages))]
