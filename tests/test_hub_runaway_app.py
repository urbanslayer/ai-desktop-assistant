"""RG1 (docs/RUNAWAY_GUARD.md) app-level tests: a full runaway turn
through the real app — the stored row is the hub's plain notice with
meta.runaway, the degenerate text is stored nowhere, the web chat's bubble
is replaced by the notice over the existing `replace` event, the next turn
and prewarm still work, and the settings validate + round-trip.

Harness: the same fake OpenAI-compatible HTTP server style as
tests/test_hub_conversations.py (create_app + llm_defaults base_url)."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from fastapi.testclient import TestClient

from hub.runaway import RUNAWAY_NOTICE
from hub.server import create_app

LOOP_CHUNK = "the cat sat on the mat and the cat slept. "   # 42 chars


class FakeLLM:
    """A fake /v1 server. mode 'loop' streams the same sentence forever
    (the 164 s incident shape); mode 'ok' streams a normal reply."""

    def __init__(self, mode="loop", text="All sorted."):
        self.mode = mode
        self.text = text
        self.lock = threading.Lock()
        self.chat_requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *a):
                pass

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
                with outer.lock:
                    outer.chat_requests.append(body)
                    mode, text = outer.mode, outer.text
                if worker:
                    step = {"content": "[]" if "extract" in sys0
                            else "Chat title" if "titles" in sys0 else "ok"}
                elif body.get("max_tokens") == 1:      # a prewarm
                    step = {"content": "."}
                else:
                    step = ({"content": LOOP_CHUNK * 80} if mode == "loop"
                            else {"content": text})
                if not body.get("stream"):
                    return self._plain(step)
                return self._stream(step)

            def _plain(self, step):
                self._json({"id": "x", "object": "chat.completion", "created": 0,
                            "model": "fake-model",
                            "choices": [{"index": 0,
                                         "message": {"role": "assistant",
                                                     "content": step["content"]},
                                         "finish_reason": "stop"}],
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
                    content = step.get("content") or ""
                    chunks = step.get("chunks")
                    if chunks is None and content:
                        k = max(1, len(content) // 3)
                        chunks = [content[i:i + k] for i in range(0, len(content), k)]
                    for ch in chunks or []:
                        self._chunk({"role": "assistant", "content": ch})
                        time.sleep(0.005)
                    self._chunk({}, "stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _app(tmp_path, llm):
    app = create_app(tmp_path / "hubdata", api_key=None,
                     llm_defaults={"base_url": llm.base_url, "model": "auto"},
                     tools_defaults={"searxng_url": ""})
    app.state.conv_notify.interval_s = 0.0   # no debounce in tests
    return app


def test_api_chat_runaway_stores_notice(tmp_path):
    llm = FakeLLM(mode="loop")
    client = TestClient(_app(tmp_path, llm))
    r = client.post("/api/chat", json={"text": "tell me about cats",
                                       "source": "test"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["reply"] == RUNAWAY_NOTICE
    msgs = client.get("/api/history").json()["messages"]
    assistant = [m for m in msgs if m["role"] == "assistant"]
    assert assistant, msgs
    row = assistant[-1]
    assert row["content"] == RUNAWAY_NOTICE
    meta = row.get("meta") or {}
    assert meta.get("runaway", {}).get("reason") == "loop"
    assert meta["runaway"]["chars"] >= 600
    # the degenerate text is stored nowhere
    assert all(LOOP_CHUNK not in m["content"] for m in msgs)


def test_webchat_sse_replace_then_next_turn_and_prewarm(tmp_path):
    llm = FakeLLM(mode="loop")
    client = TestClient(_app(tmp_path, llm))
    chat = client.post("/api/conversations", json={"title": "rg1"}).json()
    cid = chat["id"]
    with client.stream("POST", f"/api/conversations/{cid}/chat",
                       json={"text": "tell me about cats"}) as r:
        assert r.status_code == 200
        events = []
        event = None
        for line in r.iter_lines():
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                events.append((event, json.loads(line[6:])))
                event = None
    kinds = [e for e, _ in events]
    assert kinds[0] == "start"
    assert "delta" in kinds
    assert kinds[-2:] == ["replace", "done"], kinds
    assert dict(events)["replace"]["text"] == RUNAWAY_NOTICE
    assert dict(events)["done"]["reply"] == RUNAWAY_NOTICE
    assert dict(events)["done"].get("stop_reason") is None
    rows = client.get(f"/api/conversations/{cid}/messages").json()["messages"]
    assistant = [m for m in rows if m["role"] == "assistant"]
    assert assistant[-1]["content"] == RUNAWAY_NOTICE
    assert (assistant[-1].get("meta") or {}).get("runaway", {}).get("reason") == "loop"
    assert all(LOOP_CHUNK not in m["content"] for m in rows)
    # the next turn works: the in-flight entry is cleared, the chat answers
    with llm.lock:
        llm.mode = "ok"
        llm.text = "Yes — three of them."
    with client.stream("POST", f"/api/conversations/{cid}/chat",
                       json={"text": "and?"}) as r:
        events2 = []
        event = None
        for line in r.iter_lines():
            if line.startswith("event: "):
                event = line[len("event: "):]
            elif line.startswith("data: "):
                events2.append((event, json.loads(line[6:])))
                event = None
    assert events2[-1][0] == "done"
    assert events2[-1][1]["reply"] == "Yes — three of them."
    # prewarm still works after the runaway turn
    pr = client.post("/api/chat/prewarm", json={"conversation_id": cid})
    assert pr.status_code == 202


def test_settings_validation_and_roundtrip(tmp_path):
    llm = FakeLLM(mode="ok")
    client = TestClient(_app(tmp_path, llm))
    r = client.put("/api/settings", json={
        "llm": {"runaway_guard": {"loop_ratio": 9.0, "max_reply_chars": 777}}})
    assert r.status_code == 200, r.text
    llm_out = client.get("/api/settings").json()["llm"]
    assert llm_out["runaway_guard"]["loop_ratio"] == 9.0
    assert llm_out["runaway_guard"]["max_reply_chars"] == 777
    # bad values are rejected
    for bad in ({"loop_ratio": 0.5}, {"loop_ratio": 65}, {"loop_repeats": 1},
                {"loop_repeats": 101}, {"max_reply_chars": 10},
                {"max_reasoning_chars": 10}, {"max_attempt_seconds": 1},
                {"max_attempt_seconds": 4000}, {"enabled": "yes"},
                {"nope": 1}):
        assert client.put("/api/settings",
                          json={"llm": {"runaway_guard": bad}}).status_code == 422, bad
    # null removes the override -> defaults again
    r = client.put("/api/settings",
                   json={"llm": {"runaway_guard": {"loop_ratio": None}}})
    assert r.status_code == 200
    llm_out = client.get("/api/settings").json()["llm"]
    assert llm_out["runaway_guard"].get("loop_ratio") in (None, 4.0)