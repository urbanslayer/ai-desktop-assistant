"""Extractor base: streaming chapters + lazy paragraphs (docs/READ_ALOUD.md).

Every extractor exposes `title()` and `chapters()` -> list[Chapter]; a
Chapter carries `index`, `title` and lazy `paragraphs()` yielding
`{"text": str, "kind": "para"|"heading"}` dicts. Cleanup (footnote marks,
tables, code, page furniture) happens HERE, before riko.speech's cleaner —
speech.py itself is never edited.
"""

from __future__ import annotations

import re
from pathlib import Path

CODE_SKIPPED = "(code skipped)"

# a bare line that announces a division ("Chapter 3", "PART TWO", "Book I")
_HEADING_LINE = re.compile(
    r"^\s*(chapter|part|book|canto|act|prologue|epilogue|preface|foreword|"
    r"afterword|introduction|appendix)\b[^\n]{0,72}$",
    re.IGNORECASE,
)
# footnote marks per the contract: "[12]", "^3", superscript digits
_FOOTNOTE_MARK = re.compile(r"(?:\[\d{1,4}\]|\[\^[^\]]+\]|\^\d+|["
                            "\u00b9\u00b2\u00b3\u2070-\u2079\u00aa]+)")


def strip_footnote_marks(text: str) -> str:
    return _FOOTNOTE_MARK.sub("", text)


def clean_ws(text: str) -> str:
    """Collapse runs of spaces/tabs; strip per line; drop empty lines.
    BOMs from converted files (soffice .doc → txt) never ride along."""
    text = text.replace("\ufeff", "")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def is_heading_line(line: str) -> bool:
    s = line.strip()
    if not s or len(s) > 80:
        return False
    return bool(_HEADING_LINE.match(s))


def para(text: str, kind: str = "para") -> dict:
    return {"text": text, "kind": kind}


class Chapter:
    """One chapter: title + a lazy paragraph loader (never pre-loaded)."""

    def __init__(self, index: int, title: str, loader):
        self.index = index
        self.title = title
        self._loader = loader

    def paragraphs(self):
        yield from self._loader()

    def char_count(self) -> int:
        n = 0
        for p in self.paragraphs():
            t = p.get("text") if isinstance(p, dict) else str(p)
            n += len(t or "") + 1
        return n


class Extractor:
    format = "txt"

    def __init__(self, path):
        self.path = Path(path)

    def title(self) -> str:
        return self.path.stem

    def chapters(self) -> list[Chapter]:
        raise NotImplementedError


def stream_lines(path):
    """Yield decoded lines lazily (utf-8 with lenient fallbacks)."""
    with open(path, "rb") as fh:
        buf = b""
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            buf += chunk
            *lines, buf = buf.split(b"\n")
            for ln in lines:
                yield _decode(ln)
        if buf:
            yield _decode(buf)


def _decode(line: bytes) -> str:
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return line.decode(enc)
        except UnicodeDecodeError:
            continue
    return line.decode("utf-8", errors="replace")
