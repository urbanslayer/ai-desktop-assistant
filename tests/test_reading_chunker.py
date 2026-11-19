"""Chunker (docs/READ_ALOUD.md "Narration rules"): merging, sentence
integrity, headings standalone, resume coordinates."""
from riko.reading.chunker import (plan_chunks, sentences_before,
                                  split_sentences)


def _paras(*lines):
    out = []
    for ln in lines:
        if isinstance(ln, tuple):        # ("h", "text")
            out.append({"text": ln[1], "kind": "heading"})
        else:
            out.append(ln)
    return out


def test_merges_small_paragraphs_without_mid_sentence_split():
    chunks = list(plan_chunks(_paras("One two.", "Three four."), 200))
    assert len(chunks) == 1
    assert chunks[0].text == "One two. Three four."
    assert [(s.para, s.sent) for s in chunks[0].sentences] == [(0, 0), (1, 0)]


def test_never_splits_mid_sentence_and_long_para_splits_at_ends():
    long_p = ("First sentence here. Second sentence here. Third one ends "
              "the long paragraph.")
    chunks = list(plan_chunks(_paras(long_p), 40))
    assert [c.text for c in chunks] == [
        "First sentence here.",
        "Second sentence here.",
        "Third one ends the long paragraph.",
    ]
    # coordinates survive the split
    assert chunks[1].end_pos() == (0, 1)
    assert chunks[2].start_pos() == (0, 2)


def test_heading_is_its_own_chunk():
    chunks = list(plan_chunks(_paras("Warm up.", ("h", "Chapter two"), "Go."),
                              900))
    assert [c.text for c in chunks] == ["Warm up.", "Chapter two", "Go."]
    assert chunks[1].sentences[0].kind == "heading"


def test_start_from_skips_forward_inclusively():
    paras = _paras("A a.", "B b.", "C c.", "D d.")
    chunks = list(plan_chunks(paras, 200, start_from=(2, 0)))
    assert [c.text for c in chunks] == ["C c. D d."]


def test_sentences_before_clamps_at_paragraph_start():
    assert sentences_before(None, 4, 5, 2) == (4, 3)
    assert sentences_before(None, 4, 1, 2) == (4, 0)
    assert sentences_before(None, 4, 0, 2) == (4, 0)


def test_split_sentences_keeps_abbreviations_and_quotes():
    assert split_sentences('He said "stay home." Then she left.') == [
        'He said "stay home."', "Then she left."]
    assert split_sentences("We shipped it to Washington, U.S. The flag "
                           "flew anyway.") == [
        "We shipped it to Washington, U.S. The flag flew anyway."]
    assert split_sentences("Mr. Amy went out. She waved.") == [
        "Mr. Amy went out.", "She waved."]


def test_bubble_is_the_paragraph_text():
    chunks = list(plan_chunks(_paras("Alpha one. Alpha two."), 900))
    assert chunks[0].bubble.splitlines() == ["Alpha one.", "Alpha two."]


def test_empty_and_heading_only_chapters():
    assert list(plan_chunks([], 900)) == []
    one = list(plan_chunks(_paras(("h", "Only")), 900))
    assert [c.text for c in one] == ["Only"]
