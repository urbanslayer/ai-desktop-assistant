"""Round WC1 (docs/WEBCHAT.md): hub core for web chat sessions.

Schema v14 + the v13 -> v14 migration (built from the REAL old store pinned
by content), Main-chat compatibility, per-conversation isolation of the
verbatim window, recall labelling across chats, temporary chats, the SSE
turn stream (event order, done == stored row, heartbeat, cancellation —
also over a REAL uvicorn socket disconnect), persona switching, Main-chat
guards, chat deletion, timers firing into a web chat, the chat listener's
routing and the health chat_port.

Everything runs against a fake OpenAI-compatible LLM on an ephemeral
loopback port that really streams (SSE chunks), so hub/brain.py's streaming
path and the on_delta/cancel hook are exercised end to end. No real devices,
no owner config (tests/conftest.py isolates both).
"""
from __future__ import annotations

import importlib
import json
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub import conversations as C
from hub import recall as R
from hub.chat_listener import ChatListener, parse_chat_port, safe_file
from hub.server import create_app
from hub.store import SCHEMA_VERSION, Store

REPO = Path(__file__).resolve().parents[1]
MARK = C.STOPPED_MARKER


# ── fake streaming LLM ─────────────────────────────────────────────────────

class StreamLLM:
    """/v1/models + /v1/chat/completions. Chat answers come from `steps`
    (the last step repeats): {"content": str, "chunks": [str] (optional,
    default = 3 even parts of content), "tool_calls": [{id,name,arguments}],
    "gate": threading.Event (chunks after index `gate_at` wait for it),
    "gate_at": int, "delay": float (before the first chunk)}. Memory-worker
    calls (summarise / reflect prompts) get canned answers and never consume
    a step. `chat_requests` records every turn request body."""

    def __init__(self, steps, summary="Title: Chat — Summary: The user chatted."):
        self.steps = list(steps)
        self.summary = summary
        self.chat_requests: list[dict] = []
        self.worker_requests: list[dict] = []
        self._lock = threading.Lock()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def _json(self, payload, status=200):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path.endswith("/models"):
                    return self._json({"object": "list", "data": [
                        {"id": "fake-model", "object": "model"}]})
                self._json({"error": "nope"}, 404)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                sys0 = str((body.get("messages") or [{}])[0].get("content") or "")
                worker = (sys0.startswith("You write episodic memories")
                          or sys0.startswith("You extract memories")
                          or sys0.startswith("You write short titles"))
                with outer._lock:
                    if worker:
                        outer.worker_requests.append(body)
                        step = {"content": ("[]" if "extract" in sys0
                                            else "Chat title" if "titles" in sys0
                                            else outer.summary)}
                    else:
                        i = len(outer.chat_requests)
                        outer.chat_requests.append(body)
                        step = outer.steps[min(i, len(outer.steps) - 1)]
                if body.get("max_tokens") == 1:      # a prewarm
                    step = {"content": "."}
                if not body.get("stream"):
                    return self._plain(step)
                return self._stream(step)

            def _plain(self, step):
                msg = {"role": "assistant", "content": step.get("content") or None}
                if step.get("tool_calls"):
                    msg["tool_calls"] = [
                        {"id": c["id"], "type": "function",
                         "function": {"name": c["name"], "arguments": c["arguments"]}}
                        for c in step["tool_calls"]]
                self._json({"id": "x", "object": "chat.completion", "created": 0,
                            "model": "fake-model",
                            "choices": [{"index": 0, "message": msg,
                                         "finish_reason": "tool_calls"
                                         if step.get("tool_calls") else "stop"}],
                            "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                      "total_tokens": 2}})

            def _chunk(self, delta, finish=None):
                payload = {"id": "x", "object": "chat.completion.chunk",
                           "created": 0, "model": "fake-model",
                           "choices": [{"index": 0, "delta": delta,
                                        "finish_reason": finish}]}
                self.wfile.write(b"data: " + json.dumps(payload).encode() + b"\n\n")
                self.wfile.flush()

            def _stream(self, step):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    if step.get("delay"):
                        time.sleep(step["delay"])
                    content = step.get("content") or ""
                    chunks = step.get("chunks")
                    if chunks is None and content:
                        k = max(1, len(content) // 3)
                        chunks = [content[i:i + k] for i in range(0, len(content), k)]
                    for i, ch in enumerate(chunks or []):
                        if step.get("gate") is not None and i == step.get("gate_at", 1):
                            step["gate"].wait(10)
                        self._chunk({"role": "assistant", "content": ch})
                        time.sleep(0.01)
                    for idx, c in enumerate(step.get("tool_calls") or []):
                        self._chunk({"tool_calls": [{
                            "index": idx, "id": c["id"], "type": "function",
                            "function": {"name": c["name"],
                                         "arguments": c["arguments"]}}]})
                    self._chunk({}, "tool_calls" if step.get("tool_calls") else "stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()   # refuse new connections (no hang)

    def last_texts(self) -> str:
        """Every message content of the newest TURN request, joined."""
        msgs = self.chat_requests[-1]["messages"]
        return "\n".join(str(m.get("content") or "") for m in msgs)


def make_app(tmp_path, steps, api_key=None, **kw):
    llm = StreamLLM(steps)
    app = create_app(tmp_path / "hubdata", api_key=api_key,
                     llm_defaults={"base_url": llm.base_url, "model": "auto"},
                     tools_defaults={"searxng_url": ""}, **kw)
    app.state.conv_notify.interval_s = 0.0   # no debounce in tests
    return app, llm


def sse_events(resp) -> list[tuple[str, dict | str]]:
    """Parse an SSE response into [(event, data)] (+ ('ping', '') for
    heartbeat comment lines)."""
    out, event = [], None
    for line in resp.iter_lines():
        if isinstance(line, bytes):
            line = line.decode()
        if line.startswith(": ping"):
            out.append(("ping", ""))
        elif line.startswith("event: "):
            event = line[len("event: "):]
        elif line.startswith("data: "):
            out.append((event, json.loads(line[len("data: "):])))
            event = None
    return out


def stream_turn(client, cid, text, **extra):
    with client.stream("POST", f"/api/conversations/{cid}/chat",
                       json={"text": text, **extra}) as r:
        assert r.status_code == 200, r.read()
        assert r.headers["content-type"].startswith("text/event-stream")
        return sse_events(r)


def events_of(client, type_=None):
    evs = client.get("/api/events", params={"after": 0, "wait": 0}).json()["events"]
    return [e for e in evs if type_ is None or e["type"] == type_]


def new_chat(client, **body):
    r = client.post("/api/conversations", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def iso_ago(minutes: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── migration from a REAL v13 database ──────────────────────────────────────

def _old_store_source(marker: str) -> str | None:
    """Newest hub/store.py blob in git history that still carries `marker`
    (pinned by CONTENT, never by merge-base — see the riko skill)."""
    def git(*args):
        r = subprocess.run(["git", "-C", str(REPO), *args],
                           capture_output=True, text=True)
        return r.stdout if r.returncode == 0 else None
    for rev in (git("log", "--format=%H", "--", "hub/store.py") or "").split():
        src = git("show", f"{rev}:hub/store.py")
        if src and marker in src:
            return src
    return None


def test_migrate_real_v13_database_to_v14(tmp_path):
    src = _old_store_source("SCHEMA_VERSION = 13\n")
    if src is None:
        pytest.skip("no v13 hub/store.py reachable from this checkout")
    (tmp_path / "old_store_v13.py").write_text(src)
    sys.path.insert(0, str(REPO / "hub"))
    sys.path.insert(0, str(tmp_path))
    try:
        sys.modules.pop("old_store_v13", None)
        old = importlib.import_module("old_store_v13")
        s = old.Store(tmp_path / "hub.db")
        s.add_persona(pid="riko", name="Riko", keywords=[], system_prompt="s",
                      greeting="g", tts_voice="v")
        s.add_persona(pid="kai", name="Kai", keywords=[], system_prompt="k",
                      greeting="g", tts_voice="v")
        m1 = s.add_message("riko", "user", "old question", "web")
        m2 = s.add_message("riko", "assistant", "old answer", "web")
        m3 = s.add_message("kai", "user", "kai line", "desktop")
        ep = s.insert_episode("riko", m1, m2, "2026-11-28T18:00:00Z",
                              ended_at="2026-11-28T18:05:00Z")
        s.add_fact("the user likes trains")
        assert s.db.execute("PRAGMA user_version").fetchone()[0] == 13
        s.close()
    finally:
        sys.modules.pop("old_store_v13", None)
        sys.path.remove(str(tmp_path))
        sys.path.remove(str(REPO / "hub"))

    st = Store(tmp_path / "hub.db")
    assert st.db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION >= 14
    convs = {c["id"]: c for c in st.list_conversations()}
    assert set(convs) == {"main-riko", "main-kai"}
    assert convs["main-riko"]["kind"] == "main" and convs["main-riko"]["title"] == "Riko"
    assert convs["main-riko"]["message_count"] == 2
    assert convs["main-riko"]["last_message_at"]          # backfilled
    assert st.get_message(m1)["conversation_id"] == "main-riko"
    assert st.get_message(m3)["conversation_id"] == "main-kai"
    assert st.get_message(m1)["attachments"] == []
    assert st.get_episode(ep["id"])["conversation_id"] == "main-riko"
    idx = {r[0] for r in st.db.execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"idx_messages_conv", "idx_episodes_conv"} <= idx
    assert st.list_facts(scopes=["user"])[0][0]["text"] == "the user likes trains"
    # old readers keep working: GET /api/history's store path = the Main chat
    assert [m["content"] for m in st.recent_messages("riko", 10)] == \
        ["old question", "old answer"]
    st.close()
    # idempotent: a second open changes nothing
    st = Store(tmp_path / "hub.db")
    assert len(st.list_conversations()) == 2
    assert st.db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 2
    st.close()


def test_new_persona_gets_main_and_dies_with_it(tmp_path):
    app, llm = make_app(tmp_path, [{"content": "Hi!"}])
    c = TestClient(app)
    r = c.post("/api/personas", json={"name": "Kai"})
    assert r.status_code == 201
    assert c.get("/api/conversations/main-kai").json()["kind"] == "main"
    chat = new_chat(c, persona="kai")
    assert stream_turn(c, chat["id"], "hello kai")[-1][0] == "done"
    assert c.delete("/api/personas/kai").status_code == 204
    assert c.get("/api/conversations/main-kai").status_code == 404
    assert c.get(f"/api/conversations/{chat['id']}").status_code == 404
    store = app.state.memory_worker.store
    assert store.db.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=?",
                            (chat["id"],)).fetchone()[0] == 0
    llm.close()


# ── Main chat compatibility ─────────────────────────────────────────────────

def test_post_chat_without_conversation_lands_in_main(tmp_path):
    app, llm = make_app(tmp_path, [{"content": "Hello from main!"}])
    c = TestClient(app)
    r = c.post("/api/chat", json={"text": "hi there"})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["conversation_id"] == "main-riko"
    hist = c.get("/api/history").json()
    assert hist["persona"] == "riko"
    assert [m["content"] for m in hist["messages"]] == ["hi there", "Hello from main!"]
    assert all(m["conversation_id"] == "main-riko" for m in hist["messages"])
    conv_msgs = c.get("/api/conversations/main-riko/messages").json()
    assert [m["id"] for m in conv_msgs["messages"]] == data["message_ids"]
    listed = c.get("/api/conversations").json()["conversations"]
    main = next(x for x in listed if x["id"] == "main-riko")
    assert main["message_count"] == 2 and main["preview"] == "Hello from main!"
    fin = events_of(c, "turn_finished")[-1]
    assert fin["conversation_id"] == "main-riko" and "origin" not in fin
    # a web chat with the same persona never shows up in /api/history
    chat = new_chat(c)
    stream_turn(c, chat["id"], "web only line")
    hist = c.get("/api/history").json()
    assert "web only line" not in [m["content"] for m in hist["messages"]]
    # DELETE /api/history clears Main only
    assert c.delete("/api/history").status_code == 204
    assert c.get("/api/history").json()["messages"] == []
    assert len(c.get(f"/api/conversations/{chat['id']}/messages").json()["messages"]) == 2
    llm.close()


def test_post_chat_with_conversation_id_rules(tmp_path):
    app, llm = make_app(tmp_path, [{"content": "ok then."}])
    c = TestClient(app)
    c.post("/api/personas", json={"name": "Kai"})
    chat = new_chat(c, persona="kai")
    r = c.post("/api/chat", json={"text": "hey", "conversation_id": chat["id"]})
    assert r.status_code == 200 and r.json()["persona"] == "kai"
    assert r.json()["conversation_id"] == chat["id"]
    # persona override on a web chat -> 422 (switch with PATCH)
    r = c.post("/api/chat", json={"text": "hey", "conversation_id": chat["id"],
                                  "persona": "riko"})
    assert r.status_code == 422
    assert c.post("/api/chat", json={"text": "x", "conversation_id": "c_nope"}
                  ).status_code == 404
    # the switch phrase is plain text inside a web chat...
    r = c.post("/api/chat", json={"text": "switch to riko",
                                  "conversation_id": chat["id"]})
    assert r.status_code == 200 and r.json()["switched"] is False
    assert app.state.memory_worker.store.active() == "riko"
    # ...but still switches in Main / without conversation_id
    r = c.post("/api/chat", json={"text": "switch to kai"})
    assert r.json()["switched"] is True
    llm.close()


# ── isolation between chats ─────────────────────────────────────────────────

def test_chat_b_never_sees_chat_a_verbatim_lines(tmp_path):
    app, llm = make_app(tmp_path, [{"content": "Noted."}])
    c = TestClient(app)
    a, b = new_chat(c), new_chat(c)
    stream_turn(c, a["id"], "the secret word is PAPAYA")
    assert "PAPAYA" in llm.last_texts()
    stream_turn(c, b["id"], "what did I just tell you?")
    assert "PAPAYA" not in json.dumps(llm.chat_requests[-1])
    c.post("/api/chat", json={"text": "anything new?"})       # Main chat
    assert "PAPAYA" not in json.dumps(llm.chat_requests[-1])
    stream_turn(c, a["id"], "and again?")                     # A keeps its own
    assert "PAPAYA" in llm.last_texts()
    llm.close()


# ── recall across chats ─────────────────────────────────────────────────────

def test_recall_labels_other_chats_and_skips_own_open_and_temporary(tmp_path):
    app, llm = make_app(tmp_path, [{"content": "I remember."}])
    c = TestClient(app)
    store = app.state.memory_worker.store
    a = new_chat(c, title="TIDAL setup")
    b = new_chat(c)
    tmp = new_chat(c, temporary=True, title="Secret plans")
    m = store.add_message("riko", "user", "x", "web", conversation_id=a["id"])

    def ep(cid, title, summary, status="closed"):
        row = store.insert_episode("riko", m, m, "2026-11-28T19:00:00Z",
                                   ended_at="2026-11-28T19:10:00Z",
                                   status=status, conversation_id=cid)
        store.update_episode(row["id"], title=title, summary=summary)
        return row["id"]

    ep(a["id"], "TIDAL login", "The user registered the TIDAL redirect URI.")
    ep("main-riko", "TIDAL again", "They talked about the TIDAL redirect on the desktop.")
    ep(tmp["id"], "TIDAL hidden", "A temporary TIDAL redirect chat.")
    ep(b["id"], "TIDAL open", "Open TIDAL redirect talk in B.", status="open")
    block, _f, _e = R.gather_recall(store, None, persona_id="riko",
                                    query="how did the TIDAL redirect go",
                                    budget_tokens=1500, pinned_ids=set(),
                                    conversation_id=b["id"])
    assert '2026-11-28 evening (chat "TIDAL setup"): TIDAL login' in block
    assert "2026-11-28 evening (main chat): TIDAL again" in block
    assert "TIDAL hidden" not in block            # temporary chat
    assert "TIDAL open" not in block              # B's own open episode
    # inside chat A itself, A's episode carries no label
    block_a, _f, _e = R.gather_recall(store, None, persona_id="riko",
                                      query="TIDAL redirect", budget_tokens=1500,
                                      pinned_ids=set(), conversation_id=a["id"])
    assert "2026-11-28 evening: TIDAL login" in block_a
    # and the real turn in B carries the labelled line in its prompt
    stream_turn(c, b["id"], "how did the TIDAL redirect go?")
    assert '(chat "TIDAL setup")' in llm.last_texts()
    llm.close()


# ── temporary chats ─────────────────────────────────────────────────────────

def test_temporary_chat_writes_no_memory(tmp_path):
    app, llm = make_app(tmp_path, [{"content": "Sure."}])
    c = TestClient(app)
    store = app.state.memory_worker.store
    tmp = new_chat(c, temporary=True)
    norm = new_chat(c)
    stream_turn(c, tmp["id"], "remember that I love kiwis")
    tool_names = {t["function"]["name"] for t in llm.chat_requests[-1].get("tools") or []}
    assert "remember" not in tool_names and "forget_fact" not in tool_names
    assert "recall" in tool_names                         # it still READS memory
    stream_turn(c, norm["id"], "remember that I love mangos")
    tool_names = {t["function"]["name"] for t in llm.chat_requests[-1].get("tools") or []}
    assert "remember" in tool_names
    # no client tools / body block for a browser turn either
    assert not any("__" in n for n in tool_names)
    # age every message past the episode gap, then let the worker run
    store.db.execute("UPDATE messages SET created_at=?", (iso_ago(120),))
    store.db.commit()
    for _ in range(4):
        app.state.memory_worker.tick()
    eps = store.db.execute("SELECT conversation_id, title FROM episodes").fetchall()
    convs = {r["conversation_id"] for r in eps}
    assert norm["id"] in convs and tmp["id"] not in convs
    # 'remember' on a temporary chat's message -> 409; normal chat -> 201
    tmp_msg = c.get(f"/api/conversations/{tmp['id']}/messages").json()["messages"][0]
    assert c.post(f"/api/history/{tmp_msg['id']}/remember", json={}).status_code == 409
    norm_msg = c.get(f"/api/conversations/{norm['id']}/messages").json()["messages"][0]
    assert c.post(f"/api/history/{norm_msg['id']}/remember", json={}).status_code == 201
    llm.close()


# ── SSE stream ──────────────────────────────────────────────────────────────

def test_sse_stream_event_order_and_done_matches_stored_row(tmp_path):
    steps = [{"content": "", "tool_calls": [
                 {"id": "c1", "name": "recall", "arguments": '{"query": "kiwis"}'}]},
             {"content": "Hello there, nice to see you!",
              "chunks": ["Hello ", "there, ", "nice to ", "see you!"]}]
    app, llm = make_app(tmp_path, steps)
    c = TestClient(app)
    chat = new_chat(c)
    evs = stream_turn(c, chat["id"], "Say hello")
    names = [e for e, _ in evs]
    assert names[0] == "start" and names[-1] == "done"
    assert names.index("tool") < names.index("delta")
    tools = [d for e, d in evs if e == "tool"]
    assert [t["status"] for t in tools] == ["running", "done"]
    assert tools[0]["name"] == "recall"
    deltas = [d["text"] for e, d in evs if e == "delta"]
    assert len(deltas) >= 3 and "".join(deltas) == "Hello there, nice to see you!"
    start, done = evs[0][1], evs[-1][1]
    assert start["conversation_id"] == chat["id"] and start["persona"] == "riko"
    msgs = c.get(f"/api/conversations/{chat['id']}/messages").json()["messages"]
    assert [m["id"] for m in msgs] == done["message_ids"]
    assert msgs[0]["id"] == start["user_message_id"] and msgs[0]["content"] == "Say hello"
    assert done["assistant_message_id"] == msgs[1]["id"]
    assert done["reply"] == msgs[1]["content"] == "Hello there, nice to see you!"
    assert msgs[1]["source"] == "webchat" and msgs[1]["conversation_id"] == chat["id"]
    assert done["tools_used"][0]["tool"] == "recall"
    # quick title from the first user message; events carry the chat id
    assert c.get(f"/api/conversations/{chat['id']}").json()["title"] == "Say hello"
    fin = events_of(c, "turn_finished")[-1]
    assert fin["conversation_id"] == chat["id"] and fin["source"] == "webchat"
    started = events_of(c, "turn_started")[-1]
    assert started["conversation_id"] == chat["id"] and started["source"] == "webchat"
    assert any(e["id"] == chat["id"] for e in events_of(c, "conversation_changed"))
    llm.close()


def test_sse_heartbeat_and_error_event(tmp_path):
    app, llm = make_app(tmp_path, [{"content": "Slow but fine.", "delay": 0.5}])
    app.state.sse_ping_s = 0.1
    c = TestClient(app)
    chat = new_chat(c)
    evs = stream_turn(c, chat["id"], "hello")
    names = [e for e, _ in evs]
    assert "ping" in names[:names.index("delta")]
    assert names[-1] == "done"
    llm.close()
    # LLM gone -> an `error` event, no dangling user row
    evs = stream_turn(c, chat["id"], "anyone home?")
    assert evs[-1][0] == "error" and evs[-1][1]["code"] == 502
    msgs = c.get(f"/api/conversations/{chat['id']}/messages").json()["messages"]
    assert "anyone home?" not in [m["content"] for m in msgs]
    # validation
    assert c.post(f"/api/conversations/{chat['id']}/chat", json={"text": ""}).status_code == 422
    assert c.post(f"/api/conversations/{chat['id']}/chat",
                  json={"text": "x", "attachments": ["a1"]}).status_code == 422
    assert c.post("/api/conversations/c_missing/chat", json={"text": "x"}).status_code == 404


def test_sse_cancel_stores_partial_with_marker(tmp_path):
    gate = threading.Event()
    steps = [{"content": "Partial answer more words",
              "chunks": ["Partial ", "answer ", "more ", "words"],
              "gate": gate, "gate_at": 2}]
    app, llm = make_app(tmp_path, steps)
    c = TestClient(app)
    chat = new_chat(c)
    seen = []
    with c.stream("POST", f"/api/conversations/{chat['id']}/chat",
                  json={"text": "talk to me"}) as r:
        event = None
        for line in r.iter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                seen.append((event, json.loads(line[6:])))
                if event == "delta" and "".join(
                        d["text"] for e, d in seen if e == "delta") == "Partial answer ":
                    app.state.conversation_streams[chat["id"]].cancel()
                    gate.set()
    done = seen[-1]
    assert done[0] == "done" and done[1].get("stopped") is True
    msgs = c.get(f"/api/conversations/{chat['id']}/messages").json()["messages"]
    assert msgs[-1]["content"] == "Partial answer" + MARK == done[1]["reply"]
    assert "words" not in msgs[-1]["content"]
    llm.close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_real_socket_disconnect_cancels_the_turn(tmp_path):
    """A REAL uvicorn listener: the client closes its socket mid-stream
    (Stop button / closed tab) -> the hub stores the partial + marker."""
    import uvicorn
    gate = threading.Event()
    steps = [{"content": "First bit then the rest that nobody hears",
              "chunks": ["First bit ", "then the rest ", "that nobody hears"],
              "gate": gate, "gate_at": 1}]
    app, llm = make_app(tmp_path, steps)
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="warning", lifespan="off"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    try:
        for _ in range(200):
            if server.started:
                break
            time.sleep(0.02)
        c = TestClient(app)
        chat = new_chat(c)
        body = json.dumps({"text": "go"}).encode()
        sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        sock.sendall(
            f"POST /api/conversations/{chat['id']}/chat HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        buf = b""
        while b"event: delta" not in buf:
            part = sock.recv(4096)
            assert part, buf
            buf += part
        sock.close()                       # the page went away
        time.sleep(0.3)                    # let uvicorn see the disconnect
        gate.set()
        store = app.state.memory_worker.store
        for _ in range(200):
            msgs = store.recent_messages("riko", 10, conversation_id=chat["id"])
            if len(msgs) == 2:
                break
            time.sleep(0.05)
        assert [m["role"] for m in msgs] == ["user", "assistant"]
        assert msgs[1]["content"] == "First bit" + MARK
    finally:
        gate.set()
        server.should_exit = True
        th.join(5)
        llm.close()


# ── persona switching / Main guards / delete ───────────────────────────────

def test_patch_persona_switches_later_replies(tmp_path):
    app, llm = make_app(tmp_path, [{"content": "Answer."}])
    c = TestClient(app)
    c.post("/api/personas", json={"name": "Kai", "system_prompt": "You are KAI-PROMPT."})
    chat = new_chat(c)
    stream_turn(c, chat["id"], "first with riko")
    r = c.patch(f"/api/conversations/{chat['id']}", json={"persona": "kai"})
    assert r.status_code == 200 and r.json()["persona"] == "kai"
    evs = stream_turn(c, chat["id"], "now with kai")
    assert evs[0][1]["persona"] == "kai"
    assert "KAI-PROMPT" in llm.chat_requests[-1]["messages"][0]["content"]
    assert "first with riko" in llm.last_texts()             # history stayed
    msgs = c.get(f"/api/conversations/{chat['id']}/messages").json()["messages"]
    assert [m["persona"] for m in msgs] == ["riko", "riko", "kai", "kai"]
    assert c.patch(f"/api/conversations/{chat['id']}", json={"persona": "nobody"}
                   ).status_code == 422
    llm.close()


def test_main_chat_guards(tmp_path):
    app, llm = make_app(tmp_path, [{"content": "x"}])
    c = TestClient(app)
    c.post("/api/personas", json={"name": "Kai"})
    assert c.patch("/api/conversations/main-riko", json={"persona": "kai"}).status_code == 409
    assert c.patch("/api/conversations/main-riko", json={"temporary": True}).status_code == 409
    assert c.delete("/api/conversations/main-riko").status_code == 409
    r = c.patch("/api/conversations/main-riko", json={"pinned": True, "persona": "riko"})
    assert r.status_code == 200 and r.json()["pinned"] is True
    assert c.get("/api/conversations/nope").status_code == 404
    llm.close()


def test_delete_chat_removes_messages_and_episodes(tmp_path):
    app, llm = make_app(tmp_path, [{"content": "Bye."}])
    c = TestClient(app)
    store = app.state.memory_worker.store
    chat = new_chat(c)
    evs = stream_turn(c, chat["id"], "a line to forget")
    mids = evs[-1][1]["message_ids"]
    store.db.execute("UPDATE messages SET created_at=? WHERE conversation_id=?",
                     (iso_ago(120), chat["id"]))
    store.db.commit()
    app.state.memory_worker.tick()
    app.state.memory_worker.tick()
    eids = [r["id"] for r in store.db.execute(
        "SELECT id FROM episodes WHERE conversation_id=?", (chat["id"],))]
    assert eids
    assert c.delete(f"/api/conversations/{chat['id']}").status_code == 204
    assert c.get(f"/api/conversations/{chat['id']}").status_code == 404
    assert all(store.get_message(m) is None for m in mids)
    assert all(store.get_episode(e) is None for e in eids)
    if store.episodes_fts_enabled:
        assert store.db.execute(
            f"SELECT COUNT(*) FROM episodes_fts WHERE rowid IN ({','.join('?' * len(eids))})",
            eids).fetchone()[0] == 0
    gone = [e for e in events_of(c, "conversation_changed") if e["id"] == chat["id"]]
    assert gone[-1]["op"] == "deleted"
    llm.close()


def test_conversation_routes_list_patch_messages(tmp_path):
    app, llm = make_app(tmp_path, [{"content": "Reply."}])
    c = TestClient(app)
    a = new_chat(c)
    b = new_chat(c, title="Named", temporary=True)
    assert b["title_source"] == "owner" and b["temporary"] is True
    assert a["id"].startswith("c_") and len(a["id"]) == 14 and C.valid_chat_id(a["id"])
    stream_turn(c, a["id"], "x" * 100)
    assert c.get(f"/api/conversations/{a['id']}").json()["title"] == "x" * 48
    c.patch(f"/api/conversations/{b['id']}", json={"pinned": True})
    ids = [x["id"] for x in c.get("/api/conversations").json()["conversations"]]
    assert ids[0] == b["id"] and "main-riko" in ids and a["id"] in ids
    c.patch(f"/api/conversations/{a['id']}", json={"archived": True, "title": "Renamed"})
    ids = [x["id"] for x in c.get("/api/conversations").json()["conversations"]]
    assert a["id"] not in ids and "main-riko" in ids
    arch = c.get("/api/conversations", params={"archived": 1}).json()["conversations"]
    got = next(x for x in arch if x["id"] == a["id"])
    assert got["title"] == "Renamed" and got["title_source"] == "owner"
    # messages paging + scoped delete
    msgs = c.get(f"/api/conversations/{a['id']}/messages").json()
    assert msgs["conversation"]["id"] == a["id"] and len(msgs["messages"]) == 2
    first, second = msgs["messages"]
    after = c.get(f"/api/conversations/{a['id']}/messages",
                  params={"after": first["id"]}).json()["messages"]
    assert [m["id"] for m in after] == [second["id"]]
    assert c.delete(f"/api/conversations/{b['id']}/messages/{first['id']}").status_code == 404
    assert c.delete(f"/api/conversations/{a['id']}/messages/{first['id']}").status_code == 204
    assert [m["id"] for m in c.get(f"/api/conversations/{a['id']}/messages").json()["messages"]] \
        == [second["id"]]
    # prewarm by conversation
    r = c.post("/api/chat/prewarm", json={"conversation_id": a["id"]})
    assert r.status_code == 202 and r.json()["conversation_id"] == a["id"]
    assert c.post("/api/chat/prewarm", json={"conversation_id": "c_nopenopenope"}
                  ).status_code == 404
    llm.close()


# ── timers fire into the chat they were set in ──────────────────────────────

def test_timer_set_in_web_chat_fires_there(tmp_path):
    steps = [{"content": "", "tool_calls": [{
                "id": "t1", "name": "timer",
                "arguments": json.dumps({"time": "in 10 minutes",
                                         "prompt": "Remind about tea",
                                         "label": "tea"})}]},
             {"content": "Timer set!"},
             {"content": "Tea time!"}]
    app, llm = make_app(tmp_path, steps)
    c = TestClient(app)
    store = app.state.memory_worker.store
    chat = new_chat(c)
    evs = stream_turn(c, chat["id"], "remind me about tea in 10 minutes")
    assert evs[-1][0] == "done"
    timers = store.list_timers()
    assert len(timers) == 1 and timers[0]["captured"]["conversation_id"] == chat["id"]
    store.db.execute("UPDATE timers SET due_at=?", (iso_ago(1),))
    store.db.commit()
    assert app.state.timer_scheduler.tick() == 1
    msgs = store.recent_messages("riko", 10, conversation_id=chat["id"])
    assert msgs[-1]["content"] == "Tea time!" and msgs[-1]["timer_id"] == timers[0]["id"]
    assert store.recent_messages("riko", 10) == []          # Main untouched
    fin = events_of(c, "turn_finished")[-1]
    assert fin["origin"] == "timer_webchat" and fin["conversation_id"] == chat["id"]
    # a Main-chat timer still says origin 'timer'
    store.add_timer("riko", "main one", "Main reminder", iso_ago(1), [],
                    {"settings": None})
    llm.steps.append({"content": "Main reminder done."})
    app.state.timer_scheduler.tick()
    fin = events_of(c, "turn_finished")[-1]
    assert fin["origin"] == "timer" and fin["conversation_id"] == "main-riko"
    llm.close()


# ── the chat listener (second port) ─────────────────────────────────────────

def test_chat_listener_routing(tmp_path):
    web = tmp_path / "webchat"
    (web / "js").mkdir(parents=True)
    (web / "index.html").write_text("<h1>chat page</h1>")
    (web / "js" / "app.js").write_text("export const x = 1;")
    (tmp_path / "secret.txt").write_text("nope")
    app, llm = make_app(tmp_path, [{"content": "x"}], api_key="k3y")
    lc = TestClient(ChatListener(app, webchat_dir=web))
    r = lc.get("/")
    assert r.status_code == 200 and "chat page" in r.text
    r = lc.get("/webchat/js/app.js")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/javascript")
    assert lc.get("/webchat/js").status_code == 404                 # no listing
    assert lc.get("/webchat/").status_code == 404
    assert lc.get("/webchat/%2e%2e/secret.txt").status_code == 404  # traversal
    assert lc.get("/webchat/js/%2e%2e/%2e%2e/secret.txt").status_code == 404
    assert lc.get("/webchat/..%2fsecret.txt").status_code == 404
    assert safe_file(web, "../secret.txt") is None
    assert safe_file(web, "js/../index.html") is None
    assert safe_file(web, "/etc/passwd") is None
    assert lc.get("/other").status_code == 404
    assert lc.post("/", json={}).status_code == 404
    # /api is the main app, auth included
    assert lc.get("/api/health").status_code == 200
    assert lc.get("/api/conversations").status_code == 401
    r = lc.get("/api/conversations", headers={"Authorization": "Bearer k3y"})
    assert r.status_code == 200 and r.json()["conversations"][0]["id"] == "main-riko"
    # placeholder while the page is not built
    lc2 = TestClient(ChatListener(app, webchat_dir=tmp_path / "missing"))
    r = lc2.get("/")
    assert r.status_code == 200 and "not installed" in r.text
    llm.close()


def test_health_reports_chat_port_and_parse(tmp_path):
    app, llm = make_app(tmp_path, [{"content": "x"}], chat_port=18005)
    assert TestClient(app).get("/api/health").json()["chat_port"] == 18005
    app2, llm2 = make_app(tmp_path / "b", [{"content": "x"}])
    assert TestClient(app2).get("/api/health").json()["chat_port"] is None
    assert parse_chat_port(None) == 8005
    assert parse_chat_port("") == 0 and parse_chat_port("0") == 0
    assert parse_chat_port("18713") == 18713
    with pytest.raises(ValueError):
        parse_chat_port("70000")
    llm.close()
    llm2.close()


def test_config_page_links_the_chat_port():
    page = (REPO / "hub" / "static" / "index.html").read_text(encoding="utf-8")
    assert "chat_port" in page and "location.hostname" in page


# ── pure helpers ────────────────────────────────────────────────────────────

def test_turn_stream_think_blocks_and_retries():
    got = []
    s = C.TurnStream(lambda e, d: got.append((e, d)))
    s.round_start()
    s.attempt_start()
    for ch in ["<think>hm", "m</think>", "Hi", " there"]:
        s.on_delta(ch)
    assert "".join(d["text"] for e, d in got if e == "delta") == "Hi there"
    s.attempt_start()                         # brain retry of the same step
    assert got[-1] == ("replace", {"text": ""})
    s.on_delta("Again")
    s.round_start()                           # next tool-loop step
    s.on_delta("More")
    assert s.partial_text() == "Again\n\nMore"
    got.clear()
    t = C.TurnStream(lambda e, d: got.append((e, d)))
    t.round_start()
    for ch in ["[ne", "utral] ", "[wave]", " Hey", " you"]:
        t.on_delta(ch)
    assert "".join(d["text"] for e, d in got if e == "delta") == "Hey you"
    assert C.visible_text("[happy] A [wave] B") == "A [wave] B"   # inline kept
    assert C.quick_title("  hello\n  world  ") == "hello world"
    assert C.recall_label(None, "main-x", "c_1") == "(main chat)"
    assert C.recall_label({"title": 'A "q"'}, "c_2", "c_1") == "(chat \"A 'q'\")"
    assert C.recall_label(None, "c_1", "c_1") == ""


def test_change_notifier_debounces_per_id():
    sent = []
    n = C.ChangeNotifier(lambda t, **kw: sent.append(kw), interval_s=0.2)
    for _ in range(5):
        n.changed("c_a", "message")
    n.changed("c_b", "created")
    assert [x["id"] for x in sent] == ["c_a", "c_b"]
    time.sleep(0.35)
    assert [x["id"] for x in sent] == ["c_a", "c_b", "c_a"]   # one trailing
    n.changed("c_a", "deleted")
    assert sent[-1] == {"id": "c_a", "op": "deleted"}


def test_temporary_window_is_twice_the_normal_window(tmp_path):
    from hub.recall import build_turn_memory
    store = Store(tmp_path / "hub.db")
    store.add_persona(pid="riko", name="Riko", keywords=[], system_prompt="s",
                      greeting="g", tts_voice="v")
    hist = [{"id": i, "role": "user", "content": f"m{i}"} for i in range(1, 41)]
    cfg = {"enabled": True, "recent_messages": 6, "summaries": True}
    kw = dict(persona_id="riko", text="", mem_cfg=cfg, max_history=40,
              history=hist, auto_remember=True, tools_offered=False,
              include_recall=False, conversation_id="c_xxxxxxxxxxxx")
    assert build_turn_memory(store, None, **kw)["window_size"] == 6
    assert build_turn_memory(store, None, temporary=True, **kw)["window_size"] == 12
    store.close()
