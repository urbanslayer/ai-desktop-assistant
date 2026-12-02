"""Round WC3 (docs/WEBCHAT.md "WC3 hub extras"): regenerate, edit-last,
attachments (upload / sniffing / caps / traversal / turn parts / history
placeholders / sweep), model capabilities, auto titles, search, export,
schema v15 and the health public chat port.

The fake LLM is the probe's own (scripts/webchat_cross_system_probe.py
`FakeLLM`): /v1/models in radiance's REAL captured shapes (a resident entry
with `capabilities`, a cold one without) and really-streamed chat
completions, so hub/brain.py's streaming path runs end to end. TestClient
only; no real devices or owner config (tests/conftest.py).
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub import attachments as A
from hub import conversations as C
from hub.chat_listener import parse_public_port
from hub.model_caps import ModelCaps
from hub.server import create_app
from hub.store import SCHEMA_VERSION, Store

REPO = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location(
    "webchat_probe", REPO / "scripts" / "webchat_cross_system_probe.py")
assert _spec and _spec.loader
probe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(probe)
FakeLLM, tiny_png, message_text = probe.FakeLLM, probe.tiny_png, probe.message_text
RESIDENT, COLD = probe.RESIDENT_ENTRY, probe.COLD_ENTRY


@pytest.fixture
def hub(tmp_path):
    llm = FakeLLM()
    app = create_app(tmp_path / "hubdata",
                     llm_defaults={"base_url": llm.base_url, "model": "auto"},
                     tools_defaults={"searxng_url": ""})
    app.state.conv_notify.interval_s = 0.0
    client = TestClient(app)
    client.put("/api/settings", json={"memory": {"embedder": "none"}})
    yield app, client, llm
    llm.close()


def sse(resp):
    out, event = [], None
    for line in resp.iter_lines():
        if isinstance(line, bytes):
            line = line.decode()
        if line.startswith("event: "):
            event = line[7:]
        elif line.startswith("data: "):
            out.append((event, json.loads(line[6:])))
            event = None
    return out


def post_sse(client, path, body=None, status=200):
    with client.stream("POST", path, json=body or {}) as r:
        if r.status_code != 200:
            r.read()
            assert r.status_code == status, r.text
            return r.status_code, r.json()
        assert status == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        return 200, sse(r)


def turn(client, cid, text, **extra):
    st, evs = post_sse(client, f"/api/conversations/{cid}/chat", {"text": text, **extra})
    assert st == 200
    assert evs[-1][0] == "done", evs[-3:]
    return evs


def new_chat(client, **body):
    r = client.post("/api/conversations", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def messages(client, cid):
    return client.get(f"/api/conversations/{cid}/messages").json()["messages"]


def upload(client, cid, name, data, mime="application/octet-stream"):
    return client.post(f"/api/conversations/{cid}/attachments",
                       files={"file": (name, data, mime)})


def age_rows(store, cid, hours=3):
    old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours * 3600))
    store.db.execute("UPDATE messages SET created_at=? WHERE conversation_id=?", (old, cid))
    store.db.commit()


# ── schema v15 ─────────────────────────────────────────────────────────────

def _old_store_source(marker: str) -> str | None:
    """Newest hub/store.py blob carrying `marker` (pinned by CONTENT)."""
    def git(*args):
        r = subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, text=True)
        return r.stdout if r.returncode == 0 else None
    for rev in (git("log", "--format=%H", "--", "hub/store.py") or "").split():
        src = git("show", f"{rev}:hub/store.py")
        if src and marker in src:
            return src
    return None


def test_migrate_real_v14_database_to_v15(tmp_path):
    src = _old_store_source("SCHEMA_VERSION = 14\n")
    if src is None:
        pytest.skip("no v14 hub/store.py reachable from this checkout")
    (tmp_path / "old_store_v14.py").write_text(src)
    sys.path.insert(0, str(REPO / "hub"))
    sys.path.insert(0, str(tmp_path))
    try:
        sys.modules.pop("old_store_v14", None)
        old = importlib.import_module("old_store_v14")
        s = old.Store(tmp_path / "hub.db")
        s.add_persona(pid="riko", name="Riko", keywords=[], system_prompt="s",
                      greeting="g", tts_voice="v")
        s.create_conversation("c_abcdefghijkl", "riko", "chat", title="Kiwi chat")
        m1 = s.add_message("riko", "user", "do kiwis like c++ code?", "web")
        m2 = s.add_message("riko", "assistant", "kiwis prefer mangos", "webchat",
                           conversation_id="c_abcdefghijkl")
        assert s.db.execute("PRAGMA user_version").fetchone()[0] == 14
        assert not s.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='messages_fts'").fetchone()
        s.close()
    finally:
        sys.modules.pop("old_store_v14", None)
        sys.path.remove(str(tmp_path))
        sys.path.remove(str(REPO / "hub"))

    st = Store(tmp_path / "hub.db")
    assert st.db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 15
    assert st.messages_fts_enabled
    # backfilled: both old rows are searchable
    hits = st.search_conversations("kiwis", C.fts_query("kiwis"), C.like_escape("kiwis"))
    assert {h["message_id"] for h in hits if h["message_id"]} == {m1, m2}
    # in sync on insert / delete
    m3 = st.add_message("riko", "user", "papaya time", "web")
    assert [h["message_id"] for h in st.search_conversations(
        "papaya", C.fts_query("papaya"), "papaya")] == [m3]
    st.delete_messages([m3])
    assert st.search_conversations("papaya", C.fts_query("papaya"), "papaya") == []
    cols = {r["name"] for r in st.db.execute("PRAGMA table_info(attachments)")}
    assert {"id", "conversation_id", "name", "kind", "mime", "size",
            "message_id", "created_at"} <= cols
    st.close()
    st = Store(tmp_path / "hub.db")          # idempotent reopen: no double index
    assert st.db.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0] == 2
    st.close()


# ── search ─────────────────────────────────────────────────────────────────

def test_fts_query_escapes_everything():
    assert C.fts_query("") == ""
    assert C.fts_query('   "  ') == ""
    assert C.fts_query("kiwi") == '"kiwi"*'
    assert C.fts_query('c++ "foo') == '"c++" """foo"*'
    assert C.fts_query("a AND b") == '"a" "AND" "b"*'
    assert C.like_escape("50%_x\\") == "50\\%\\_x\\\\"


