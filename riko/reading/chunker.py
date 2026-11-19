"""Chunker — docs/READ_ALOUD.md "Narration rules".

Paragraphs merge up to `max_chunk_chars` and never split mid-sentence; a
paragraph longer than that splits at sentence ends. A chunk is the list of
its sentences with their (paragraph, sentence) coordinates, so the narrator
can save a bookmark position (paragraph_index, sentence_index) and resume
exactly, including "two sentences back".

Headings arrive from the extractors as kind="heading" paragraphs and always
stand as their own short chunk ("Chapter three. The Spice.").
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Conservative sentence split: after . ! ? … (plus CJK 。！？) possibly closed
# by a quote/bracket, when the next character starts a new clause. Decimal
# points, initials ("T."), and file names never split (the lookbehind needs
# whitespace or a closer before the mark).
_SENT_SPLIT = re.compile(
    r"""(?<=[.!?\u3002\uff01\uff1f\u2026])   # ends on a sentence terminator
        [\"'\u201d\u2019)\]\u300d\u300f]*     # trailing closers belong to the sentence
        (?=\s|$)                              # then a space or the end
    """,
    re.VERBOSE,
)

# "St." "Dr." "U.S." "e.g." never end a sentence when they are the LAST token
# before the candidate boundary (whole-token check, case-insensitive, dotted
# and undotted spellings).
_ABBREV = {
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "mt", "rev", "hon",
    "gen", "col", "capt", "lt", "maj", "sgt", "gov", "pres", "sen", "rep",
    "maj", "adm", "ensign", "capt", "ft", "no", "nos", "vs", "etc", "approx",
    "fig", "pp", "vol", "ed", "eds", "trans", "ph.d", "m.d", "u.s", "u.k",
    "e.g", "i.e", "cf", "inc", "ltd", "co", "corp", "l.l.c", "jr", "sr",
    "dept", "univ", "govt", "est", "sec", "sgt", "capt", "hon", "jr.",
}
_TRAILING = '"\u201d\u2019\')]}'.replace("x", "x")  # chars: " ' ” ’ ) ] }


def _looks_abbreviated(prev_sentence: str) -> bool:
    """True when the text before the split point ends in a known abbreviation."""
    words = re.split(r"\s+", prev_sentence.strip().rstrip(_TRAILING))
    if not words:
        return False
    token = words[-1].strip(_TRAILING).rstrip(".").lower()
    token = token.replace(".", "")
    return token in _ABBREV


def split_sentences(text: str) -> list[str]:
    """Split one paragraph into sentences. Never drops or reorders characters
    beyond whitespace normalisation; keeps the terminator with its sentence."""
    text = text.strip()
    if not text:
        return []
    parts = _SENT_SPLIT.split(text)
    # The closers were eaten from the NEXT fragment's start only when the
    # split happened after them; re-join fragments that ended on an
    # abbreviation ("... U.S" + " The flag ...").
    out: list[str] = []
    for part in parts:
        if part is None:
            continue
        part = part.strip()
        if not part:
            continue
        if out and _looks_abbreviated(out[-1]):
            out[-1] = f"{out[-1]} {part}"
            continue
        # A fragment that is a lone initial or a bare quote attaches forward.
        if out and len(part) <= 2 and part[0] in _TRAILING:
            out[-1] = f"{out[-1]}{part}"
            continue
        out.append(part)
    return out


@dataclass
class Sentence:
    para: int      # paragraph index within the chapter
    sent: int      # sentence index within the paragraph
    text: str
    kind: str = "para"   # "para" | "heading"


@dataclass
class Chunk:
    """One viewer.play unit: contiguous sentences, coordinates kept."""
    sentences: list = field(default_factory=list)
    chapter: int = 0

    @property
    def text(self) -> str:
        return " ".join(s.text for s in self.sentences)

    @property
    def bubble(self) -> str:
        return "\n".join(s.text for s in self.sentences)

    def start_pos(self) -> tuple[int, int]:
        return (self.sentences[0].para, self.sentences[0].sent)

    def end_pos(self) -> tuple[int, int]:
        return (self.sentences[-1].para, self.sentences[-1].sent)


def _is_heading(para) -> bool:
    return isinstance(para, dict) and para.get("kind") == "heading"


def _para_text(para) -> str:
    return (para.get("text", "") if isinstance(para, dict) else str(para)).strip()


def iter_sentences(paragraphs):
    """Yield Sentence items for a chapter's paragraph iterable (lazy)."""
    for pi, para in enumerate(paragraphs):
        text = _para_text(para)
        if not text:
            continue
        kind = "heading" if _is_heading(para) else "para"
        if kind == "heading":
            yield Sentence(pi, 0, text, kind)
            continue
        for si, s in enumerate(split_sentences(text)):
            yield Sentence(pi, si, s, kind)


def plan_chunks(paragraphs, max_chars: int, chapter: int = 0,
                start_from: tuple[int, int] | None = None):
    """Yield Chunk objects for one chapter's paragraphs.

    Paragraphs merge while <= max_chars; a paragraph over max_chars splits at
    sentence ends; headings stand alone. `start_from=(para, sent)` skips
    forward lazily to the chunk containing that sentence (inclusive).
    """
    cur: list[Sentence] = []
    cur_len = 0
    skip_before = start_from if start_from else None
    started = skip_before is None

    def take(item: Sentence) -> list:
        """Append one sentence to the running chunk, flushing when full."""
        nonlocal cur, cur_len
        out: list[Chunk] = []
        if item.kind == "heading":
            if cur:
                out.append(Chunk(cur, chapter))
                cur, cur_len = [], 0
            out.append(Chunk([item], chapter))
            return out
        if cur and cur_len + len(item.text) + 1 > max_chars:
            out.append(Chunk(cur, chapter))
            cur, cur_len = [], 0
        cur.append(item)
        cur_len += len(item.text) + (1 if cur_len else 0)
        while cur_len > max_chars and len(cur) > 1:
            # an over-long paragraph: split at sentence ends (keep sentences
            # in chunks of <= max_chars)
            split_at = 1
            ln = len(cur[0].text)
            while split_at < len(cur) and ln + 1 + len(cur[split_at].text) <= max_chars:
                ln += 1 + len(cur[split_at].text)
                split_at += 1
            if split_at == 1 and ln > max_chars:
                split_at = 1  # single over-long sentence rides alone
            out.append(Chunk(cur[:split_at], chapter))
            cur = cur[split_at:]
            cur_len = sum(len(s.text) for s in cur) + max(len(cur) - 1, 0)
        return out

    for item in iter_sentences(paragraphs):
        if not started:
            if (item.para, item.sent) >= skip_before:
                started = True
            else:
                continue
        for chunk in take(item):
            yield chunk
    if cur and started:
        yield Chunk(cur, chapter)


def sentences_before(paragraphs, para: int, sent: int, back: int) -> tuple[int, int]:
    """The resume start: `back` sentences before (para, sent), clamped at the
    paragraph start (docs/READ_ALOUD.md: "two sentences before the saved
    sentence, or the paragraph start")."""
    return (para, max(0, sent - max(0, back)))
