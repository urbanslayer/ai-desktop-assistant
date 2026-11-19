"""Read-aloud extractors (docs/READ_ALOUD.md): chapters, paragraphs,
cleanup, doc_key, streaming. Fixtures are public-domain Alice text under
tests/data/reading/ (regenerate binaries with make_fixtures.py)."""
import hashlib
import tracemalloc
from pathlib import Path

import pytest

from riko.reading.dockey import doc_key
from riko.reading.extractors import FORMATS, extractor_for, format_for
from riko.reading.extractors import legacy_doc
from riko.reading.extractors.legacy_doc import ConverterMissing

DATA = Path(__file__).parent / "data" / "reading"
P1_START = "Alice was beginning to get very tired"


def _texts(chapter):
    return [p["text"] for p in chapter.paragraphs()]


def _kinds(chapter):
    return [(p["kind"], p["text"]) for p in chapter.paragraphs()]


# ── registry ─────────────────────────────────────────────────

def test_formats_registered():
    assert {".txt", ".md", ".epub", ".docx", ".odt", ".rtf", ".html", ".pdf",
            ".doc"} <= set(FORMATS)
    assert format_for(DATA / "alice.epub") == "epub"
    with pytest.raises(ValueError):
        format_for(Path("x.xlsx"))


# ── txt ──────────────────────────────────────────────────────

def test_txt_chapters_and_cleanup():
    ext = extractor_for(DATA / "alice.txt")
    chs = ext.chapters()
    assert [c.title for c in chs] == [
        "Front matter", "Chapter 1. Down the Rabbit-Hole",
        "Chapter 2. The Pool of Tears"]
    ch1 = _texts(chs[1])
    assert ch1[0] == "Chapter 1. Down the Rabbit-Hole"      # heading leads
    # wrapped lines flow into one paragraph
    body = [t for t, k in zip(_texts(chs[1]), _kinds(chs[1])) if k[0] == "para"]
    assert body[0].startswith(P1_START)
    assert "on the bank, and of having nothing to do" in body[0]
    # footnote marks are gone, sentence intact
    assert "[3]" not in body[0] and "^4" not in " ".join(ch1)
    # page furniture dropped
    assert not any(t.startswith("Page ") for t in _texts(chs[0]) + ch1)


# ── markdown ─────────────────────────────────────────────────

def test_markdown_cleanup():
    ext = extractor_for(DATA / "lisbon.md")
    chs = ext.chapters()
    assert ext.title() == "Lisbon Trip"
    assert [c.title for c in chs] == ["Lisbon Trip", "The Food", "The Ride Home"]
    body = _kinds(chs[0])
    assert body[0] == ("heading", "Lisbon Trip")
    text = " ".join(_texts(chs[0]))
    # front matter never narrated
    assert "trips" not in text.lower() or "tags" not in text
    assert "---" not in text
    # wikilink display text, no brackets; emphasis and link markup gone
    assert "Tram 28" in text and "[[" not in text and "**" not in text
    assert "the map" in text and "https://" not in text
    assert "![old tram]" not in text and "tram.jpg" not in text
    food = " ".join(_texts(chs[1]))
    assert "(a table follows: 3 rows)" in food
    assert "(code skipped)" in food
    assert "planning the route" not in food          # code body skipped
    assert "[^1]" not in food and "A pastry is" not in food  # footnote defs
    assert "square." in food                          # mark removed, text kept


# ── html ─────────────────────────────────────────────────────

def test_html_cleanup():
    ext = extractor_for(DATA / "notes.html")
    assert ext.title() == "Riko Reading Notes"
    chs = ext.chapters()
    assert [c.title for c in chs] == ["Riko Reading Notes", "Setups", "Evenings"]
    first = " ".join(_texts(chs[0]))
    assert "read aloud." in first and "1 Headings" not in first   # sup dropped
    assert "not spoken" not in first                              # script skipped
    setups = _texts(chs[1])
    assert "(code skipped)" in setups
    assert any(t.startswith("(a table follows:") for t in setups)
    assert "50 Hz" in " ".join(setups)          # &nbsp; decoded


# ── epub ─────────────────────────────────────────────────────

def test_epub():
    ext = extractor_for(DATA / "alice.epub")
    assert ext.title() == "Alice's Adventures in Wonderland (excerpt)"
    chs = ext.chapters()
    assert [c.title for c in chs] == ["Down the Rabbit-Hole", "The Pool of Tears"]
    body = [p["text"] for p in chs[0].paragraphs() if p["kind"] == "para"]
    assert body[0].startswith(P1_START)
    assert "Footnote marks like this must vanish." in body


# ── docx ─────────────────────────────────────────────────────

def test_docx():
    chs = extractor_for(DATA / "alice.docx").chapters()
    assert [c.title for c in chs] == [
        "Chapter 1. Down the Rabbit-Hole", "Chapter 2. The Pool of Tears"]
    chs_texts = [t for c in chs for t in _texts(c)]
    assert any(t.startswith(P1_START) for t in chs_texts)
    assert "(a table follows: 2 rows)" in chs_texts
    assert all("footnote" not in t for t in chs_texts)