def test_search_route_punctuation_titles_first_and_sync(hub):
    app, c, llm = hub
    a = new_chat(c, title="Mango planning")
    turn(c, a["id"], "I want to plan a mango harvest with c++ tooling")
    b = new_chat(c)
    turn(c, b["id"], "nothing about fruit here")
    for q in ['c++ "foo', '"', "AND OR NOT", "a:b", "*", "(", "NEAR(", "'", "%_",
              "-x", "^", "}{", "\\"]:
        r = c.get("/api/conversations/search", params={"q": q})
        assert r.status_code == 200, (q, r.text)
        assert isinstance(r.json()["results"], list)
    res = c.get("/api/conversations/search", params={"q": "mango"}).json()["results"]
    assert res[0] == {"conversation_id": a["id"], "title": "Mango planning",
                      "message_id": None, "role": None, "snippet": "",
                      "created_at": res[0]["created_at"]}
    hits = [r for r in res if r["message_id"]]
    assert hits and all(r["conversation_id"] == a["id"] for r in hits)
    user_hit = next(r for r in hits if r["role"] == "user")
    assert "[mango]" in user_hit["snippet"].lower()
    assert set(user_hit) == {"conversation_id", "title", "message_id", "role",
                             "snippet", "created_at"}
    # c++ matches as the token 'c'... and does not raise; prefix search works
    assert any(r["message_id"] for r in c.get(
        "/api/conversations/search", params={"q": "harv"}).json()["results"])
    # deleting the message removes it from the index
    c.delete(f"/api/conversations/{a['id']}/messages/{user_hit['message_id']}")
    res2 = c.get("/api/conversations/search", params={"q": "harvest"}).json()["results"]
    assert user_hit["message_id"] not in [r["message_id"] for r in res2]
    # deleting the chat removes all of its hits
    c.delete(f"/api/conversations/{a['id']}")
    assert c.get("/api/conversations/search", params={"q": "mango"}).json()["results"] == []
    assert c.get("/api/conversations/search", params={"q": ""}).json() == {"results": []}


