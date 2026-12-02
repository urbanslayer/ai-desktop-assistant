"""Round M2 tests (docs/CONVERSATION_MEMORY.md): episode segmentation,
the background memory worker (fake LLM brain + fake embedder, no network,
no real model), the window + rolling-summary + recall placement in the real
request builder, the status/episodes/debug-prompt routes, per-app worker
thread discipline, and the v12 -> v13 in-place migration.

Everything runs with fakes; the only real-model test is the opt-in
`RIKO_TEST_FASTEMBED=1` smoke below (skipped otherwise).
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from hub import episodes as ep
from hub.embed import EmbedderHolder, pack_vec, unpack_vec
from hub.events import EventBus
from hub.memory_worker import MemoryWorker
from hub.server import create_app
from hub.store import SCHEMA_VERSION, Store
from test_hub_tools import ScriptedLLM


# ── helpers ─────────────────────────────────────────────────────────────────

def iso(minutes_ago: float = 0.0) -> str:
    t = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def seed_store(tmp_path) -> Store:
    s = Store(tmp_path / "hub.db")
    s.add_persona(pid="riko", name="Riko", system_prompt="You are Riko.",
                  greeting="hi", keywords=[], tts_voice="Vivian")
    return s


def add_msgs(store, pid, n, minutes_ago_start, gap_min=1.0, role_flip=True):
    """Append n messages with crafted timestamps; returns their ids."""
    ids = []
    for i in range(n):
        role = ("user" if i % 2 == 0 else "assistant") if role_flip else "user"
        mid = store.add_message(pid, role, f"message number {i} content", "web")
        store.db.execute("UPDATE messages SET created_at=? WHERE id=?",
                         (iso(minutes_ago_start - i * gap_min), mid))
        store.db.commit()
        ids.append(mid)
    return ids


class FakeBrain:
    """MemoryWorker brain stand-in: .plain() answers the summarise/reflect
    prompts from canned replies and records every call."""

    def __init__(self, summary="Title: Testing day — Summary: The user tested.",
                 facts=None, raises=None):
        self.summary = summary
        self.facts = facts if facts is not None else []
        self.raises = raises
        self.calls = []   # list of messages lists

    def plain(self, settings, messages):
        self.calls.append(messages)
        if self.raises:
            raise self.raises
        prompt = messages[-1]["content"]
        if "JSON array" in prompt:
            return json.dumps(self.facts)
        return self.summary


class FakeEmbedder:
    """Deterministic tiny vectors: 'cat'->[1,0], 'dog'->[0,1], else [.5,.5]."""
    model = "fake-model"

    def __init__(self):
        self.embedded = []

    def embed(self, texts):
        self.embedded.extend(list(texts))
        out = []
        for t in texts:
            s = str(t).lower()
            out.append([1.0, 0.0] if "cat" in s
                       else [0.0, 1.0] if "dog" in s else [0.5, 0.5])
        return out


def make_worker(store, brain, mem=None, embedder=None, now=None,
                is_turn_active=lambda: False):
    holder = EmbedderHolder(embedder=embedder) if embedder is not None else None
    w = MemoryWorker(store, EventBus(),
                     get_llm=lambda: {"base_url": "http://fake", "model": "m"},
                     get_mem=lambda: {**{"enabled": True, "summaries": True,
                                         "reflect": True,
                                         "recent_messages": 16,
                                         "episode_gap_minutes": 30},
                                      **(mem or {})},
                     embedder=holder, brain=brain,
                     is_turn_active=is_turn_active,
                     min_llm_gap_s=0.0, sleep=lambda s: None,
                     now=now or (lambda: datetime.now(timezone.utc)))
    return w, holder


# ── episodes.py pure logic ──────────────────────────────────────────────────

def test_segment_splits_on_gap_only():
    msgs = [{"id": i + 1, "role": "user", "content": f"m{i}",
             "created_at": iso(100 - i * 10)} for i in range(6)]
    # gaps of 10 min: single 30-gap run
    assert [r["start_msg_id"] for r in ep.segment(msgs, 30)] == [1]
    # 5-min gap splits into 6 single-message runs
    assert len(ep.segment(msgs, 5)) == 6
    # exactly-at-gap never splits (strictly greater than)
    tight = [{"id": 1, "role": "user", "content": "", "created_at": iso(40)},
             {"id": 2, "role": "user", "content": "", "created_at": iso(10)}]
    assert len(ep.segment(tight, 30)) == 1
    # garbage timestamps do not explode nor split
    junk = [{"id": 1, "role": "user", "content": "", "created_at": "nope"},
            {"id": 2, "role": "user", "content": "", "created_at": None}]
    assert len(ep.segment(junk, 30)) == 1


def test_chunk_messages_sizes():
    msgs = list(range(25))
    chunks = ep.chunk_messages(msgs, 12)
    assert [len(c) for c in chunks] == [12, 12, 1]
    assert ep.chunk_messages([], 12) == []


def test_summarise_prompt_extends_prior_and_transcripts():
    msgs = [{"id": 1, "role": "user", "content": "hello there",
             "created_at": iso(5)}]
    p = ep.summarise_prompt(msgs, prior_summary="Earlier: they said hi.")
    assert "Earlier: they said hi." in p and "USER: hello there" in p
    assert "Current summary" not in ep.summarise_prompt(msgs)


def test_parse_summary_reply_tolerant():
    t, s = ep.parse_summary_reply("Title: Trip plans\nSummary: Booked the train.")
    assert t == "Trip plans" and s == "Booked the train."
    t, s = ep.parse_summary_reply("```json\n{\"note\": \"weird\"}\n```")
    assert s and t                      # fence stripped, bare text still kept
    t, s = ep.parse_summary_reply("Summary: only a summary here")
    assert t and s == "only a summary here"
    assert ep.parse_summary_reply("") == ("", "")


def test_parse_facts_reply_rules():
    out = ep.parse_facts_reply('["likes cats", "names the cat Miso", "likes cats"]')
    assert out == ["likes cats", "names the cat Miso"]     # deduped
    out = ep.parse_facts_reply(json.dumps([f"fact {i}" for i in range(9)]))
    assert len(out) == ep.MAX_REFLECT_FACTS                # capped at 5
    out = ep.parse_facts_reply("```json\n[\"a fact\"]\n```")
    assert out == ["a fact"]                               # fences stripped
    assert ep.parse_facts_reply("[]") == []
    assert ep.parse_facts_reply("no json here") == ["no json here"]  # line fallback


def test_episode_line_format():
    line = ep.episode_line({"started_at": "2026-11-28T20:10:00Z",
                            "title": "Garden plans",
                            "summary": "They will plant tomatoes."})
    assert line == "2026-11-28 evening: Garden plans — They will plant tomatoes."
    assert ep.episode_line({"started_at": "", "summary": "x"}).startswith("earlier: x")


# ── store episode layer ─────────────────────────────────────────────────────

def test_episode_store_crud_and_fts(tmp_path):
    s = seed_store(tmp_path)
    add_msgs(s, "riko", 3, 90)
    e = s.insert_episode("riko", 1, 3, iso(92), ended_at=iso(88))
    assert e["status"] == "closed"
    assert s.episode_by_start("riko", 1)["id"] == e["id"]
    s.update_episode(e["id"], title="Cat talk", summary="We discussed the cat.")
    assert s.oldest_pending_episode() is None              # summarised now
    hits = s.search_episodes_fts("cat")
    assert [h["id"] for h in hits] == [e["id"]]
    st = s.episode_stats()
    assert st == {"total": 1, "open": 0, "closed": 1, "summarised": 1,
                  "pending": 0}
    # embedding storage round-trips; stale sweep follows the model id
    s.set_embedding("episodes", e["id"], pack_vec([0.25, -1.0]), "model-a")
    row = s.embedded_rows("episodes", persona_id="riko")[0]
    assert unpack_vec(row["embedding"]) == [0.25, -1.0]
    assert [r["id"] for r in s.stale_embeddings("episodes", "model-b")] == [e["id"]]
    assert s.stale_embeddings("episodes", "model-a") == []
    # owner edit clears the stale vector
    s.update_episode(e["id"], summary="Changed my mind about the cat.")
    assert [r["id"] for r in s.stale_embeddings("episodes", "model-a")] == [e["id"]]
    # deleting the persona takes her episodes with it
    s.delete_persona("riko")
    assert s.episode_stats()["total"] == 0
    s.close()


def test_fact_embedding_staleness_on_edit(tmp_path):
    s = seed_store(tmp_path)
    f = s.add_fact("the user loves cats")
    s.set_embedding("facts", f["id"], pack_vec([1.0]), "model-a")
    assert s.stale_embeddings("facts", "model-a") == []
    s.update_fact(f["id"], text="the user loves dogs")
    assert [r["id"] for r in s.stale_embeddings("facts", "model-a")] == [f["id"]]
    s.upsert_fact("totally different", pinned=True, dedup_scopes=None)
    s.close()


# ── worker: segmentation / closing / backfill / reflect ────────────────────

def test_worker_segments_and_closes_episodes(tmp_path):
    s = seed_store(tmp_path)
    add_msgs(s, "riko", 2, 200, gap_min=1)     # old run, long over the gap
    add_msgs(s, "riko", 2, 4, gap_min=1)       # current run (last msg 1 min ago)
    w, _ = make_worker(s, FakeBrain(raises=RuntimeError("never called")))
    w.tick()
    st = s.episode_stats()
    assert st["total"] == 2 and st["open"] == 1 and st["closed"] == 1
    eps, _ = s.list_episodes("riko")
    newest = eps[0]
    assert newest["status"] == "open" and newest["ended_at"] is None
    old = eps[1]
    assert old["status"] == "closed" and old["ended_at"]
    s.close()


def test_worker_backfills_oldest_first_and_reflects(tmp_path):
    s = seed_store(tmp_path)
    add_msgs(s, "riko", 2, 300, gap_min=1)     # episode A (older)
    add_msgs(s, "riko", 2, 200, gap_min=1)     # episode B
    add_msgs(s, "riko", 2, 3, gap_min=1)       # episode C (open)
    brain = FakeBrain(summary="Title: A title — Summary: A summary.",
                      facts=["The user works on Starburst 1200."])
    emb = FakeEmbedder()
    w, _ = make_worker(s, brain, embedder=emb)
    w.tick()                                   # segments + summarises A only
    eps, _ = s.list_episodes("riko")
    by_start = {e["start_msg_id"]: e for e in eps}
    a = by_start[1]
    assert a["title"] == "A title" and a["summary"] == "A summary."
    assert a["model"] == "m" and a["error"] == ""
    assert s.get_episode(by_start[3]["id"])["summary"] == ""   # B still queued
    assert s.get_episode(by_start[5]["id"])["summary"] == ""   # C is open
    # reflect stored the fact through the remember path with episode source
    facts, _ = s.list_facts(scopes=["user"], limit=10)
    assert [f["text"] for f in facts] == ["The user works on Starburst 1200."]
    assert facts[0]["source"].startswith(f"episode:{a['id']}:")
    # the fact + the episode got vectors from the fake embedder
    assert s.embedded_rows("facts")[0]["embedding"]
    ep_rows = {r["id"]: r for r in s.embedded_rows("episodes")}
    assert ep_rows[a["id"]]["embedding"]
    n_llm = len(brain.calls)                   # 1 summarise + 1 reflect
    w.tick()                                   # next tick: episode B
    assert s.get_episode(by_start[3]["id"])["title"] == "A title"
    assert len(brain.calls) == n_llm + 2
    st = w.status()
    assert st["episodes"]["summarised"] == 2
    assert st["backfill"]["running"] is False   # queue drained (C is open)
    s.close()


def test_worker_reflect_dedups_and_respects_turn_active(tmp_path):
    s = seed_store(tmp_path)
    add_msgs(s, "riko", 2, 300, gap_min=1)
    s.add_fact("The user works on Starburst 1200.")   # already known
    brain = FakeBrain(facts=["the user works on starburst 1200"])
    busy = [False]
    w, _ = make_worker(s, brain, is_turn_active=lambda: busy[0])
    busy[0] = True
    w.tick()                                   # segments but pauses LLM work
    assert brain.calls == []
    assert s.episode_stats()["pending"] == 1
    busy[0] = False
    w.tick()                                   # now it may run
    assert brain.calls != []
    facts, _ = s.list_facts(scopes=["user"], limit=10)
    assert len(facts) == 1                     # dedup: no second fact
    assert facts[0]["source"] == ""            # original untouched
    s.close()


def test_worker_failure_recorded_and_retried(tmp_path):
    s = seed_store(tmp_path)
    add_msgs(s, "riko", 2, 300, gap_min=1)
    bad = FakeBrain(raises=RuntimeError("LLM down"))
    w, _ = make_worker(s, bad)
    w.tick()                                   # segment + failed summarise
    eps, _ = s.list_episodes("riko")
    assert "LLM down" in eps[0]["error"]
    assert "LLM down" in w.status().get("last_error", "")
    good = FakeBrain(summary="Title: T — Summary: S.")
    w2, _ = make_worker(s, good)               # a later tick with a healthy LLM
    w2.tick()
    assert s.list_episodes("riko")[0][0]["summary"] == "S."
    s.close()


def test_worker_rolling_summary_debounce_and_coverage(tmp_path):
    s = seed_store(tmp_path)
    add_msgs(s, "riko", 20, 25, gap_min=1)     # one open run, 20 messages
    brain = FakeBrain(summary="Title: Ongoing — Summary: Long chat so far.")
    mem = {"recent_messages": 4}
    w, _ = make_worker(s, brain, mem=mem)
    w.tick()                                   # segment only (no LLM yet:
    # the open run is only summarised by the rolling pass — 16 dropped >= 8)
    eps, _ = s.list_episodes("riko")
    e = eps[0]
    assert e["status"] == "open"
    assert e["summary"] == "Long chat so far." and e["title"] == "Ongoing"
    assert e["rolling_through_msg_id"] == 16   # msgs 1..16 folded into the summary
    n = len(brain.calls)
    w.tick()                                   # nothing new dropped -> no call
    assert len(brain.calls) == n
    add_msgs(s, "riko", 5, 3, gap_min=0.4)     # 5 dropped: below the debounce
    w.tick()
    assert len(brain.calls) == n
    assert s.get_episode(e["id"])["rolling_through_msg_id"] == 16
    add_msgs(s, "riko", 4, 1, gap_min=0.2)     # now 9 dropped >= 8 -> updates
    w.tick()
    assert s.get_episode(e["id"])["rolling_through_msg_id"] == 25
    s.close()


def test_worker_embedding_sweep_and_embedder_off(tmp_path):
    s = seed_store(tmp_path)
    s.add_fact("a cat fact")                   # no vector yet
    emb = FakeEmbedder()
    w, _ = make_worker(s, FakeBrain(raises=AssertionError("no LLM needed")),
                       embedder=emb)
    w.tick()
    rows = s.embedded_rows("facts")
    assert rows and rows[0]["embed_model"] == "bge-small-en-v1.5"
    # with the embedder setting off, the sweep stores no new vectors
    w2, _ = make_worker(s, FakeBrain(), embedder=FakeEmbedder(),
                        mem={"embedder": "none"})
    s.add_fact("a dog fact")
    w2.tick()
    assert sum(1 for r in s.embedded_rows("facts") if r["embedding"]) == 1
    s.close()


def test_worker_thread_per_app_off_by_default(tmp_path):
    app = create_app(tmp_path / "d1", embedder=FakeEmbedder())
    w = app.state.memory_worker
    assert not w.running                       # tests never get the thread
    app2 = create_app(tmp_path / "d2", memory_defaults={"tick_s": 0.05},
                      embedder=FakeEmbedder())
    assert app2.state.memory_worker.running
    with TestClient(app2) as c:                # lifespan shutdown on exit
        assert c.app.state.memory_worker.running
    assert not app2.state.memory_worker.running
    assert not app.state.memory_worker.running


# ── request-builder placement (real chat turn, ScriptedLLM + fake embedder) ─

def ep_client(tmp_path, steps, llm_kwargs=None, memory_defaults=None):
    llm = ScriptedLLM(steps)
    app = create_app(tmp_path / "hubdata",
                     llm_defaults={"base_url": llm.base_url, "model": "auto"},
                     tools_defaults={"searxng_url": ""},
                     memory_defaults=memory_defaults or {},
                     embedder=FakeEmbedder())
    return TestClient(app), llm


def test_window_and_rolling_summary_placement(tmp_path):
    client, llm = ep_client(tmp_path, [{"content": "sure thing!"}],
                            memory_defaults={"recent_messages": 4})
    store = client.app.state.store
    add_msgs(store, "riko", 20, 25, gap_min=1)
    w = client.app.state.memory_worker
    w.tick()                                   # open episode + rolling summary
    client.post("/api/chat", json={"text": "where were we?", "source": "web"})
    msgs = llm.chat_requests[-1]["messages"]
    assert msgs[-1] == {"role": "user", "content": "where were we?"}
    windowed = msgs[1:-1]
    # rolling summary rides first, then the window (4) — the open episode is
    # fully covered; the summary is the ScriptedLLM's reply to the roll-up
    assert windowed[0]["role"] == "system"
    assert windowed[0]["content"].startswith("Earlier in this conversation:")
    assert "sure thing!" in windowed[0]["content"]
    body = [m for m in windowed if m["role"] != "system"]
    assert len(body) == 4
    assert body[-1]["content"] == "message number 19 content"
    # prefix stability: with the store unchanged, repeated builds produce the
    # byte-identical prefix + window parts (only the user message differs)
    d1 = client.post("/api/chat/debug-prompt", json={"text": "one"}).json()
    d2 = client.post("/api/chat/debug-prompt",
                     json={"text": "a much longer second probe sentence"}).json()
    assert d1["sections"]["prefix_tokens"] == d2["sections"]["prefix_tokens"]
    assert d1["sections"]["summary_tokens"] == d2["sections"]["summary_tokens"]
    assert d1["sections"]["window_tokens"] == d2["sections"]["window_tokens"]
    assert d2["sections"]["user_tokens"] > d1["sections"]["user_tokens"]


def test_window_capped_by_max_history(tmp_path):
    client, llm = ep_client(tmp_path, [{"content": "ok, noted!"}],
                            memory_defaults={"recent_messages": 16})
    client.put("/api/settings", json={"llm": {"max_history": 6}})
    store = client.app.state.store
    add_msgs(store, "riko", 30, 60, gap_min=1)
    client.post("/api/chat", json={"text": "hi", "source": "web"})
    msgs = llm.chat_requests[-1]["messages"]
    body = [m for m in msgs[1:-1] if m["role"] != "system"]
    assert len(body) == 6                      # min(16, max_history=6)
    d = client.post("/api/chat/debug-prompt", json={"text": "hi"}).json()
    assert d["window_size"] == 6 and d["max_history"] == 6
    assert d["sections"]["user_tokens"] > 0
    client.app.state.memory_worker.stop()


def test_recall_block_semantic_ranking_and_position(tmp_path):
    client, llm = ep_client(tmp_path, [{"content": "nice, I remember!"}])
    client.post("/api/memory", json={"text": "the user walks the dog Bruno daily"})
    client.post("/api/memory", json={"text": "the cat Miso sleeps on the keyboard"})
    client.post("/api/chat", json={"text": "how is my cat doing?", "source": "web"})
    msgs = llm.chat_requests[-1]["messages"]
    assert msgs[-1]["role"] == "user"
    vol = msgs[-2]                             # post-history system message
    assert vol["role"] == "system"
    recall = vol["content"][vol["content"].rindex("What you remember"):]
    lines = [l for l in recall.splitlines() if l.startswith("- ")]
    # LAT2 floor: the cat fact passes on cosine 1.0 (fake vectors); the dog
    # fact has cosine 0 AND no keyword overlap with "how is my cat doing?"
    # — it is exactly the irrelevant filler the floor exists to drop.
    assert len(lines) == 1
    assert "cat" in lines[0]


def test_prewarm_uses_the_memory_window(tmp_path):
    """Round M2 x prewarm (docs/CONVERSATION_MEMORY.md "Prewarm"): the
    prewarm payload leads with the SAME prefix + rolling summary + window
    the next real turn sends — byte-identical, and windowed at
    min(memory.recent_messages, llm.max_history), not max_history."""
    import time as _t
    client, llm = ep_client(tmp_path, [{"content": "hi!"},
                                       {"content": "all good!"}],
                            memory_defaults={"recent_messages": 6})
    store = client.app.state.store
    add_msgs(store, "riko", 30, 60, gap_min=1)
    r = client.post("/api/chat/prewarm", json={"source": "web"})
    assert r.status_code == 202
    deadline = _t.time() + 15
    while not llm.chat_requests and _t.time() < deadline:
        _t.sleep(0.02)
    assert llm.chat_requests, "prewarm request never arrived"
    pre = llm.chat_requests[-1]["messages"]
    body = [m for m in pre[1:-1] if m["role"] != "system"]
    assert len(body) == 6                      # windowed, not the raw 30
    client.post("/api/chat", json={"text": "hi riko", "source": "web"})
    real = llm.chat_requests[-1]["messages"]
    shared = len(pre) - 1                      # drop the prewarm's "(·)" line
    assert real[:shared] == pre[:shared]       # byte-identical lead-in


def test_routes_status_episodes_debug_prompt(tmp_path):
    client, _ = ep_client(tmp_path, [{"content": "ok!"}],
                          memory_defaults={"recent_messages": 8})
    store = client.app.state.store
    add_msgs(store, "riko", 210, 500, gap_min=2)   # >200-message history
    client.post("/api/memory", json={"text": "the user has a cat named Miso"})
    w = client.app.state.memory_worker
    w.tick()                                   # segment + first summarise
    st = client.get("/api/memory/status").json()
    assert st["worker"] == {"running": False}
    assert st["embedder"]["model"] == "bge-small-en-v1.5"  # holder model alias
    assert st["embedder"]["enabled"] is True
    assert st["episodes"]["total"] >= 1 and st["backfill"]["running"] is False
    eps = client.get("/api/memory/episodes").json()
    assert eps["total"] == client.get("/api/memory/status").json()["episodes"]["total"]
    first = eps["episodes"][0]
    detail = client.get(f"/api/memory/episodes/{first['id']}").json()
    assert detail["id"] == first["id"] and "summary" in detail
    assert client.get("/api/memory/episodes/99999").status_code == 404
    assert client.get("/api/memory/episodes", params={"persona": "nope"}
                      ).status_code == 422
    d = client.post("/api/chat/debug-prompt",
                    json={"text": "quick check"}).json()
    sec = d["sections"]
    assert d["window_size"] == 8 and d["window_messages"] == 8
    assert all(v > 0 for k, v in sec.items() if k != "summary_tokens")
    total = sum(sec.values())
    assert 0 < sec["prefix_tokens"] < total
    d2 = client.post("/api/chat/debug-prompt", json={"text": ""})
    assert d2.status_code == 422
    client.app.state.memory_worker.stop()


def test_embedder_none_setting_skips_vectors(tmp_path):
    client, llm = ep_client(tmp_path, [{"content": "ok!"}])
    assert client.put("/api/settings", json={"memory": {"embedder": "none"}}
                      ).status_code == 200
    st = client.get("/api/memory/status").json()
    assert st["embedder"]["enabled"] is False
    client.post("/api/memory", json={"text": "the user loves chess"})
    # remember-through-tool path also skipped embedding (fake holder would
    # have stored one otherwise): the fact stays vectorless until re-enabled
    client.post("/api/chat", json={"text": "chess time?", "source": "web"})
    rows = client.app.state.store.embedded_rows("facts")
    assert not any(r["embedding"] for r in rows)
    recall = llm.chat_requests[-1]["messages"][-2]["content"]
    assert "chess" in recall                   # keyword recall still works
    client.app.state.memory_worker.stop()


def test_embedder_holder_degrades_without_model(tmp_path):
    holder = EmbedderHolder()                  # default FastembedEmbedder
    if os.environ.get("RIKO_TEST_FASTEMBED") != "1":
        assert holder.embed(["warm"]) is None  # nothing loaded -> None, no raise


def test_migrate_v12_database_in_place(tmp_path):
    """A DB written by the PREVIOUS schema (a hub/store.py still at
    SCHEMA_VERSION 12, pulled with git) upgrades to v13 in place: episodes
    appear, the facts gain embedding/source columns, and old rows survive.

    The 'old schema' source is pinned to the newest commit whose
    hub/store.py still carries SCHEMA_VERSION = 12 — NOT the merge-base
    with feat/local-desktop: once M2 is merged there, the merge-base is
    already v13 and the migration being tested no longer exists."""
    repo = Path(__file__).resolve().parents[1]

    def git(*args):
        r = subprocess.run(["git", "-C", str(repo), *args],
                           capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else None

    old_src = None
    for rev in (git("log", "--format=%H", "--", "hub/store.py") or "").split():
        src = git("show", f"{rev}:hub/store.py")
        if src and "SCHEMA_VERSION = 12" in src:
            old_src = src                       # newest v12 store.py
            break
    if old_src is None:
        import pytest
        pytest.skip("no v12 hub/store.py reachable from this checkout")
    old_mod = tmp_path / "old_store.py"
    old_mod.write_text(old_src)
    # the pulled store uses the hub's dual-import style; make its fallback
    # imports (`import memory`) resolvable
    sys.path.insert(0, str(repo / "hub"))
    sys.path.insert(0, str(tmp_path))
    try:
        import importlib
        old_store = importlib.import_module("old_store")
        db = tmp_path / "hub.db"
        s = old_store.Store(db)
        pid = s.list_personas()[0]["id"] if s.list_personas() else "riko"
        if not s.list_personas():
            s.add_persona(pid="riko", name="Riko", system_prompt="s",
                          greeting="g", keywords="", tts_voice="Vivian")
            pid = "riko"
        s.add_fact("the user likes trains", pinned=True)
        s.add_message(pid, "user", "old question", "web")
        assert s.db.execute("PRAGMA user_version").fetchone()[0] == 12
        s.close()
    finally:
        sys.path.remove(str(tmp_path))
        sys.path.remove(str(repo / "hub"))
    s = Store(tmp_path / "hub.db")             # the NEW store opens the old DB
    # >= 13: later rounds (WC1 v14 conversations) migrate further in the
    # same open; this test only pins the v12 -> v13 part
    assert s.db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION >= 13
    tables = {r[0] for r in s.db.execute("SELECT name FROM sqlite_master")}
    assert {"episodes", "episodes_fts"} <= tables
    facts = s.list_facts(scopes=["user"], limit=10)[0]
    assert facts[0]["text"] == "the user likes trains"
    assert facts[0]["source"] == "" and facts[0]["embed_model"] == ""
    s.close()


# ── opt-in real-model smoke (skipped without RIKO_TEST_FASTEMBED=1) ─────────

def test_fastembed_real_model_smoke(tmp_path):
    if os.environ.get("RIKO_TEST_FASTEMBED") != "1":
        import pytest
        pytest.skip("opt-in: set RIKO_TEST_FASTEMBED=1 to load the real model")
    holder = EmbedderHolder()
    assert holder.warm(), holder.last_error
    a = holder.embed_one("the owner walks her dog Bruno every morning")
    b = holder.embed_one("Bruno the dog gets a daily walk with the owner")
    c = holder.embed_one("quarterly revenue grew by nine percent")
    from hub.embed import cosine_matrix
    assert cosine_matrix(a, [b])[0] > cosine_matrix(a, [c])[0]
