"""Read-aloud hub round (docs/READ_ALOUD.md): bookmark store + routes,
streamed uploads, the announce history row, the reading_list tool, the
intent matchers, the pre-act turn (real client-tool channel) and the
pitch-preserving TTS `speed` stretch.

The app is always built with create_app over a tmp data dir; the pre-act
turns use LiveHub/FakeDesktop from test_hub_clients (scratch ports).
"""
import hashlib
import io
import json
import math
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from fastapi.testclient import TestClient

from hub import intents
from hub.reading import time_stretch
from hub.server import create_app
from hub.store import Store
from hub.tools.reading_tools import build_reading_specs
from test_hub_clients import FakeDesktop, LiveHub, api
from test_hub_tools import ScriptedLLM
from conftest import system_text

DOC = "9f2c" + "0" * 28          # 32 lowercase hex
DOC2 = "ab12" + "f" * 28


def bm(**over):
    base = {"title": "Dune", "source": {"kind": "file",
                                        "path": "/home/user/Books/dune.epub"},
            "format": "epub", "size_bytes": 812345, "chapters_total": 24,
            "chapter_index": 2, "chapter_title": "The Spice",
            "paragraph_index": 14, "sentence_index": 1, "progress": 0.137,
            "status": "paused", "persona": "riko"}
    base.update(over)
    return base


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(tmp_path / "hubdata"))


# ── bookmarks ───────────────────────────────────────────────────────────────

def test_put_get_delete_bookmark_roundtrip(client):
    r = client.put(f"/api/reading/{DOC}", json=bm())
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["doc_key"] == DOC and b["title"] == "Dune"
    assert b["source"] == {"kind": "file", "path": "/home/user/Books/dune.epub"}
    assert b["chapters_total"] == 24 and b["chapter_index"] == 2
    assert b["status"] == "paused" and b["persona"] == "riko"
    assert b["created_at"].endswith("Z") and b["updated_at"].endswith("Z")
    assert b["last_read_at"] is None
    assert client.get(f"/api/reading/{DOC}").json() == b
    # upsert keeps created_at, updates the position
    r2 = client.put(f"/api/reading/{DOC}", json=bm(chapter_index=3,
                                                   progress=0.2))
    assert r2.json()["chapter_index"] == 3 and r2.json()["progress"] == 0.2
    assert r2.json()["created_at"] == b["created_at"]
    assert client.delete(f"/api/reading/{DOC}").status_code == 204
    assert client.get(f"/api/reading/{DOC}").status_code == 404
    assert client.get("/api/reading").json() == {"bookmarks": []}


def test_bookmark_validation_422(client):
    bad = [
        (bm(doc_key_field="x"), "unknown field"),
        ({**bm(), "extra": 1}, "unknown key"),
        (bm(progress=1.5), "progress range"),
        (bm(progress="0.5"), "progress type"),
        (bm(chapter_index=-1), "negative index"),
        (bm(chapter_index="2"), "index type"),
        (bm(status="napping"), "status enum"),
        (bm(format="mobi"), "format enum"),
        (bm(source={"kind": "gmail"}), "source kind"),
        (bm(source={"kind": "file"}), "missing path"),
        (bm(source={"kind": "upload", "upload_id": "u_1"}), "upload filename"),
        (bm(announce="sideways"), "announce enum"),
        (bm(title=None), "title type"),
    ]
    for body, why in bad:
        r = client.put(f"/api/reading/{DOC}", json=body)
        assert r.status_code == 422, (why, r.text)
    assert client.get("/api/reading/not-hex").status_code == 422
    assert client.get("/api/reading/" + "A" * 32).status_code == 422  # caps
    assert client.get("/api/reading/nonsense-key").status_code == 422
    assert client.get("/api/reading/nonsense-key").status_code == 422
    assert client.get("/api/reading/" + DOC).status_code == 404


def test_bookmark_list_filter_and_order(client):
    client.put(f"/api/reading/{DOC}", json=bm(status="reading"))
    client.put(f"/api/reading/{DOC2}", json=bm(title="Neuromancer",
                                               status="finished"))
    all_b = client.get("/api/reading").json()["bookmarks"]
    assert [b["title"] for b in all_b][0] == "Dune"   # status reading -> last_read now
    assert client.get("/api/reading?status=finished").json() \
        == {"bookmarks": [b for b in all_b if b["status"] == "finished"]}
    assert client.get("/api/reading?status=paused").json()["bookmarks"] == []
    assert client.get("/api/reading?status=zzz").status_code == 422