def test_literal_routes_registered_before_the_id_route(hub):
    app, c, llm = hub
    paths = [getattr(r, "path", "") for r in app.routes]
    i_id = paths.index("/api/conversations/{conversation_id}")
    assert paths.index("/api/conversations/search") < i_id
    assert paths.index("/api/conversations/capabilities") < i_id
    assert c.get("/api/conversations/capabilities").status_code == 200


# ── capabilities ───────────────────────────────────────────────────────────

def test_capabilities_from_the_resolved_models_entry(hub):
    app, c, llm = hub
    assert c.get("/api/conversations/capabilities").json() == \
        {"images": True, "model": "flashnext"}
    # explicit model whose entry has NO capabilities key (cold) -> false
    c.put("/api/settings", json={"llm": {"model": "artemis"}})
    assert c.get("/api/conversations/capabilities").json() == \
        {"images": False, "model": "artemis"}
    c.put("/api/settings", json={"llm": {"model": "nope-not-listed"}})
    assert c.get("/api/conversations/capabilities").json()["images"] is False
    c.put("/api/settings", json={"llm": {"model": "auto"}})
    llm.set_images(False)
    c.put("/api/settings", json={"llm": {"temperature": 0.5}})   # invalidates cache
    assert c.get("/api/conversations/capabilities").json() == \
        {"images": False, "model": "flashnext"}


def test_model_caps_cache_and_failures():
    calls = []
    now = [100.0]

    def fetch(base, key):
        calls.append(base)
        if base.endswith("down"):
            raise OSError("refused")
        return [RESIDENT, COLD]

    caps = ModelCaps(fetch=fetch, clock=lambda: now[0])
    s = {"base_url": "http://x/v1", "model": "auto"}
    assert caps.get(s) == {"images": True, "model": "flashnext"}
    assert caps.get(s) == {"images": True, "model": "flashnext"}
    assert len(calls) == 1                      # cached
    now[0] += 61
    caps.get(s)
    assert len(calls) == 2                      # 60 s TTL
    assert caps.get({"base_url": "http://down", "model": "auto"}) == \
        {"images": False, "model": ""}
    assert caps.get({"base_url": "", "model": "auto"}) == {"images": False, "model": ""}
    assert caps.get(dict(s, model="artemis"))["images"] is False


# ── attachments: upload validation + storage ──────────────────────────────

