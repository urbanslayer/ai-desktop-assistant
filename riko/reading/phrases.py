"""Local fast-path control phrases — docs/READ_ALOUD.md "Local fast path".

While a reading session is active or paused, the desktop matches these short
exact phrases itself, before any hub turn: instant and offline. Anything
else goes to the hub untouched. Normalised: lowercased, stripped, inner
whitespace collapsed, surrounding punctuation removed.
"""

from __future__ import annotations

import re

_STRIP = re.compile(r"[\s\.\!\?\,\:\;\-—…\"'“”‘’]+")


def normalise(text: str) -> str:
    return _STRIP.sub(" ", (text or "").strip().lower()).strip()


# action -> exact normalised phrases (conservative; mentions never match —
# "I read a book" / "pause for coffee" are not in here and stay chat)
_PHRASES: dict[str, tuple[str, ...]] = {
    "pause": (
        "pause", "pause reading", "pause the book", "pause the reading",
        "stop reading for a moment", "hold on a moment", "hold the book",
    ),
    "resume": (
        "resume", "resume reading", "resume the book", "carry on",
        "carry on reading", "continue", "continue reading", "continue the book",
        "keep reading", "keep going", "go on", "go on reading", "go ahead",
    ),
    "stop": (
        "stop", "stop reading", "stop the book", "stop the reading",
        "that's enough", "thats enough", "enough reading", "end reading",
    ),
    "next_paragraph": (
        "next", "next paragraph", "skip", "skip paragraph",
        "skip this paragraph", "next paragraph please",
    ),
    "previous_paragraph": (
        "back", "back a paragraph", "previous paragraph", "go back",
        "go back a paragraph", "repeat the paragraph", "repeat paragraph",
    ),
    "next_chapter": ("next chapter",),
    "previous_chapter": ("previous chapter",),
    "where": (
        "where are we", "where are we at", "where were we",
        "where are we in the book", "where were we in the book",
        "where are we in the chapter",
    ),
}

_BY_PHRASE = {p: a for a, ps in _PHRASES.items() for p in ps}


def match(text: str) -> str | None:
    """The control action for an exact phrase, else None."""
    return _BY_PHRASE.get(normalise(text))


_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven",
         "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen",
         "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy",
         "eighty", "ninety"]


def number_words(n: int) -> str:
    """Spelled-out numbers for the spoken progress line ("twenty-four")."""
    n = int(n)
    if n < 0:
        return "minus " + number_words(-n)
    if n < 20:
        return _ONES[n]
    if n < 100:
        t, o = divmod(n, 10)
        return _TENS[t] + ("-" + _ONES[o] if o else "")
    if n < 1000:
        h, r = divmod(n, 100)
        out = _ONES[h] + " hundred"
        return out + (" " + number_words(r) if r else "")
    return str(n)  # 1000+: digits are honest too


def where_are_we(state: dict) -> str:
    """The local spoken answer for "where are we":
    "Chapter three of twenty-four, The Spice — about fourteen percent through."
    """
    ch = int(state.get("chapter_index", 0)) + 1
    total = int(state.get("chapters_total", 1))
    pct = round(float(state.get("progress", 0.0)) * 100)
    title = str(state.get("title") or "").strip()
    chap_title = str(state.get("chapter_title") or "").strip()
    if chap_title:
        line = (f"Chapter {number_words(ch)} of {number_words(total)}, "
                f"{chap_title} — about {number_words(pct)} percent through.")
    else:
        line = (f"Chapter {number_words(ch)} of {number_words(total)} — "
                f"about {number_words(pct)} percent through.")
    if title:
        line = f"{title}. {line}"
    return line
