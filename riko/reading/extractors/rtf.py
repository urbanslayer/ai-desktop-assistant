"""RTF extractor: strip footnotes/header/style destinations, then striprtf."""

from __future__ import annotations

import re

from striprtf.striprtf import rtf_to_text

from ._base import Chapter, Extractor
from .text import _chapter_from_text, _paragraph_iter_from_text

# control words whose whole destination group is dropped before parsing
_DROP = re.compile(
    r"{\\(?:footnote|header|footer|headerl|headerr|headerf|footerl|footerf|"
    r"footnote[ld]|stylesheet|colortbl|info|fonts?tbl|generator|listtable|"
    r"listoverridetable|pict|themedata|colorschememapping|latentstyles|"
    r"xmlnstbl|datastore|rsidtbl|mmathPr|wgrffmtfilter\w*|filetbl)\b")


def _drop_groups(rtf: str) -> str:
    """Balanced-brace removal of every dropped destination group."""
    out: list[str] = []
    i, n = 0, len(rtf)
    while i < n:
        m = _DROP.match(rtf, i)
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
        out.append(rtf[i])
        i += 1
    return "".join(out)


class RtfExtractor(Extractor):
    format = "rtf"

    def _text(self) -> str:
        with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
        raw = _drop_groups(raw)
        try:
            return rtf_to_text(raw)
        except Exception:
            # striprtf chokes on some dialects; last-ditch control-word strip
            return re.sub(r"\\[a-z]+-?\d* ?|[{}]", "", raw)

    def chapters(self):
        return _chapter_from_text(self._text())

    def title(self):
        return self.path.stem