def test_upload_sniffing_caps_and_storage(hub, tmp_path):
    app, c, llm = hub
    a = new_chat(c)
    cid = a["id"]
    r = upload(c, cid, "notes.md", b"# hi\n", "text/markdown")
    assert r.status_code == 201
    t = r.json()
    assert set(t) == {"id", "name", "kind", "mime", "size"}
    assert t["kind"] == "text" and t["name"] == "notes.md" and t["size"] == 5
    assert A.ID_RE.match(t["id"])
    root = tmp_path / "hubdata" / "attachments"
    assert (root / cid / t["id"]).read_bytes() == b"# hi\n"
    # magic bytes decide, not the name
    r = upload(c, cid, "photo.png", b"I am plain text, not a PNG")
    assert r.status_code == 422 and "content" in r.json()["detail"]
    r = upload(c, cid, "picture.txt", tiny_png())
    assert r.status_code == 201 and r.json()["kind"] == "image" \
        and r.json()["mime"] == "image/png"
    for name, data in [("x.jpg", b"\xff\xd8\xff\xe0" + b"0" * 20),
                       ("x.gif", b"GIF89a" + b"0" * 20),
                       ("x.webp", b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"0" * 10)]:
        r = upload(c, cid, name, data)
        assert r.status_code == 201 and r.json()["kind"] == "image", name
    assert upload(c, cid, "tool.exe", b"MZ\x90\x00").status_code == 415
    assert upload(c, cid, "noext", b"hello").status_code == 415
    assert upload(c, cid, "latin1.txt", "café".encode("latin-1")).status_code == 422
    assert upload(c, cid, "nul.txt", b"a\x00b").status_code == 422
    assert upload(c, cid, "empty.txt", b"").status_code == 422
    # size caps
    assert upload(c, cid, "big.txt", b"a" * (256 * 1024 + 1)).status_code == 413
    assert upload(c, cid, "ok.txt", b"a" * (256 * 1024)).status_code == 201
    big_png = tiny_png() + b"\x00" * (8 * 1024 * 1024)
    assert upload(c, cid, "big.png", big_png).status_code == 413
    # hostile names: display-only, never a path
    r = upload(c, cid, "../../../etc/passwd.txt", b"root:x")
    assert r.status_code == 201
    h = r.json()
    assert h["name"] == "passwd.txt" and A.ID_RE.match(h["id"])
    assert (root / cid / h["id"]).is_file()
    assert not any(p.name.startswith("passwd") for p in (tmp_path).rglob("*"))
    r = upload(c, cid, "..\\..\\win.ini", b"[x]")
    assert r.status_code == 201 and r.json()["name"] == "win.ini"
    # unknown conversation
    assert upload(c, "c_nonexistent00", "a.txt", b"x").status_code == 404
    # GET: right chat only, hostile ids 404
    got = c.get(f"/api/conversations/{cid}/attachments/{t['id']}")
    assert got.status_code == 200 and got.content == b"# hi\n"
    assert got.headers["content-type"].startswith("text/plain")
    assert got.headers["content-disposition"].startswith("attachment;")
    other = new_chat(c)
    assert c.get(f"/api/conversations/{other['id']}/attachments/{t['id']}").status_code == 404
    for bad in ["..%2F..%2Fhub.db", "..%2E", "a.b", "x" * 41, "%00", "..%5Chub.db"]:
        assert c.get(f"/api/conversations/{cid}/attachments/{bad}").status_code == 404, bad
    img = upload(c, cid, "red.png", tiny_png()).json()
    gi = c.get(f"/api/conversations/{cid}/attachments/{img['id']}")
    assert gi.headers["content-type"] == "image/png"
    assert gi.headers["content-disposition"].startswith("inline;")
    assert gi.headers["x-content-type-options"] == "nosniff"


def test_attachment_dir_name_never_escapes(tmp_path):
    files = A.AttachmentFiles(tmp_path / "att")
    assert A.conv_dir_name("c_abcdefghijkl") == "c_abcdefghijkl"
    for hostile in ["../x", "..", "a/b", "/etc", "main-../../x", "", "c\x00d"]:
        name = A.conv_dir_name(hostile)
        assert "/" not in name and name not in ("", ".", "..")
    with pytest.raises(A.AttachmentError):
        files.path("c_x", "../hub.db")
    p = files.write("../../evil", "abc", b"1")
    assert (tmp_path / "att") in p.resolve().parents


# ── attachments in turns ───────────────────────────────────────────────────

