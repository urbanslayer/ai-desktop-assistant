"""Round LAT2 recall tests: relevance floor + hard caps (docs/
CONVERSATION_MEMORY.md).

The live incident: "What time is it?" put 91 fact ids / ~1,444 tokens into
the recall block — with no embedder loaded every stored row rode in on the
recency bonus alone. Now: a row enters only on semantic cosine >= SEM_FLOOR
or an FTS hit on a CONTENT word; a query without content words retrieves
nothing; at most FACT_CAP facts / EPISODE_CAP episodes compete for the
budget (the budget is a MAX, not a target).

SEM_FLOOR=0.60 is calibrated on the real bge-small-en-v1.5 with raw queries
(no instruct prefix — exactly what hub/embed.py sends): relevant pairs
0.583..0.776, irrelevant pairs <= 0.559 (0.599 max only for the content-less
queries the no-content rule drops before scoring). See the module docstring
in hub/recall.py.
"""
from datetime import datetime, timezone

from hub.embed import EmbedderHolder, pack_vec
from hub.recall import (EPISODE_CAP, FACT_CAP, SEM_FLOOR, content_tokens,
                        gather_recall)
from hub.store import Store

MODEL = "bge-small-en-v1.5"
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


class FakeEmbedder:
    """2-d toy space: text containing a KEYWORD word gets that axis."""

    def __init__(self):
        self.model = MODEL

    def embed(self, texts):
        out = []
        for s in texts:
            low = str(s).lower()
            if "jazz" in low:
                out.append([1.0, 0.0])
            elif "volcano" in low:
                out.append([0.0, 1.0])
            else:
                out.append([0.0, 0.05])   # ~= orthogonal: below the floor
        return out


def holder():
    return EmbedderHolder(embedder=FakeEmbedder())


def add_fact(store, text, vec):
    f = store.add_fact(text)
    store.set_embedding("facts", f["id"], pack_vec(vec), MODEL)
    return f


def add_episode(store, title, summary, vec):
    e = store.insert_episode("riko", 1, 2, "2026-11-20T10:00:00+00:00",
                             "2026-11-20T11:00:00+00:00")
    store.update_episode(e["id"], title=title, summary=summary)
    store.set_embedding("episodes", e["id"], pack_vec(vec), MODEL)
    return store.get_episode(e["id"])


def gather(store, h, query, budget=1500):
    return gather_recall(store, h, persona_id="riko", query=query,
                         budget_tokens=budget, pinned_ids=set(), now=NOW)


def test_content_word_gate():
    assert content_tokens("what time is it") == set()
    assert content_tokens("hi") == set()
    assert content_tokens("I was actually asking what the time was") == set()
    assert content_tokens("tell me the date please") == set()
    assert "jazz" in content_tokens("play some jazz on spotify")
    assert "kyoto" in content_tokens("trip to kyoto21")   # digit run stripped


def test_no_content_query_retrieves_nothing_even_with_vectors(tmp_path):
    """'what time is it' must not smuggle memories in — the no-content rule
    fires before any scoring, whatever the vectors would have said."""
    store = Store(tmp_path / "h.db")
    add_fact(store, "the owner enjoys calm evenings", [0.7, 0.7])
    block, fids, eids = gather(store, holder(), "what time is it")
    assert block == "" and fids == [] and eids == []
    block, fids, _ = gather(store, holder(), "hi")
    assert block == "" and fids == []


def test_floor_drops_irrelevant_and_keeps_semantic_hit(tmp_path):
    store = Store(tmp_path / "h.db")
    hot = add_fact(store, "the owner loves jazz records", [1.0, 0.0])
    cold = add_fact(store, "a volcano erupted near the capital", [0.0, 1.0])
    block, fids, _ = gather(store, holder(), "I want some jazz tonight")
    assert hot["id"] in fids and cold["id"] not in fids
    assert "jazz" in block and "volcano" not in block
    assert SEM_FLOOR == 0.60


def test_fts_content_hit_passes_below_the_semantic_floor(tmp_path):
    """Exact keyword match on a content word survives low cosine (the
    no-embedder mode is pure keyword + this rule)."""
    store = Store(tmp_path / "h.db")
    f = store.add_fact("the owner's accountant is called Miriam Vogel")
    store.set_embedding("facts", f["id"], pack_vec([0.0, 1.0]), MODEL)  # cos 0
    block, fids, _ = gather(store, holder(), "who is Vogel again?")
    assert fids == [f["id"]] and "Vogel" in block
    # a pure-stopword query cannot reach it at all
    block, fids, _ = gather(store, holder(), "who is it?")
    assert block == "" and fids == []


def test_caps_limit_facts_and_episodes(tmp_path):
    store = Store(tmp_path / "h.db")
    for i in range(FACT_CAP + 4):
        add_fact(store, f"jazz record number {i} from the vinyl estate sale",
                 [1.0, 0.0])
    for i in range(EPISODE_CAP + 3):
        add_episode(store, f"jazz night {i}",
                    f"we talked about jazz night number {i} at the club",
                    [1.0, 0.0])
    block, fids, eids = gather(store, holder(), "about jazz")
    assert len(fids) <= FACT_CAP
    assert len(eids) <= EPISODE_CAP
    lines = [l for l in block.splitlines() if l.startswith("- ")]
    assert len(lines) <= FACT_CAP + EPISODE_CAP


def test_budget_is_a_max_not_a_target(tmp_path):
    """One short relevant fact in a 1500-token budget: the block carries
    that one line, not filler pulled in to fill the space."""
    store = Store(tmp_path / "h.db")
    add_fact(store, "the owner loves jazz records", [1.0, 0.0])
    for i in range(5):
        add_fact(store, f"unrelated filler memory about volcano {i}",
                 [0.0, 1.0])
    block, _fids, _ = gather(store, holder(), "play some jazz")
    lines = [l for l in block.splitlines() if l.startswith("- ")]
    assert len(lines) == 1 and "jazz" in lines[0]