# ── odt ──────────────────────────────────────────────────────

def test_odt():
    chs = extractor_for(DATA / "alice.odt").chapters()
    assert [c.title for c in chs] == [
        "Chapter 1. Down the Rabbit-Hole", "Chapter 2. The Pool of Tears"]
    all_text = " ".join(t for c in chs for t in _texts(c))
    assert P1_START in all_text
    assert "annotation to ignore" not in all_text      # text:note skipped
    assert "(code skipped)" in all_text
    assert "pactl" not in all_text


# ── pdf ──────────────────────────────────────────────────────

def test_pdf_text_layer_and_furniture():
    chs = extractor_for(DATA / "alice.pdf").chapters()
    paras = [p for c in chs for p in c.paragraphs()]
    joined = " ".join(p["text"] for p in paras)
    assert P1_START in joined
    # running header on every page and lone page numbers are dropped
    assert "Alice's Adventures in Wonderland" not in joined
    assert not any(p["text"] == "7" for p in paras)
    # chapter-looking lines inside the text become headings
    assert any(p["kind"] == "heading"
               and p["text"] == "Chapter 1. Down the Rabbit-Hole" for p in paras)


def test_pdf_no_text_layer():
    with pytest.raises(ValueError, match="no text layer"):
        extractor_for(DATA / "blank.pdf").chapters()


# ── rtf ──────────────────────────────────────────────────────

def test_rtf():
    chs = extractor_for(DATA / "alice.rtf").chapters()
    titles = [c.title for c in chs]
    assert "Chapter 1 Down the Rabbit-Hole" in titles
    joined = " ".join(t for c in chs for t in _texts(c))
    assert "ignore me" not in joined            # footnote destination dropped
    assert "Curiouser and curiouser" in joined


# ── legacy .doc (fake runners; never the real binaries) ──────

class _Res:
    returncode = 0
    stderr = ""
    stdout = "Chapter 1\n\nOld doc text here.\n"


def test_doc_catdoc_fake(monkeypatch):
    monkeypatch.setattr(legacy_doc, "_which", lambda n: "/fake/" + n)
    chs = legacy_doc.DocExtractor(DATA / "fake.doc",
                                  runner=lambda cmd, **kw: _Res()).chapters()
    assert chs[0].title == "Chapter 1"
    assert "Old doc text here." in _texts(chs[0])


def test_doc_soffice_writes_txt(monkeypatch, tmp_path):
    monkeypatch.setattr(legacy_doc, "_which", lambda n: "/fake/soffice")

    def runner(cmd, **kw):
        # [soffice, --headless, --convert-to, <fmt>, --outdir, dir, file]
        (Path(cmd[5]) / (Path(cmd[6]).stem + ".txt")).write_text(
            "Converted body text.\n", encoding="utf-8")
        return _Res()

    doc = tmp_path / "old.doc"
    doc.write_bytes(b"\xd0\xcf\x11\xe0junk")
    text = legacy_doc.extract_doc_text(doc, "soffice", runner)
    assert text.strip() == "Converted body text."


def test_doc_missing_converter_hint(monkeypatch):
    monkeypatch.setattr(legacy_doc, "_which", lambda n: None)
    with pytest.raises(ConverterMissing, match="antiword or catdoc"):
        legacy_doc.extract_doc_text(DATA / "fake.doc", "auto")
    # config says off -> same honest hint, no probing
    with pytest.raises(ConverterMissing, match="converter"):
        legacy_doc.extract_doc_text(DATA / "fake.doc", "off")


# ── doc_key + streaming ──────────────────────────────────────

def test_doc_key_streaming_sha(tmp_path):
    f = tmp_path / "key.txt"
    f.write_bytes(b"riko reading doc key probe" * 1000)
    want = hashlib.sha256(f.read_bytes()).hexdigest()[:32]
    assert doc_key(f) == want
    f.write_bytes(b"changed bytes")            # re-key: content changed
    assert doc_key(f) == hashlib.sha256(f.read_bytes()).hexdigest()[:32]


def test_streaming_50mb_under_30mb(tmp_path):
    """A generated 50 MB txt hashes and lists chapters with peak memory
    well under 30 MB (docs/READ_ALOUD.md streaming rule)."""
    big = tmp_path / "big.txt"
    para = ("It was the best of times, it was the worst of times, it was "
            "the age of wisdom, it was the age of foolishness.\n\n")
    block = para * 4500 + "Chapter marker line\n\n"   # ~500 KB per chapter
    n = (50 * 1024 * 1024) // len(block) + 1
    with open(big, "w", encoding="utf-8") as fh:
        for _ in range(n):
            fh.write(block)
    assert big.stat().st_size >= 50 * 1024 * 1024
    tracemalloc.start()
    try:
        key = doc_key(big)
        chs = extractor_for(big).chapters()
        _ = [c.title for c in chs]
        _first = [next(iter(c.paragraphs()), None) for c in chs[:3]]
        _peak, _cur = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(key) == 32
    assert chs[0].title == "Front matter"
    assert len(chs) == n + 1                     # one chapter per marker
    assert _peak < 30 * 1024 * 1024, f"peak {_peak / 1e6:.1f} MB"