def test_image_parts_only_on_that_turn_and_placeholders_after(hub):
    app, c, llm = hub
    store = app.state.memory_worker.store
    a = new_chat(c)
    cid = a["id"]
    long_text = "LINE " + ("x" * 3000) + " TAILMARK"
    txt = upload(c, cid, "notes.md", long_text.encode()).json()
    img = upload(c, cid, "red.png", tiny_png()).json()
    evs = turn(c, cid, "what is in these?", attachments=[txt["id"], img["id"]])
    user = llm.turns[-1]["messages"][-1]
    assert user["role"] == "user" and isinstance(user["content"], list)
    kinds = [p["type"] for p in user["content"]]
    assert kinds == ["text", "image_url"]
    assert user["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")
    text_part = user["content"][0]["text"]
    assert text_part.startswith("what is in these?")
    assert '<attachment name="notes.md">' in text_part and "TAILMARK" in text_part
    # stored row: plain text + attachment metas (what the page reads)
    rows = messages(c, cid)
    assert rows[0]["content"] == "what is in these?"
    assert rows[0]["attachments"] == [txt, img]
    start = next(d for e, d in evs if e == "start")
    assert start["user_message_id"] == rows[0]["id"]
    # the NEXT turn: placeholders only, text keeps its first 2,000 chars
    turn(c, cid, "and now?")
    nxt = llm.turns[-1]["messages"]
    flat = json.dumps(nxt)
    assert "image_url" not in flat and "base64" not in flat
    hist_user = next(m for m in nxt if m["role"] == "user"
                     and "what is in these?" in message_text(m))
    body = hist_user["content"]
    assert isinstance(body, str)
    assert "[attached: notes.md]" in body and "[attached: red.png]" in body
    assert "TAILMARK" not in body and "LINE xxx" in body
    assert len(body) < 2300
    # memory-worker transcripts: placeholders too
    age_rows(store, cid)
    for _ in range(4):
        app.state.memory_worker.tick()
    summaries = [w for w in llm.worker
                 if message_text(w["messages"][0]).startswith("You write episodic")]
    assert summaries
    wflat = json.dumps(summaries)
    assert "[attached: red.png]" in wflat and "base64" not in wflat
    # the upload is claimed by the message and survives a sweep
    store.db.execute("UPDATE attachments SET created_at='2000-01-01T00:00:00Z'")
    store.db.commit()
    assert app.state.sweep_attachments(force=True) == 0


def test_text_attachments_capped_at_24000_chars(tmp_path):
    files = A.AttachmentFiles(tmp_path / "att")
    files.write("c_1", "one", ("a" * 20000).encode())
    files.write("c_1", "two", ("b" * 20000).encode())
    out = A.turn_user_content("hi", [
        {"id": "one", "name": "1.txt", "kind": "text"},
        {"id": "two", "name": '2"<x>.txt', "kind": "text"}], files, "c_1")
    assert isinstance(out, str)
    assert out.count("a" * 20000) == 1 and "b" * 4000 in out and "b" * 4001 not in out
    assert "[… truncated: 16000 more characters" in out
    assert 'name="2&quot;&lt;x&gt;.txt"' in out
    assert len(out) < 24000 + 400


def test_image_turn_422_when_capabilities_false(hub):
    app, c, llm = hub
    llm.set_images(False)
    a = new_chat(c)
    img = upload(c, a["id"], "red.png", tiny_png()).json()
    n = len(llm.turns)
    st, body = post_sse(c, f"/api/conversations/{a['id']}/chat",
                        {"text": "look", "attachments": [img["id"]]}, status=422)
    assert "cannot see images" in body["detail"]
    assert len(llm.turns) == n and messages(c, a["id"]) == []
    # text attachments still fine; unknown / foreign ids -> 422
    txt = upload(c, a["id"], "a.txt", b"hello").json()
    turn(c, a["id"], "read it", attachments=[txt["id"]])
    b = new_chat(c)
    post_sse(c, f"/api/conversations/{b['id']}/chat",
             {"text": "x", "attachments": [txt["id"]]}, status=422)
    post_sse(c, f"/api/conversations/{b['id']}/chat",
             {"text": "x", "attachments": ["../../x"]}, status=422)
    # attachments-only message is allowed (page sends text '' + files)
    txt2 = upload(c, b["id"], "b.txt", b"only a file").json()
    turn(c, b["id"], "", attachments=[txt2["id"]])
    assert c.get(f"/api/conversations/{b['id']}").json()["title"] == "b.txt"


