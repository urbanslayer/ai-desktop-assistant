"""find_tools -> same-turn dispatch regression (live bug 2026-12-02).

In the web chat, find_tools offered the gated-out web group mid-turn, the
model then called web_search / research / fetch_page and every call failed
with "unknown tool '...'": the toolloop's append-only offer hook appended a
schema-only shim to the OFFERED list but never put an executable spec into
the turn's dispatch map. These tests drive a REAL hub (create_app) against a
fake OpenAI-compatible LLM (plain + streaming) and a fake SearXNG, on every
chat path that runs a model turn: POST /api/chat, the SSE
POST /api/conversations/{id}/chat, regenerate and edit.

The fake LLM is driven by the request CONTENT, not a call counter, so a
prewarm or memory-worker call can never shift the script:
  * no tool message yet           -> call find_tools(query)
  * find_tools result, no follow  -> call every tool find_tools offered
                                     (the web test: web_search only)
  * anything else                 -> final text
"""
from __future__ import annotations

import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub.server import create_app
import hub.tool_gate as tool_gate

FINAL = "Found a few deals for you."
WORKER_PREFIXES = ("You write episodic memories", "You extract memories",
                   "You write short titles")


class _Server:
    def __init__(self, handler_cls):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class FakeSearx(_Server):
    def __init__(self):
        outer = self
        self.queries: list[str] = []

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                from urllib.parse import parse_qs, urlparse
                q = parse_qs(urlparse(self.path).query).get("q", [""])[0]
                outer.queries.append(q)
                body = json.dumps({"results": [
                    {"title": "RTX 5070 Ti 16GB used", "url":
                     "https://example.com/listing/1", "content":
                     "GBP 599 used, like new"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        super().__init__(H)


class ScriptLLM(_Server):
    """`query` = the find_tools query; `call_only` = restrict the follow-up
    calls to these names (None = call every tool find_tools offered)."""

    def __init__(self, query: str, call_only=None):
        self.query = query
        self.call_only = call_only
        self.turn_requests: list[dict] = []
        self.offered_by_find: list[list[str]] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def _json(self, payload):
                b = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                self._json({"object": "list", "data": [
                    {"id": "fake-model", "object": "model"}]})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                msgs = body.get("messages") or []
                sys0 = str((msgs or [{}])[0].get("content") or "")
                if sys0.startswith(WORKER_PREFIXES) or body.get("max_tokens") == 1:
                    step = {"content": "[]" if "extract" in sys0 else "ok"}
                else:
                    outer.turn_requests.append(body)
                    step = outer._step(body)
                if body.get("stream"):
                    return self._stream(step)
                msg = {"role": "assistant", "content": step.get("content")}
                if step.get("tool_calls"):
                    msg["tool_calls"] = [
                        {"id": c["id"], "type": "function",
                         "function": {"name": c["name"],
                                      "arguments": c["arguments"]}}
                        for c in step["tool_calls"]]
                self._json({"id": "x", "object": "chat.completion",
                            "created": 0, "model": "fake-model",
                            "choices": [{"index": 0, "message": msg,
                                         "finish_reason": "tool_calls"
                                         if step.get("tool_calls") else "stop"}],
                            "usage": {"prompt_tokens": 1,
                                      "completion_tokens": 1,
                                      "total_tokens": 2}})

            def _chunk(self, delta, finish=None):
                p = {"id": "x", "object": "chat.completion.chunk", "created": 0,
                     "model": "fake-model",
                     "choices": [{"index": 0, "delta": delta,
                                  "finish_reason": finish}]}
                self.wfile.write(b"data: " + json.dumps(p).encode() + b"\n\n")
                self.wfile.flush()

            def _stream(self, step):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    if step.get("content"):
                        self._chunk({"role": "assistant",
                                     "content": step["content"]})
                    for i, c in enumerate(step.get("tool_calls") or []):
                        self._chunk({"tool_calls": [{
                            "index": i, "id": c["id"], "type": "function",
                            "function": {"name": c["name"],
                                         "arguments": c["arguments"]}}]})
                    self._chunk({}, "tool_calls" if step.get("tool_calls")
                                else "stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *a):
                pass
        super().__init__(H)

    @property
    def base_url(self):
        return self.url + "/v1"

    def _step(self, body: dict) -> dict:
        msgs = body.get("messages") or []
        # only THIS turn's tool traffic: after the newest user message
        last_user = max((i for i, m in enumerate(msgs)
                         if m.get("role") == "user"), default=-1)
        turn = msgs[last_user + 1:]
        calls = [c for m in turn if m.get("role") == "assistant"
                 for c in (m.get("tool_calls") or [])]
        names = [c["function"]["name"] for c in calls]
        if not names:
            return {"tool_calls": [{"id": "f1", "name": "find_tools",
                                    "arguments": json.dumps(
                                        {"query": self.query})}]}
        if names == ["find_tools"]:
            offered = [t["function"]["name"] for t in body.get("tools") or []]
            find_msg = next(m for m in turn if m.get("role") == "tool"
                            and m.get("tool_call_id") == "f1")
            found = re.findall(r"([a-z][a-z0-9_]*)\(",
                               str(find_msg.get("content") or ""))
            found = [n for n in dict.fromkeys(found) if n in offered]
            self.offered_by_find.append(found)
            want = [n for n in found
                    if self.call_only is None or n in self.call_only]
            if not want and self.call_only:
                # the group is already offered (sticky after the previous
                # turn's find_tools): call it straight from the array
                want = [n for n in self.call_only if n in offered]
            if not want:
                return {"content": FINAL}
            return {"tool_calls": [
                {"id": f"c{i}", "name": n,
                 "arguments": json.dumps(_args_for(n))}
                for i, n in enumerate(want)]}
        return {"content": FINAL}


def _args_for(name: str) -> dict:
    return {"web_search": {"query": "nvidia 5070 ti 16gb deal"},
            "fetch_page": {"url": "https://example.com/listing/1"},
            "research": {"task": "find a 5070 ti deal"}}.get(name, {})


ASK = ("Jahoda, can you please see if you can find me the best deal, used "
       "or new on a nvidia 5070 ti 16Gb card? ebay, amazon, even facebook "
       "marketplace.")
WEB_QUERY = "web search browse internet for product prices deals"


@pytest.fixture
def rig(tmp_path):
    made = []

    def build(query=WEB_QUERY, call_only=("web_search",)):
        searx = FakeSearx()
        llm = ScriptLLM(query, call_only=call_only)
        app = create_app(tmp_path / f"hub{len(made)}",
                         llm_defaults={"base_url": llm.base_url,
                                       "model": "auto"},
                         tools_defaults={"searxng_url": searx.url})
        app.state.conv_notify.interval_s = 0.0
        client = TestClient(app)
        client.put("/api/settings", json={"memory": {"embedder": "none"}})
        made.append((app, searx, llm))
        return client, llm, searx
    yield build
    for app, searx, llm in made:
        try:
            app.state.mcp.shutdown()
        except Exception:
            pass
        searx.close()
        llm.close()


def _sse(client, path, body):
    out, event = [], None
    with client.stream("POST", path, json=body) as r:
        assert r.status_code == 200, r.read()
        for line in r.iter_lines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                out.append((event, json.loads(line[6:])))
                event = None
    assert out and out[-1][0] == "done", out[-3:]
    return out


def _log(client, since_names=None):
    return client.get("/api/tools/log", params={"limit": 200}).json()["entries"]


def _assert_web_search_dispatched(client, llm, searx):
    entries = _log(client)
    ws = [e for e in entries if e["tool"] == "web_search"]
    assert ws, [(e["tool"], e["ok"], e["error"]) for e in entries]
    assert all(e["ok"] for e in ws), [(e["tool"], e["error"]) for e in ws]
    assert not any("unknown tool" in str(e.get("error") or "")
                   for e in entries), entries
    assert searx.queries, "web_search never reached SearXNG"
    # the result reached round 3 (the model step after web_search)
    last = llm.turn_requests[-1]
    tool_msgs = [m for m in last["messages"] if m.get("role") == "tool"]
    assert any("example.com/listing/1" in str(m.get("content"))
               for m in tool_msgs), tool_msgs


def _web_gated_out_first(llm):
    first = llm.turn_requests[0]
    names = [t["function"]["name"] for t in first.get("tools") or []]
    assert "find_tools" in names
    assert "web_search" not in names   # the owner's ask opens no web group


def test_api_chat_find_tools_then_web_search_executes(rig):
    client, llm, searx = rig()
    r = client.post("/api/chat", json={"text": ASK, "source": "android"})
    assert r.status_code == 200, r.text
    _web_gated_out_first(llm)
    _assert_web_search_dispatched(client, llm, searx)


def test_sse_chat_find_tools_then_web_search_executes(rig):
    client, llm, searx = rig()
    cid = "main-riko"
    assert client.get(f"/api/conversations/{cid}").status_code == 200
    evs = _sse(client, f"/api/conversations/{cid}/chat", {"text": ASK})
    _web_gated_out_first(llm)
    _assert_web_search_dispatched(client, llm, searx)
    tool_evs = [d for e, d in evs if e == "tool"]
    assert not [d for d in tool_evs if d.get("state") == "error"], tool_evs


def test_regenerate_and_edit_find_tools_then_web_search_executes(rig):
    client, llm, searx = rig()
    r = client.post("/api/conversations", json={})
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    _sse(client, f"/api/conversations/{cid}/chat", {"text": ASK})
    n0 = len(searx.queries)
    _sse(client, f"/api/conversations/{cid}/regenerate", {})
    assert len(searx.queries) > n0, "regenerate never dispatched web_search"
    _assert_web_search_dispatched(client, llm, searx)
    msgs = client.get(f"/api/conversations/{cid}/messages").json()
    rows = msgs.get("messages") if isinstance(msgs, dict) else msgs
    last_user = [m for m in rows if m["role"] == "user"][-1]
    n1 = len(searx.queries)
    _sse(client, f"/api/conversations/{cid}/edit",
         {"message_id": last_user["id"], "text": ASK + " Thanks!"})
    assert len(searx.queries) > n1, "edit never dispatched web_search"
    _assert_web_search_dispatched(client, llm, searx)


def test_fired_timer_find_tools_then_web_search_executes(rig):
    """A fired timer's turn (captured tool ids incl. find_tools, no web
    group) can open and RUN the web group through find_tools too."""
    client, llm, searx = rig()
    app = client.app
    store = app.state.memory_worker.store
    due = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 60))
    store.add_timer("riko", "deals", "Check the card deals again for me",
                    due, [], {"settings": None,
                              "tool_ids": ["find_tools", "weather"]})
    assert app.state.timer_scheduler.tick() == 1
    first = [t["function"]["name"] for t in llm.turn_requests[0]["tools"]]
    assert "find_tools" in first and "web_search" not in first
    _assert_web_search_dispatched(client, llm, searx)


def test_sse_tool_error_event_carries_the_reason(rig):
    """A failed call's SSE `tool` event carries `error` (the page shows it
    in the chip details) — here a hallucinated tool name."""
    client, llm, _searx = rig(query="zzqx nothing matches", call_only=())
    llm._step = lambda body: (
        {"tool_calls": [{"id": "b1", "name": "no_such_tool",
                         "arguments": "{}"}]}
        if not any(m.get("role") == "tool" for m in body["messages"])
        else {"content": FINAL})
    evs = _sse(client, "/api/conversations/main-riko/chat", {"text": "hi"})
    errs = [d for e, d in evs if e == "tool" and d.get("status") == "error"]
    assert errs and errs[0]["error"] == "unknown tool 'no_such_tool'"
    running = [d for e, d in evs if e == "tool" and d.get("status") == "running"]
    assert running and "error" not in running[0]


@pytest.mark.parametrize("text", [
    "search the web for the latest news on gpus",   # opens the web group
    "set a timer for ten minutes and tell me the weather",
    "hello there"])
def test_web_chat_offers_the_same_hub_tools_as_classic(rig, text):
    """docs/WEBCHAT.md: a web-chat turn gets the classic turn's HUB tools
    (only client tools/body are excluded) — same names, same order."""
    client, llm, _searx = rig(call_only=())
    r = client.post("/api/conversations", json={})
    cid = r.json()["id"]
    _sse(client, f"/api/conversations/{cid}/chat", {"text": text})
    web = [t["function"]["name"] for t in llm.turn_requests[0]["tools"]]
    client2, llm2, _s2 = rig(call_only=())
    assert client2.post("/api/chat", json={"text": text}).status_code == 200
    classic = [t["function"]["name"] for t in llm2.turn_requests[0]["tools"]]
    assert web == classic
    if "web" in text:
        assert {"web_search", "fetch_page", "research"} <= set(web)
    assert {"timer", "weather", "find_tools", "remember"} <= set(web)


@pytest.mark.parametrize("query", [
    WEB_QUERY, "play a song", "make the avatar dance",
    "read my bookmarks aloud", "research a topic on the internet"])
@pytest.mark.parametrize("path", ["api", "sse"])
def test_no_unknown_tool_for_anything_find_tools_offered(rig, query, path):
    """Whatever find_tools reports as offered is executable in the same
    turn: a call may fail on its arguments, never as 'unknown tool'."""
    client, llm, _searx = rig(query=query, call_only=None)
    text = "hello there, quick one for you"   # opens no gated group
    if path == "api":
        assert client.post("/api/chat", json={"text": text}).status_code == 200
    else:
        _sse(client, "/api/conversations/main-riko/chat", {"text": text})
    assert llm.offered_by_find and llm.offered_by_find[0], \
        f"find_tools offered nothing for {query!r}"
    offered = set(llm.offered_by_find[0])
    entries = [e for e in _log(client) if e["tool"] in offered]
    assert {e["tool"] for e in entries} == offered
    bad = [(e["tool"], e["error"]) for e in entries
           if "unknown tool" in str(e.get("error") or "")]
    assert not bad, bad