def test_resume_offline_delivered_false(client):
    assert client.post(f"/api/reading/{DOC}/resume").status_code == 404
    client.put(f"/api/reading/{DOC}", json=bm())
    r = client.post(f"/api/reading/{DOC}/resume").json()
    assert r == {"delivered": False, "reason": "no desktop online"}
    # a failed resume must not move last_read_at
    assert client.get(f"/api/reading/{DOC}").json()["last_read_at"] is None


# ── the announce history row ────────────────────────────────────────────────

def test_announce_writes_one_grey_history_row(client):
    r = client.put(f"/api/reading/{DOC}", json={**bm(), "announce": "start"})
    assert r.status_code == 200
    h = client.get("/api/history?persona=riko").json()["messages"]
    rows = [m for m in h if m.get("source") == "reading"]
    assert len(rows) == 1
    m = rows[0]
    assert m["role"] == "system"
    assert m["content"] == "Reading *Dune*, chapter 3 (The Spice)."
    assert m["meta"]["reading"] == {"doc_key": DOC, "title": "Dune",
                                    "chapter_index": 2,
                                    "chapter_title": "The Spice",
                                    "op": "start"}
    # resume wording; still one row per announce
    client.put(f"/api/reading/{DOC}", json={**bm(), "announce": "resume"})
    rows = [m for m in client.get("/api/history?persona=riko").json()["messages"]
            if m.get("source") == "reading"]
    assert len(rows) == 2
    assert rows[-1]["content"] == "Carrying on with *Dune*, chapter 3."
    # never a memory fact
    assert client.get("/api/memory").json()["facts"] == []
    # announce without an existing persona is a 422 (no silent history loss)
    r2 = client.put(f"/api/reading/{DOC2}",
                    json={**bm(), "announce": "start", "persona": "nobody"})
    assert r2.status_code == 422
    assert client.get(f"/api/reading/{DOC2}").status_code == 404
    # a plain PUT (no announce) adds no row
    client.put(f"/api/reading/{DOC}", json=bm(chapter_index=4))
    rows = [m for m in client.get("/api/history?persona=riko").json()["messages"]
            if m.get("source") == "reading"]
    assert len(rows) == 2


# ── uploads ─────────────────────────────────────────────────────────────────