def test_sweep_and_delete_remove_files(hub, tmp_path):
    app, c, llm = hub
    store = app.state.memory_worker.store
    a = new_chat(c)
    stale = upload(c, a["id"], "old.txt", b"old").json()
    fresh = upload(c, a["id"], "new.txt", b"new").json()
    sent = upload(c, a["id"], "sent.txt", b"sent").json()
    turn(c, a["id"], "with file", attachments=[sent["id"]])
    store.db.execute("UPDATE attachments SET created_at='2000-01-01T00:00:00Z' "
                     "WHERE id IN (?, ?)", (stale["id"], sent["id"]))
    store.db.commit()
    root = tmp_path / "hubdata" / "attachments" / a["id"]
    assert app.state.sweep_attachments(force=True) == 1
    assert not (root / stale["id"]).exists()
    assert (root / fresh["id"]).exists() and (root / sent["id"]).exists()
    assert store.get_attachment(a["id"], stale["id"]) is None
    assert c.delete(f"/api/conversations/{a['id']}").status_code == 204
    assert not root.exists()
    assert store.get_attachment(a["id"], fresh["id"]) is None


# ── regenerate / edit ─────────────────────────────────────────────────────

def test_regenerate_semantics_and_409s(hub):
    app, c, llm = hub
    a = new_chat(c)
    cid = a["id"]
    st, body = post_sse(c, f"/api/conversations/{cid}/regenerate", status=409)
    assert "nothing" in body["detail"]
    turn(c, cid, "first question")
    llm.steps = [{"content": "Answer one."}]
    turn(c, cid, "second question")
    before = messages(c, cid)
    llm.steps = [{"content": "Answer one, again but better."}]
    st, evs = post_sse(c, f"/api/conversations/{cid}/regenerate")
    names = [e for e, _ in evs]
    assert names[0] == "start" and names[-1] == "done"
    start = evs[0][1]
    assert start["user_message_id"] == before[-2]["id"]
    after = messages(c, cid)
    assert [m["id"] for m in after[:-1]] == [m["id"] for m in before[:-1]]
    assert after[-1]["id"] != before[-1]["id"]
    assert after[-1]["content"] == "Answer one, again but better."
    done = evs[-1][1]
    assert done["reply"] == after[-1]["content"]
    assert done["message_ids"] == [before[-2]["id"], after[-1]["id"]]
    # the rerun's prompt ends with the SAME user message, once
    sent = llm.turns[-1]["messages"]
    assert message_text(sent[-1]) == "second question"
    assert sum(message_text(m) == "second question" for m in sent) == 1
    assert "Answer one." not in [message_text(m) for m in sent]
    # newest row is the user message (a failed turn): rerun without delete
    c.delete(f"/api/conversations/{cid}/messages/{after[-1]['id']}")
    llm.steps = [{"content": "Recovered."}]
    post_sse(c, f"/api/conversations/{cid}/regenerate")
    again = messages(c, cid)
    assert len(again) == len(before) and again[-1]["content"] == "Recovered."
    # an image turn regenerated when images are now off -> 422
    img = upload(c, cid, "r.png", tiny_png()).json()
    turn(c, cid, "see?", attachments=[img["id"]])
    llm.set_images(False)
    app.state.model_caps.invalidate()
    post_sse(c, f"/api/conversations/{cid}/regenerate", status=422)
    # unknown chat
    post_sse(c, "/api/conversations/c_doesnotexist/regenerate", status=404)


def test_edit_last_user_message_only(hub):
    app, c, llm = hub
    a = new_chat(c)
    cid = a["id"]
    turn(c, cid, "one")
    txt = upload(c, cid, "keep.txt", b"KEEPME").json()
    turn(c, cid, "two", attachments=[txt["id"]])
    rows = messages(c, cid)
    first_user, last_user = rows[0], rows[2]
    st, body = post_sse(c, f"/api/conversations/{cid}/edit",
                        {"message_id": first_user["id"], "text": "x"}, status=409)
    post_sse(c, f"/api/conversations/{cid}/edit",
             {"message_id": rows[1]["id"], "text": "x"}, status=409)   # assistant row
    post_sse(c, f"/api/conversations/{cid}/edit",
             {"message_id": 999999, "text": "x"}, status=404)
    post_sse(c, f"/api/conversations/{cid}/edit", {"message_id": "abc"}, status=422)
    other = new_chat(c)
    post_sse(c, f"/api/conversations/{other['id']}/edit",
             {"message_id": last_user["id"], "text": "x"}, status=404)
    llm.steps = [{"content": "Edited answer."}]
    st, evs = post_sse(c, f"/api/conversations/{cid}/edit",
                       {"message_id": last_user["id"], "text": "two, edited"})
    after = messages(c, cid)
    assert [m["id"] for m in after[:2]] == [rows[0]["id"], rows[1]["id"]]
    assert after[2]["content"] == "two, edited" and after[2]["id"] != last_user["id"]
    assert after[2]["attachments"] == [txt]          # kept without `attachments`
    assert after[3]["content"] == "Edited answer." and len(after) == 4
    assert "KEEPME" in message_text(llm.turns[-1]["messages"][-1])
    assert evs[0][1]["user_message_id"] == after[2]["id"]
    # explicit attachments: [] drops them
    llm.steps = [{"content": "No file now."}]
    post_sse(c, f"/api/conversations/{cid}/edit",
             {"message_id": after[2]["id"], "text": "plain", "attachments": []})
    assert messages(c, cid)[2]["attachments"] == []


# ── auto titles ───────────────────────────────────────────────────────────

def test_auto_title_worker_rules(hub):
    app, c, llm = hub
    store = app.state.memory_worker.store
    w = app.state.memory_worker
    w.min_llm_gap_s = 0.0
    # no final punctuation: must NOT trigger brain's cut-off retry (1 call)
    llm.title = 'Title: "Grouping Rows By Day In Python Quickly Please"'
    a = new_chat(c)
    owner = new_chat(c)
    tmp = new_chat(c, temporary=True)
    turn(c, a["id"], "how do I group rows by day")
    turn(c, owner["id"], "owner chat line")
    turn(c, tmp["id"], "temporary line")
    assert c.get(f"/api/conversations/{a['id']}").json()["title"] == "how do I group rows by day"
    c.patch(f"/api/conversations/{owner['id']}", json={"title": "Mine"})
    for _ in range(4):
        w.tick()
    got = c.get(f"/api/conversations/{a['id']}").json()
    assert got["title"] == "Grouping Rows By Day In Python" and got["title_source"] == "auto"
    assert c.get(f"/api/conversations/{owner['id']}").json()["title"] == "Mine"
    tmp_now = c.get(f"/api/conversations/{tmp['id']}").json()
    assert tmp_now["title"] == "temporary line" and tmp_now["title_source"] == ""
    title_calls = [r for r in llm.worker
                   if message_text(r["messages"][0]).startswith("You write short titles")]
    assert len(title_calls) == 1
    assert title_calls[0]["max_tokens"] == C.AUTO_TITLE_MAX_TOKENS
    # no hidden thinking on a 24-token budget (live radiance finding)
    assert title_calls[0]["reasoning_effort"] == "none"
    assert "temporary line" not in json.dumps(title_calls)
    evs = c.get("/api/events", params={"after": 0, "wait": 0}).json()["events"]
    assert any(e["type"] == "conversation_changed" and e.get("id") == a["id"]
               and e.get("op") == "updated" for e in evs)
    # a later turn's done carries the known auto title
    evs2 = turn(c, a["id"], "more")
    assert evs2[-1][1]["title"] == "Grouping Rows By Day In Python"
    # never overwrites: owner rename after auto stays
    c.patch(f"/api/conversations/{a['id']}", json={"title": "Owner wins"})
    w.tick()
    assert store.set_auto_title(a["id"], "x") is False
    assert c.get(f"/api/conversations/{a['id']}").json()["title"] == "Owner wins"


def test_auto_title_defers_without_resident_model(hub):
    app, c, llm = hub
    w = app.state.memory_worker
    w.min_llm_gap_s = 0.0
    a = new_chat(c)
    turn(c, a["id"], "a question")
    with llm.lock:
        llm.models = [COLD]        # nothing resident: background must not load
    w.brain.invalidate()
    n = len(llm.worker)
    for _ in range(3):
        w.tick()
    assert len(llm.worker) == n
    assert w._title_fail.get(a["id"], 0) == 0       # deferral is not a failure
    assert c.get(f"/api/conversations/{a['id']}").json()["title_source"] == ""