def test_upload_stream_roundtrip(client, tmp_path):
    data = bytes(range(256)) * (2 * 1024 * 1024 // 256)   # ~2 MB
    r = client.post("/api/reading/uploads",
                    files={"file": ("dune.txt", data, "text/plain")})
    assert r.status_code == 201, r.text
    row = r.json()
    assert row["filename"] == "dune.txt" and row["format"] == "txt"
    assert row["size_bytes"] == len(data)
    assert row["sha256"] == hashlib.sha256(data).hexdigest()
    assert row["id"].startswith("u_")
    # stored on disk under reading_uploads, byte-exact; row id never trusts
    # the client name for the path
    on_disk = tmp_path / "hubdata" / "reading_uploads" / f"{row['id']}.txt"
    assert on_disk.read_bytes() == data
    # streamed fetch back
    g = client.get(f"/api/reading/uploads/{row['id']}")
    assert g.status_code == 200 and g.content == data
    assert row["id"] in [u["id"] for u in
                         client.get("/api/reading/uploads").json()["uploads"]]
    # 415 on an unknown extension, nothing left behind
    bad = client.post("/api/reading/uploads",
                      files={"file": ("evil.zip", b"PK\x03\x04", "app/zip")})
    assert bad.status_code == 415
    leftovers = [p.name for p in
                 (tmp_path / "hubdata" / "reading_uploads").iterdir()]
    assert leftovers == [f"{row['id']}.txt"]
    # read signal with no desktop online
    r2 = client.post(f"/api/reading/uploads/{row['id']}/read").json()
    assert r2 == {"delivered": False, "reason": "no desktop online"}
    assert client.post(f"/api/reading/uploads/{row['id']}/read",
                       json={"chapter": -2}).status_code == 422
    assert client.post(f"/api/reading/uploads/{row['id']}/read",
                       json={"chapter": "one"}).status_code == 422
    assert client.post("/api/reading/uploads/u_nope/read").status_code == 404
    # delete: row and file both go
    assert client.delete(f"/api/reading/uploads/{row['id']}").status_code == 204
    assert not on_disk.exists()
    assert client.get(f"/api/reading/uploads/{row['id']}").status_code == 404
    assert client.delete(f"/api/reading/uploads/{row['id']}").status_code == 404


def test_upload_cap_and_settings(client, tmp_path):
    s = client.get("/api/settings").json()
    assert s["reading"] == {"max_upload_mb": 512}
    assert s["reading_source"] == {"max_upload_mb": "default"}
    # blank = back to the default, like every other section
    assert client.put("/api/settings",
                      json={"reading": {"max_upload_mb": ""}}).status_code == 200
    assert client.get("/api/settings").json()["reading_source"] \
        == {"max_upload_mb": "default"}
    assert client.put("/api/settings",
                      json={"reading": {"max_upload_mb": 1}}).status_code == 200
    got = client.get("/api/settings").json()
    assert got["reading"] == {"max_upload_mb": 1}
    assert got["reading_source"] == {"max_upload_mb": "saved"}
    big = b"x" * (2 * 1024 * 1024)
    r = client.post("/api/reading/uploads",
                    files={"file": ("big.md", big, "text/markdown")})
    assert r.status_code == 413
    d = tmp_path / "hubdata" / "reading_uploads"
    assert list(d.iterdir()) == []          # the .part is cleaned up
    assert client.get("/api/reading/uploads").json() == {"uploads": []}
    assert client.put("/api/settings",
                      json={"reading": {"max_upload_mb": 0}}).status_code == 422
    assert client.put("/api/settings",
                      json={"reading": {"max_upload_mb": "lots"}}).status_code == 422
    # reset drops the section like the others
    assert client.post("/api/settings/reset", json={"reading": True}).status_code == 200
    assert client.get("/api/settings").json()["reading"] == {"max_upload_mb": 512}


# ── migration over an existing hub.db ───────────────────────────────────────

def test_v10_database_migrates(tmp_path):
    db = tmp_path / "hub.db"
    s = Store(db)
    s.add_message("riko", "user", "hello there", "test")
    s.close()
    # the old DB has no reading tables; opening it through Store must add
    # them without touching the messages
    s2 = Store(db)
    assert s2.list_bookmarks() == []
    assert s2.list_uploads() == []
    s2.upsert_bookmark(DOC, {k: v for k, v in bm().items()})
    assert s2.get_bookmark(DOC)["title"] == "Dune"
    msgs = s2.recent_messages("riko", 10)
    assert [m["content"] for m in msgs] == ["hello there"]
    s2.close()


# ── the reading_list hub tool ───────────────────────────────────────────────

def test_reading_list_tool_shape(tmp_path):
    store = Store(tmp_path / "hub.db")
    store.upsert_bookmark(DOC, bm(status="reading"))
    store.upsert_bookmark(DOC2, bm(title="Neuromancer", status="finished"))
    spec = build_reading_specs(store)[0]
    assert spec.name == "reading_list" and spec.source == "hub"
    assert spec.risk == "read"
    out = spec.run({})
    assert out["items"] == [{"title": "Dune", "chapter": 3,
                             "chapters_total": 24, "progress_pct": 14,
                             "last_read": "just now"}]
    assert out["message"].startswith("You're 14% into Dune (chapter 3 of 24)")
    assert "last read just now." in out["message"]
    store.delete_bookmark(DOC)
    out2 = spec.run({})
    assert out2["items"] == [] and "Nothing is in progress" in out2["message"]
    store.close()


# ── intent matchers (contract negatives included) ───────────────────────────

CTL_MATCH = [
    ("pause", "pause"), ("pause the book", "pause"),
    ("Okay Furina, pause, please", "pause"),
    ("stop reading", "stop"), ("stop the book", "stop"),
    ("resume", "resume"), ("continue reading", "resume"),
    ("carry on with my book", "resume"), ("keep reading", "resume"),
    ("next paragraph", "next_paragraph"),
    ("skip the paragraph", "next_paragraph"),
    ("back a paragraph", "previous_paragraph"),
    ("previous paragraph", "previous_paragraph"),
    ("next chapter", "next_chapter"),
    ("go to chapter 5", ("goto_chapter", 5)),
    ("chapter twelve", ("goto_chapter", 12)),
    ("skip to chapter twenty-second", ("goto_chapter", 22)),
    ("where are we in the book", "where"),
    ("where did we stop reading", "where"),
    # review R1 finding 3: chapter-skip phrasings are next_chapter
    ("Skip this chapter", "next_chapter"),
    ("skip the chapter", "next_chapter"),
    ("skip to the next chapter", "next_chapter"),
    ("skip a chapter", "next_chapter"),
]
CTL_SPARE = ["pause the movie", "stop talking", "did you pause it",
             "resume the game", "what are you reading",
             "I read a book yesterday", "where are we going with this",
             "tell me a story about a book", "read me a story",
             # review R1 finding 1: music phrasing never matches reading
             "pause the music", "stop the music", "next song",
             "skip this track", "skip", "next", "resume the music",
             "play", "pause spotify", "resume playback"]
START_MATCH = [
    ("read me Dune", {"query": "Dune"}),
    ("Okay Furina, read aloud ~/Books/dune.epub",
     {"path": "~/Books/dune.epub"}),
    ("read me chapter three of Dune", {"query": "Dune", "chapter": 3}),
    ("read The Hobbit to me", {"query": "Hobbit"}),
    ("continue reading Dune", {"query": "Dune"}),
    ("carry on with my book", {"source": "bookmark"}),
    ("read the file open in Kate", {"source": "kate"}),
    ("read the note Trips/Lisbon.md from the start",
     {"query": "Trips/Lisbon.md", "from_start": True}),
    ("read /home/user/books/dune.epub chapter five",
     {"path": "/home/user/books/dune.epub", "chapter": 5}),
    # review R1 finding 4: note -> obsidian hint, stripped connector;
    # Kate object phrasings -> kate; file/document -> file only with a
    # path-like or filename-like object
    ("Okay Furina, read me my note about the trip.",
     {"source": "obsidian", "query": "trip"}),
    ("read my obsidian note about lisbon",
     {"source": "obsidian", "query": "lisbon"}),
    ("read the note on home insurance",
     {"source": "obsidian", "query": "home insurance"}),
    ("what's open in Kate", {"source": "kate"}),
    ("read the file report.pdf", {"source": "file", "query": "report.pdf"}),
    ("read the document dune.epub", {"source": "file",
                                     "query": "dune.epub"}),
]
START_SPARE = ["I read a book yesterday", "what are you reading?",
               "have you read Dune", "read the room", "stop and just chat",
               "did I read that", "reading is fun",
               "can you read the news tomorrow", "read the news later",
               "what chapter are we on", "pause",
               # review R1 finding 2: generic creative asks — she makes
               # those up herself, no read-aloud pre-act
               "Read me a story.", "read me a poem", "read me a joke",
               "read me something", "read me anything",
               "read me something nice", "read me a funny story",
               "read me a short story", "read me the story",
               "read a joke to me", "read me some poetry"]


@pytest.mark.parametrize("text,expect", CTL_MATCH)
def test_control_matcher(text, expect):
    got = intents.detect_reading_control(text, ("Furina",))
    assert got is not None, text
    if isinstance(expect, tuple):
        assert got["action"] == expect[0] and got["chapter"] == expect[1]
    else:
        assert got["action"] == expect


@pytest.mark.parametrize("text", CTL_SPARE)
def test_control_matcher_spares(text):
    assert intents.detect_reading_control(text, ("Furina",)) is None


@pytest.mark.parametrize("text,expect", START_MATCH)
def test_start_matcher(text, expect):
    got = intents.detect_reading_start(text, ("Furina",))
    assert got is not None, text
    for k, v in expect.items():
        assert got[k] == v, (text, got)


@pytest.mark.parametrize("text", START_SPARE)
def test_start_matcher_spares(text):
    assert intents.detect_reading_start(text, ("Furina",)) is None


def test_mentions_never_pre_act_and_questions_stay_reads():
    # the parent's named negatives: a start must never fire; the guard
    # kind must not see them as action requests (read tools are fine)
    for text in ("I read a book yesterday", "what are you reading?"):
        assert intents.detect_reading_start(text, ("Furina",)) is None
        assert intents.detect_reading_control(text, ("Furina",)) is None
        assert intents.detect_action_request(text, ("Furina",)) is False
        assert intents.detect_action_request_kind(text, ("Furina",)) is None


def test_claim_and_promise_vocabulary():
    assert intents.promises_action("I'll read it to you.")
    assert intents.promises_action("I'll start reading chapter three.")
    assert intents.claims_completed_action("Starting chapter three!")
    assert intents.claims_completed_action("Pausing the book now.")
    assert intents.claims_completed_action("I picked it up where we left off.")
    # honest answers stay untouched
    assert not intents.promises_action("Dune is a good book.")
    assert not intents.claims_completed_action("I read that last year.")


# ── the pre-act through the client-tool channel (real HTTP) ─────────────────

READ_TOOLS = [
    {"name": "read_aloud", "risk": "act",
     "description": "Start a read-aloud session on the desktop",
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string"}, "path": {"type": "string"}}}},
    {"name": "reading_control", "risk": "act",
     "description": "Command the running read-aloud session",
     "parameters": {"type": "object", "properties": {
         "action": {"type": "string"}}}},
]


def answer_ok(req):
    if req["tool"] == "read_aloud":
        return {"ok": True, "result": {
            "message": "Started reading Dune from chapter 3.",
            "title": "Dune", "chapter_index": 2, "chapters_total": 24,
            "chapter_title": "The Spice", "resumed": False}}
    if req["tool"] == "reading_control":
        return {"ok": True, "result": {
            "message": "Reading paused.", "state": "paused"}}
    return {"ok": True, "result": {}}


@pytest.fixture
def hub_ws(tmp_path):
    made = []

    def build(steps, tools=READ_TOOLS, answer=answer_ok):
        llm = ScriptedLLM(steps)
        made.append(llm)
        hub = LiveHub(llm, tmp_path)
        made.append(hub)
        desk = FakeDesktop(hub, tools=tools, answer=answer)
        made.append(desk)
        return hub, llm, desk

    yield build
    for m in reversed(made):
        if isinstance(m, FakeDesktop):
            m.close()
        else:
            m.stop()


def chat(hub, text):
    return requests.post(f"{api(hub)}/api/chat", json={"text": text},
                         timeout=30).json()


def test_preact_start_runs_read_aloud_and_injects(hub_ws):
    hub, llm, desk = hub_ws(
        [{"content": "Starting Dune from chapter three now."}])
    res = chat(hub, "read me Dune")
    assert res["reply"] == "Starting Dune from chapter three now."
    calls = [r for r in desk.seen if r["tool"] == "read_aloud"]
    assert len(calls) == 1
    assert calls[0]["arguments"] == {"query": "Dune"}
    assert res["tools_used"] and res["tools_used"][0]["auto"] is True
    assert res["tools_used"][0]["tool"].endswith("__read_aloud")
    # the injected block makes her reply one honest line about the result
    sysmsg = system_text(llm.chat_requests[0]["messages"])
    assert "Started reading Dune from chapter 3." in sysmsg
    assert "ONE short honest line" in sysmsg
    # logged auto like the workspace pre-act
    log = requests.get(f"{api(hub)}/api/tools/log", timeout=10).json()["entries"]
    entry = [e for e in log if e["tool"].endswith("__read_aloud")][0]
    assert entry["approval"].startswith("auto") and entry["ok"] is True


def test_preact_control_runs_reading_control(hub_ws):
    hub, llm, desk = hub_ws([{"content": "Pausing it for you."}])
    res = chat(hub, "Okay Furina, pause the book, please")
    calls = [r for r in desk.seen if r["tool"] == "reading_control"]
    assert len(calls) == 1 and calls[0]["arguments"] == {"action": "pause"}
    assert res["tools_used"][0]["label"] == "pausing the reading"


def test_preact_failure_is_honest(hub_ws):
    def boom(req):
        return {"ok": False, "error": "viewer refused to start"}
    hub, llm, desk = hub_ws([{"content": "The desktop viewer refused."}],
                            answer=boom)
    res = chat(hub, "read me Dune")
    sysmsg = system_text(llm.chat_requests[0]["messages"])
    assert "viewer refused to start" in sysmsg
    assert res["tools_used"][0]["label"].startswith("starting read-aloud")


def test_no_preact_for_mentions_or_offline(hub_ws):
    hub, llm, desk = hub_ws([{"content": "That book is a classic!"}])
    res = chat(hub, "I read a book yesterday")
    assert desk.seen == [] and res["tools_used"] == []
    res2 = chat(hub, "what are you reading?")
    assert desk.seen == [] and res2["tools_used"] == []


def test_no_preact_without_reading_tools(hub_ws):
    hub, llm, desk = hub_ws([{"content": "Sure, I can read that to you."}],
                            tools=[{"name": "open_app", "risk": "act",
                                    "description": "open an app",
                                    "parameters": {}}])
    chat(hub, "read me Dune")
    assert desk.seen == []


# ── review R1 finding 1: bare control verbs gate on a live session ────────

def test_control_gate_ok_status_and_window():
    import datetime
    from hub.reading import control_gate_ok
    now = datetime.datetime(2026, 11, 19, 12, 0, 0,
                            tzinfo=datetime.timezone.utc)
    reading = {"status": "reading", "last_read_at": "2026-11-19T11:00:00Z"}
    assert control_gate_ok(reading, "pause", now=now)
    assert control_gate_ok(reading, "next_chapter", now=now)
    assert not control_gate_ok(reading, "resume", now=now)  # needs paused
    paused = {"status": "paused", "last_read_at": "2026-11-19T11:59:00Z"}
    assert control_gate_ok(paused, "resume", now=now)
    assert not control_gate_ok(paused, "pause", now=now)
    stale = {"status": "reading", "last_read_at": "2026-11-18T23:00:00Z"}
    assert not control_gate_ok(stale, "pause", now=now)     # >12 h
    assert not control_gate_ok(None, "pause", now=now)
    assert not control_gate_ok({}, "pause", now=now)
    done = {"status": "finished", "last_read_at": "2026-11-19T11:00:00Z"}
    assert not control_gate_ok(done, "pause", now=now)
    assert not control_gate_ok({"status": "reading"}, "pause", now=now)
    assert not control_gate_ok({"status": "reading", "last_read_at": "x"},
                               "pause", now=now)


SPOTIFY_TOOL = {"name": "spotify_control", "risk": "act",
                "description": "Command Spotify playback",
                "parameters": {"type": "object",
                               "properties": {"action": {"type": "string"}}}}


def _music_answer(req):
    if req["tool"].endswith("spotify_control"):
        return {"ok": True, "approved": True,
                "result": {"message": "Spotify paused."}}
    return answer_ok(req)


def test_bare_pause_without_live_reading_goes_to_music(hub_ws):
    # 'Pause.' with no bookmark at all: no reading pre-act — the LLM is
    # free to call spotify_control like any other turn.
    hub, llm, desk = hub_ws(
        [{"tool_calls": [{"id": "s1", "name": "desktop__spotify_control",
                          "arguments": '{"action": "pause"}'}]},
         {"content": "Pausing Spotify."}],
        tools=READ_TOOLS + [SPOTIFY_TOOL], answer=_music_answer)
    res = chat(hub, "Pause.")
    assert [r for r in desk.seen if r["tool"] == "reading_control"] == []
    assert res["tools_used"] and res["reply"] == "Pausing Spotify."
    assert [r for r in desk.seen
            if r["tool"].endswith("spotify_control")][0]["arguments"] == \
        {"action": "pause"}


def test_bare_pause_with_active_reading_pre_acts(hub_ws):
    hub, llm, desk = hub_ws([{"content": "Pausing the book for you."}],
                            tools=READ_TOOLS + [SPOTIFY_TOOL])
    r = requests.put(f"{api(hub)}/api/reading/{DOC}",
                     json=bm(status="reading"), timeout=10)
    assert r.status_code == 200, r.text
    res = chat(hub, "Pause.")
    calls = [r for r in desk.seen if r["tool"] == "reading_control"]
    assert len(calls) == 1 and calls[0]["arguments"] == {"action": "pause"}
    assert [r for r in desk.seen
            if r["tool"].endswith("spotify_control")] == []
    assert res["reply"] == "Pausing the book for you."


def test_bare_resume_needs_paused_bookmark(hub_ws):
    hub, llm, desk = hub_ws([{"content": "Carrying on then."}],
                            tools=READ_TOOLS + [SPOTIFY_TOOL])
    # paused bookmark with a fresh last_read_at: pause (reading first),
    # then pause it — the way a real session leaves the row
    requests.put(f"{api(hub)}/api/reading/{DOC}", json=bm(status="reading"),
                 timeout=10)
    requests.put(f"{api(hub)}/api/reading/{DOC}", json=bm(status="paused"),
                 timeout=10)
    res = chat(hub, "Pause.")
    assert [r for r in desk.seen if r["tool"] == "reading_control"] == []
    res = chat(hub, "Resume.")
    calls = [r for r in desk.seen if r["tool"] == "reading_control"]
    assert len(calls) == 1 and calls[0]["arguments"] == {"action": "resume"}


def test_nouned_control_always_pre_acts(hub_ws):
    # 'next chapter' names the object — no bookmark needed
    hub, llm, desk = hub_ws([{"content": "On to the next chapter."}],
                            tools=READ_TOOLS + [SPOTIFY_TOOL])
    chat(hub, "skip this chapter")
    calls = [r for r in desk.seen if r["tool"] == "reading_control"]
    assert len(calls) == 1
    assert calls[0]["arguments"] == {"action": "next_chapter"}


def test_resume_signal_delivered_with_online_client(hub_ws):
    hub, llm, desk = hub_ws([{"content": "hi."}])
    requests.put(f"{api(hub)}/api/reading/{DOC}", json=bm(), timeout=10)
    r = requests.post(f"{api(hub)}/api/reading/{DOC}/resume", timeout=10)
    assert r.json() == {"delivered": True}
    got = requests.get(f"{api(hub)}/api/reading/{DOC}", timeout=10).json()
    assert got["last_read_at"] is not None
    r2 = requests.post(f"{api(hub)}/api/reading/{DOC}/read-not-a-route",
                       timeout=10)
    assert r2.status_code == 404


# ── reading-STATE honesty (live bug 2026-11-19: false 'it's reading now') ──

STATUS_TOOLS = READ_TOOLS + [
    {"name": "reading_status", "risk": "read",
     "description": "Report the desktop read-aloud state (read-only)",
     "parameters": {"type": "object", "properties": {}}},
]


def answer_state(state="idle"):
    def answer(req):
        if req["tool"] == "reading_status":
            if state == "idle":
                return {"ok": True, "result": {
                    "state": "idle", "title": None, "progress": None,
                    "message": "Nothing is reading right now."}}
            return {"ok": True, "result": {
                "state": state, "title": "Dune", "progress": 0.137,
                "message": "Reading Dune (chapter 3 of 24, 14% read)."}}
        return answer_ok(req)
    return answer


def test_status_question_reads_state_and_injects(hub_ws):
    hub, llm, desk = hub_ws([{"content": "Nothing is reading right now."}],
                            tools=STATUS_TOOLS, answer=answer_state("idle"))
    res = chat(hub, "have you read it out?")
    assert res["reply"] == "Nothing is reading right now."
    calls = [r for r in desk.seen if r["tool"] == "reading_status"]
    assert len(calls) == 1 and calls[0]["arguments"] == {}
    assert res["tools_used"] and res["tools_used"][0]["auto"] is True
    assert res["tools_used"][0]["tool"].endswith("__reading_status")
    sysmsg = system_text(llm.chat_requests[0]["messages"])
    assert "reading_status" in sysmsg and '"idle"' in sysmsg
    assert "ONE short honest line" in sysmsg
    # the state read is auditable in the tool log, logged auto
    log = requests.get(f"{api(hub)}/api/tools/log", timeout=10).json()["entries"]
    entry = [e for e in log if e["tool"].endswith("__reading_status")][0]
    assert entry["approval"].startswith("auto") and entry["ok"] is True


def test_status_claim_guard_retries_once(hub_ws):
    # the live #777/#779 shape: she claims 'It's reading right now.' while
    # the desktop says idle -> one retry with the state nudge
    hub, llm, desk = hub_ws(
        [{"content": "It's reading right now."},
         {"content": "Sorry — nothing is reading; it finished."}],
        tools=STATUS_TOOLS, answer=answer_state("idle"))
    res = chat(hub, "are you reading?")
    assert res["reply"] == "Sorry — nothing is reading; it finished."
    assert len(llm.chat_requests) == 2
    nudge = llm.chat_requests[1]["messages"][-1]["content"]
    assert "'idle'" in nudge
    # the state is read once: the retry re-uses the injected truth
    assert len([r for r in desk.seen if r["tool"] == "reading_status"]) == 1


def test_status_claim_allowed_while_reading(hub_ws):
    hub, llm, desk = hub_ws(
        [{"content": "It's reading right now — Dune, chapter three."}],
        tools=STATUS_TOOLS, answer=answer_state("reading"))
    res = chat(hub, "is it still reading?")
    assert res["reply"] == "It's reading right now — Dune, chapter three."
    assert len(llm.chat_requests) == 1


def test_status_read_failure_stays_honest(hub_ws):
    def boom(req):
        if req["tool"] == "reading_status":
            return {"ok": False, "error": "desktop offline"}
        return answer_ok(req)
    hub, llm, desk = hub_ws(
        [{"content": "I can't see the reading state right now."}],
        tools=STATUS_TOOLS, answer=boom)
    chat(hub, "did you finish?")
    sysmsg = system_text(llm.chat_requests[0]["messages"])
    assert "desktop offline" in sysmsg
    assert "cannot see the reading state" in sysmsg


def test_offline_status_falls_back_to_fresh_bookmark(hub_ws):
    # no reading_status offered: the hub's own fresh bookmark is the truth
    hub, llm, desk = hub_ws([{"content": "It's reading right now."},
                             {"content": "It finished a bit ago, actually."}],
                            tools=READ_TOOLS)
    for status, prog in (("reading", 0.5), ("finished", 1.0)):
        r = requests.put(f"{api(hub)}/api/reading/{DOC}",
                         json=bm(status=status, progress=prog), timeout=10)
        assert r.status_code == 200, r.text
    res = chat(hub, "are you reading?")
    assert res["reply"] == "It finished a bit ago, actually."
    assert [r for r in desk.seen
            if r["tool"] == "reading_status"] == []


def test_status_vocab():
    d = intents.detect_reading_status_question
    for line in ("have you read it out?", "are you reading?",
                 "are you still reading it", "is it reading?",
                 "is the book still playing", "did you finish?",
                 "have you started reading?", "what are you reading?",
                 "did you read speaking_test out loud?",
                 "are you reading right now?", "did you read it aloud?"):
        assert d(line) is not None, line
    for line in ("I read a book yesterday", "read me Dune",
                 "are you reading my mind?", "did you finish the dishes?",
                 "what are we doing tomorrow", "pause the book",
                 "carry on with my book", "read the file open in kate",
                 "what did you read yesterday"):
        assert d(line) is None, line
    assert intents.claims_reading_active("It's reading right now.")
    assert intents.claims_reading_active("Reading it now.")
    assert intents.claims_reading_active("I'm still reading it.")
    assert not intents.claims_reading_active("It finished two minutes ago.")
    assert not intents.claims_reading_active("I read it yesterday.")


# ── TTS speed (pitch-preserving stretch) ────────────────────────────────────

RATE = 24000


def tone_wav(seconds=1.0, freq=440.0, rate=RATE):
    import numpy as np
    n = int(seconds * rate)
    t = np.arange(n) / rate
    pcm = (12000 * np.sin(2 * math.pi * freq * t)).astype("<i2")
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    return b.getvalue()


def analyse(wav):
    """Dominant frequency (Hz) + duration (s) of a PCM16 mono WAV, numpy FFT."""
    import numpy as np
    with wave.open(io.BytesIO(wav), "rb") as w:
        rate, raw = w.getframerate(), w.readframes(w.getnframes())
    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float64)
    # taper the edges so the WSOLA seams cannot smear the peak
    win = np.hanning(len(samples))
    spec = np.abs(np.fft.rfft(samples * win))
    freqs = np.fft.rfftfreq(len(samples), 1.0 / rate)
    band = (freqs > 100.0) & (freqs < 1200.0)
    peak = freqs[band][int(np.argmax(spec[band]))]
    return float(peak), len(samples) / rate


class FakeToneTTS:
    """Minimal breeze stand-in whose speech is a pure 440 Hz tone."""

    def __init__(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(length)
                if self.path == "/v1/audio/speech":
                    body = tone_wav()
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def do_GET(self):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def tts_client(tmp_path):
    tts = FakeToneTTS()
    app = create_app(tmp_path / "hubdata",
                     llm_defaults={"base_url": "http://127.0.0.1:1/v1",
                                   "model": "auto"},
                     tts_defaults={"base_url": tts.base_url})
    yield TestClient(app), tts
    tts.stop()


def test_time_stretch_unit():
    w = tone_wav(seconds=0.5)
    assert time_stretch(w, 1.0) is w              # untouched bytes
    for speed in (0.75, 1.5):
        out = time_stretch(w, speed)
        freq, dur = analyse(out)
        assert abs(freq - 440.0) / 440.0 < 0.03, (speed, freq)
        assert abs(dur - 0.5 / speed) / (0.5 / speed) < 0.05, (speed, dur)


def test_tts_speed_stretches_and_validates(tts_client):
    client, tts = tts_client
    base = client.post("/api/tts", json={"text": "Hello there.",
                                         "persona": "riko"})
    assert base.status_code == 200, base.text
    # speed 1.0 (and an omitted speed) return the exact same bytes
    one = client.post("/api/tts", json={"text": "Hello there.",
                                        "persona": "riko", "speed": 1.0})
    assert one.status_code == 200 and one.content == base.content
    slow = client.post("/api/tts", json={"text": "Hello there.",
                                         "persona": "riko", "speed": 0.75})
    fast = client.post("/api/tts", json={"text": "Hello there.",
                                         "persona": "riko", "speed": 1.5})
    assert slow.status_code == fast.status_code == 200
    for r, speed in ((slow, 0.75), (fast, 1.5)):
        freq, dur = analyse(r.content)
        assert abs(freq - 440.0) / 440.0 < 0.03, (speed, freq)
        assert abs(dur - 1.0 / speed) / (1.0 / speed) < 0.05, (speed, dur)
    for bad in (0.49, 2.01, "fast", True, None):
        assert client.post("/api/tts", json={"text": "x", "persona": "riko",
                                             "speed": bad}).status_code == 422