def test_clean_auto_title():
    assert C.clean_auto_title("<think>hmm</think>\n**Kiwi Care Basics**") == "Kiwi Care Basics"
    assert C.clean_auto_title("Title: one two three four five six seven") == \
        "one two three four five six"
    assert C.clean_auto_title("   \n") == ""


# ── export + health ───────────────────────────────────────────────────────

def test_export_markdown(hub):
    app, c, llm = hub
    a = new_chat(c, title="Kiwi Notes: Part 1/2")
    txt = upload(c, a["id"], "list.md", b"- kiwi").json()
    llm.steps = [{"content": "Kiwis are **great**."}]
    turn(c, a["id"], "tell me about kiwis", attachments=[txt["id"]])
    r = c.get(f"/api/conversations/{a['id']}/export.md")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")
    assert r.headers["content-disposition"] == 'attachment; filename="kiwi-notes-part-1-2.md"'
    md = r.text
    assert md.startswith("# Kiwi Notes: Part 1/2\n")
    assert "- Persona: Riko" in md
    assert "### You · " in md and "### Riko · " in md
    assert "tell me about kiwis" in md and "Kiwis are **great**." in md
    assert "Attachments: list.md" in md
    assert md.index("### You") < md.index("### Riko")
    assert c.get("/api/conversations/c_nonexistent00/export.md").status_code == 404


def test_health_reports_public_chat_port(tmp_path):
    app = create_app(tmp_path / "a", chat_port=8005, chat_public_port=18123)
    assert TestClient(app).get("/api/health").json()["chat_port"] == 18123
    app = create_app(tmp_path / "b", chat_port=18005)
    assert TestClient(app).get("/api/health").json()["chat_port"] == 18005
    app = create_app(tmp_path / "c", chat_public_port=18123)     # no listener
    assert TestClient(app).get("/api/health").json()["chat_port"] is None
    assert parse_public_port(None) == 0 and parse_public_port("") == 0
    assert parse_public_port("x") == 0 and parse_public_port("70000") == 0
    assert parse_public_port("18005") == 18005


def test_code_block_indentation_survives_storage(hub):
    """The reply cleaner (hub/body.py _tidy) used to collapse every run of
    spaces, so a fenced code block lost its indentation before it was
    stored — visible in the web chat's markdown (found by the WC3 capture)."""
    app, c, llm = hub
    reply = ("[happy] Here:\n\n```python\ndef f(x):\n    if x:\n        return  1\n```\n\n"
             "- item\n  - nested  item\n\nDone [wave] !")
    llm.steps = [{"content": reply}]
    a = new_chat(c)
    evs = turn(c, a["id"], "code please")
    stored = messages(c, a["id"])[-1]["content"]
    assert "```python\ndef f(x):\n    if x:\n        return  1\n```" in stored
    assert "\n  - nested item" in stored
    assert stored.endswith("Done!") and not stored.startswith("[happy]")
    assert evs[-1][1]["reply"] == stored


def test_failed_regenerate_keeps_the_user_message(hub):
    """A regenerate whose LLM call fails must not delete the REUSED user
    row (the failed-turn cleanup is only for rows the turn itself wrote);
    the next regenerate then simply reruns on it."""
    app, c, llm = hub
    a = new_chat(c)
    llm.steps = [{"content": "First answer."}]
    turn(c, a["id"], "keep me")
    user_id = messages(c, a["id"])[0]["id"]
    llm.steps = [{"http_error": 400}] * 10   # 400: the SDK does not retry it
    st, evs = post_sse(c, f"/api/conversations/{a['id']}/regenerate")
    assert evs[-1][0] == "error"
    rows = messages(c, a["id"])
    assert [(m["id"], m["role"]) for m in rows] == [(user_id, "user")]
    llm.steps = [{"content": "Second answer."}]   # leftover error steps dropped
    post_sse(c, f"/api/conversations/{a['id']}/regenerate")
    rows = messages(c, a["id"])
    assert [m["id"] for m in rows][0] == user_id and rows[-1]["content"] == "Second answer."
