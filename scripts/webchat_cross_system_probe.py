#!/usr/bin/env python3
"""Cross-system probe for the web chat (docs/WEBCHAT.md "Acceptance", WC3).

Starts a REAL scratch hub subprocess (`python -m hub.server`, fresh data dir,
RIKO_HUB_PORT / RIKO_CHAT_PORT on free loopback ports) wired to a fake
OpenAI-compatible STREAMING LLM that runs inside this probe (`FakeLLM`:
`/v1/models` in radiance's real shapes + `stream=true` chat completions with
tool calls), then drives everything the contract's Acceptance list names
THROUGH THE CHAT PORT:

  create chat, stream a turn (>= 3 deltas, done.reply == stored row), a second
  chat never sees the first chat's verbatim lines (asserted on the fake LLM's
  received messages), a recalled episode from chat A appears labelled in chat
  B's prompt, a temporary chat writes no episode/facts, Main chat via
  /api/chat (no conversation_id) still works and is listed under
  /api/conversations/main-<pid>/messages, a streamed tool call, regenerate,
  edit (+ 409 on a non-last message), text + image attachments (image parts
  on that turn only, placeholder afterwards), image attach rejected (422)
  when capabilities say no images, WC4 document attachments (xlsx + docx:
  kind document + chars, the sheet's Markdown table and the docx heading in
  that turn's prompt, GET original bytes/mime and ?as=text), auto title,
  search hit, export, health chat_port = RIKO_CHAT_PUBLIC_PORT.

Usage:
    uv run python scripts/webchat_cross_system_probe.py            # run all checks
    uv run python scripts/webchat_cross_system_probe.py --serve     # just run hub+fake
                                                                    # and print URLs
                                                                    # (for tests/webchat/capture.py --hub-url)
Exit 0 = all checks passed. Never touches ports 8002/8005/8766.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
FORBIDDEN_PORTS = {8002, 8005, 8766}
KEY = "probe-key"

# /v1/models entries in radiance's REAL shapes (eve, 2026-12-02): a resident
# model with `capabilities` and a cold one without the key at all.
RESIDENT_ENTRY = {
    "id": "flashnext", "object": "model", "owned_by": "radiance",
    "max_model_len": 200000, "root": "/models/flashnext",
    "state": "resident",
    "capabilities": {"chat": True, "tools": True, "reasoning": True,
                     "grammar": True, "embedding": False, "image": True}}
COLD_ENTRY = {"id": "artemis", "object": "model", "owned_by": "radiance",
              "state": "cold", "priority": 0, "pinned": False, "tp": 2}

WORKER_PREFIXES = ("You write episodic memories", "You extract memories",
                   "You write short titles")
CODE_REPLY = ("Here is a tiny helper:\n\n```python\ndef group_by_day(rows):\n"
              "    out = {}\n    for r in rows:\n        out.setdefault(r.day, [])"
              ".append(r)\n    return out\n```\n\nIt groups **rows** by day.")


def free_port() -> int:
    while True:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        if port not in FORBIDDEN_PORTS:
            return port


def tiny_png(rgb=(255, 0, 0), w=16, h=16) -> bytes:
    raw = b"".join(b"\x00" + bytes(rgb) * w for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def tiny_xlsx() -> bytes:
    """WC4: a one-sheet workbook (openpyxl writer)."""
    import io
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Fruit"
    for row in (["Fruit", "Kilos"], ["Mango", 4242], ["Kiwi", 7]):
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def tiny_docx() -> bytes:
    """WC4: a minimal Word document (zip + XML strings)."""
    import io
    import zipfile
    doc = ('<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.'
           'openxmlformats.org/wordprocessingml/2006/main"><w:body>'
           '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Probe memo</w:t></w:r></w:p>'
           '<w:p><w:r><w:t>The secret word is papaya.</w:t></w:r></w:p></w:body></w:document>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", doc)
    return buf.getvalue()


def message_text(m: dict) -> str:
    c = m.get("content")
    if isinstance(c, list):
        return "\n".join(str(p.get("text") or "") for p in c if isinstance(p, dict))
    return str(c or "")


# ── fake OpenAI-compatible streaming LLM ──────────────────────────────────

class FakeLLM:
    """`/v1/models` + `/v1/chat/completions` (stream and non-stream).

    Turn requests are answered by `steps` (a queue; each step = {content,
    chunks?, tool_calls?: [{id,name,arguments}], delay?}) and, when the
    queue is empty, by `default_step(body)`: an echo of the last user
    message plus a fenced code block, streamed in many small chunks.
    Memory-worker calls (summaries / reflect / titles) get canned answers.
    Every request body is recorded: `turns`, `worker`, `prewarms`."""

    def __init__(self, models: list | None = None, title: str = "Grouping rows by day",
                 summary: str = "Title: Chat — Summary: The user and Riko chatted."):
        self.models = list(models if models is not None else [RESIDENT_ENTRY, COLD_ENTRY])
        self.title = title
        self.summary = summary
        self.steps: list[dict] = []
        self.turns: list[dict] = []
        self.worker: list[dict] = []
        self.prewarms: list[dict] = []
        self.reflect_facts: list[str] = []
        self.lock = threading.Lock()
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
                if self.path.rstrip("/").endswith("/models"):
                    with outer.lock:
                        data = list(outer.models)
                    return self._json({"object": "list", "data": data})
                self._json({"error": "not found"}, 404)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}")
                if not self.path.rstrip("/").endswith("/chat/completions"):
                    return self._json({"error": "not found"}, 404)
                step = outer._answer(body)
                if step.get("http_error"):
                    return self._json({"error": {"message": "fake failure"}},
                                      int(step["http_error"]))
                if not body.get("stream"):
                    return self._plain(body, step)
                return self._stream(step)

            def _plain(self, body, step):
                msg = {"role": "assistant", "content": step.get("content") or None}
                if step.get("tool_calls"):
                    msg["tool_calls"] = [
                        {"id": c["id"], "type": "function",
                         "function": {"name": c["name"], "arguments": c["arguments"]}}
                        for c in step["tool_calls"]]
                self._json({"id": "x", "object": "chat.completion", "created": 0,
                            "model": body.get("model") or "flashnext",
                            "choices": [{"index": 0, "message": msg,
                                         "finish_reason": "tool_calls"
                                         if step.get("tool_calls") else "stop"}],
                            "usage": {"prompt_tokens": 10, "completion_tokens": 3,
                                      "total_tokens": 13}})

            def _chunk(self, delta, finish=None):
                payload = {"id": "x", "object": "chat.completion.chunk", "created": 0,
                           "model": "flashnext",
                           "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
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
                        k = max(1, len(content) // 8)
                        chunks = [content[i:i + k] for i in range(0, len(content), k)]
                    for ch in chunks or []:
                        self._chunk({"role": "assistant", "content": ch})
                        time.sleep(step.get("chunk_s", 0.02))
                    for idx, c in enumerate(step.get("tool_calls") or []):
                        self._chunk({"tool_calls": [{
                            "index": idx, "id": c["id"], "type": "function",
                            "function": {"name": c["name"], "arguments": c["arguments"]}}]})
                    self._chunk({}, "tool_calls" if step.get("tool_calls") else "stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def set_images(self, on: bool):
        """Flip the resident model's capabilities.image."""
        with self.lock:
            entry = json.loads(json.dumps(RESIDENT_ENTRY))
            entry["capabilities"]["image"] = bool(on)
            self.models = [entry, COLD_ENTRY]

    def _answer(self, body: dict) -> dict:
        msgs = body.get("messages") or []
        sys0 = message_text(msgs[0]) if msgs else ""
        with self.lock:
            if body.get("max_tokens") == 1:
                self.prewarms.append(body)
                return {"content": "."}
            if sys0.startswith(WORKER_PREFIXES):
                self.worker.append(body)
                if sys0.startswith("You extract memories"):
                    # one fact quoting the transcript, so a reflect on the
                    # wrong chat (a temporary one) would be visible in facts
                    tx = message_text(msgs[-1])
                    marks = [w for w in ("BLUEBERRYZEBRA", "temporary chat line")
                             if w in tx]
                    return {"content": json.dumps(
                        self.reflect_facts or [f"The user mentioned {m}." for m in marks])}
                if sys0.startswith("You write short titles"):
                    return {"content": self.title}
                return {"content": self.summary}
            self.turns.append(body)
            if self.steps:
                return self.steps.pop(0)
        return self.default_step(body)

    @staticmethod
    def default_step(body: dict) -> dict:
        msgs = body.get("messages") or []
        last = next((m for m in reversed(msgs) if m.get("role") == "user"), {})
        said = " ".join(message_text(last).split())[:80]
        return {"content": f"You said: {said}\n\n{CODE_REPLY}"}

    def last_turn_texts(self) -> str:
        return "\n".join(message_text(m) for m in self.turns[-1]["messages"])


# ── the scratch hub subprocess ────────────────────────────────────────────

class ScratchHub:
    def __init__(self, llm_base_url: str, public_chat_port: int | None = None,
                 env_extra: dict | None = None, log_path: Path | None = None):
        self.port = free_port()
        self.chat_port = free_port()
        self.public_chat_port = public_chat_port
        scratch = os.environ.get("TMPDIR") or tempfile.gettempdir()
        self.data = Path(tempfile.mkdtemp(prefix="wc3-hub-", dir=scratch))
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("RIKO_", "LLM_", "HA_"))}
        env.update({
            "RIKO_HUB_PORT": str(self.port), "RIKO_HUB_HOST": "127.0.0.1",
            "RIKO_CHAT_PORT": str(self.chat_port), "RIKO_HUB_KEY": KEY,
            "RIKO_HUB_DATA": str(self.data), "RIKO_LLM_BASE_URL": llm_base_url,
            "RIKO_LLM_API_KEY": "fake", "RIKO_LLM_MODEL": "auto",
            "RIKO_TTS_BASE_URL": "", "RIKO_SEARXNG_URL": "", "TZ": "Europe/London",
            "PYTHONUNBUFFERED": "1"})
        if public_chat_port:
            env["RIKO_CHAT_PUBLIC_PORT"] = str(public_chat_port)
        env.update(env_extra or {})
        self.log_path = log_path or (self.data / "hub.log")
        self._log = open(self.log_path, "wb")
        self.proc = subprocess.Popen([sys.executable, "-m", "hub.server"], cwd=str(REPO),
                                     env=env, stdout=self._log, stderr=subprocess.STDOUT,
                                     start_new_session=True)
        self.base = f"http://127.0.0.1:{self.port}"
        self.chat = f"http://127.0.0.1:{self.chat_port}"

    def wait_ready(self, timeout=60.0):
        end = time.time() + timeout
        while time.time() < end:
            if self.proc.poll() is not None:
                raise RuntimeError("hub exited early:\n" + self.log_path.read_text()[-3000:])
            try:
                for url in (self.base, self.chat):
                    urllib.request.urlopen(url + "/api/health", timeout=2).read()
                return
            except Exception:
                time.sleep(0.25)
        raise RuntimeError("hub never became healthy:\n" + self.log_path.read_text()[-3000:])

    def stop(self, keep_data=False):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(10)
            except Exception:
                os.killpg(self.proc.pid, signal.SIGKILL)
        self._log.close()
        if not keep_data:
            shutil.rmtree(self.data, ignore_errors=True)


# ── HTTP helpers (through the CHAT port) ─────────────────────────────────

class Api:
    def __init__(self, base: str, key: str = KEY):
        self.base = base
        self.key = key

    def req(self, method, path, body=None, raw=None, ctype=None, timeout=60):
        headers = {"Authorization": "Bearer " + self.key}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        elif raw is not None:
            data, headers["Content-Type"] = raw, ctype
        r = urllib.request.Request(self.base + path, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def json(self, method, path, body=None, expect=200):
        st, _h, data = self.req(method, path, body)
        if expect is not None and st != expect:
            raise AssertionError(f"{method} {path} -> {st}: {data[:300]!r}")
        return json.loads(data) if data else None

    def sse(self, path, body=None, timeout=120):
        """POST an SSE turn; returns (status, [(event, data)], n_network_reads)."""
        headers = {"Authorization": "Bearer " + self.key, "Accept": "text/event-stream",
                   "Content-Type": "application/json"}
        r = urllib.request.Request(self.base + path, data=json.dumps(body or {}).encode(),
                                   method="POST", headers=headers)
        try:
            resp = urllib.request.urlopen(r, timeout=timeout)
        except urllib.error.HTTPError as e:
            return e.code, [("http_error", e.read().decode(errors="replace"))], 0
        out, event, reads = [], None, 0
        with resp:
            for raw in resp:
                reads += 1
                line = raw.decode().rstrip("\r\n")
                if line.startswith("event: "):
                    event = line[7:]
                elif line.startswith("data: "):
                    out.append((event, json.loads(line[6:])))
                    event = None
        return resp.status, out, reads

    def upload(self, cid, name, data, mime="application/octet-stream"):
        boundary = "----wc3" + uuid.uuid4().hex
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                f"filename=\"{name}\"\r\nContent-Type: {mime}\r\n\r\n").encode() + data + \
            f"\r\n--{boundary}--\r\n".encode()
        st, _h, out = self.req("POST", f"/api/conversations/{cid}/attachments", raw=body,
                               ctype=f"multipart/form-data; boundary={boundary}")
        return st, (json.loads(out) if out else None)


def done_of(events):
    return next((d for e, d in events if e == "done"), None)


# ── the probe ────────────────────────────────────────────────────────────

def run_probe(verbose=True) -> list[str]:
    failures: list[str] = []

    def check(cond, msg):
        if verbose:
            print(("  ok   " if cond else "  FAIL ") + msg, flush=True)
        if not cond:
            failures.append(msg)

    llm = FakeLLM()
    public = free_port()
    hub = ScratchHub(llm.base_url, public_chat_port=public)
    try:
        hub.wait_ready()
        api = Api(hub.chat)              # EVERYTHING below goes through the chat port
        main_api = Api(hub.base)
        print(f"[probe] hub {hub.base} chat {hub.chat} llm {llm.base_url}", flush=True)
        health = api.json("GET", "/api/health")
        check(health.get("chat_port") == public,
              f"health chat_port = RIKO_CHAT_PUBLIC_PORT ({health.get('chat_port')} == {public})")
        st, _h, page = api.req("GET", "/")
        check(st == 200 and b"<html" in page.lower(), "chat port serves the page at /")
        # no embedder (recall runs on FTS5 + recency; no model download)
        api.json("PUT", "/api/settings", {"memory": {"embedder": "none"}})
        pid = api.json("GET", "/api/personas")[0]["id"]

        # capabilities from the resident entry
        caps = api.json("GET", "/api/conversations/capabilities")
        check(caps == {"images": True, "model": "flashnext"}, f"capabilities {caps}")

        # 1. create chat + streamed turn
        a = api.json("POST", "/api/conversations", {}, expect=201)
        st, evs, reads = api.sse(f"/api/conversations/{a['id']}/chat",
                                 {"text": "Tell me about kiwis and grouping rows"})
        deltas = [d for e, d in evs if e == "delta"]
        done = done_of(evs)
        check(st == 200 and [e for e, _ in evs][0] == "start", "stream starts with `start`")
        check(len(deltas) >= 3, f"{len(deltas)} delta events (>= 3)")
        stored = api.json("GET", f"/api/conversations/{a['id']}/messages")["messages"]
        check(done is not None and stored[-1]["role"] == "assistant"
              and done["reply"] == stored[-1]["content"], "done.reply == stored row")
        check("```python" in (done or {}).get("reply", ""), "reply carries the code block")
        line_a = "My secret word in chat A is BLUEBERRYZEBRA"
        api.sse(f"/api/conversations/{a['id']}/chat", {"text": line_a})

        # 2. chat B never sees chat A's verbatim lines
        b = api.json("POST", "/api/conversations", {}, expect=201)
        api.sse(f"/api/conversations/{b['id']}/chat", {"text": "hello from chat B"})
        check("BLUEBERRYZEBRA" not in llm.last_turn_texts(),
              "chat B's prompt has none of chat A's verbatim lines")

        # 3. streamed tool call (recall, a hub tool) then a reply
        llm.steps = [{"content": "", "tool_calls": [{
            "id": "call_1", "name": "recall", "arguments": json.dumps({"query": "kiwis"})}]},
            {"content": "I looked it up: nothing yet about kiwis."}]
        st, evs, _ = api.sse(f"/api/conversations/{b['id']}/chat", {"text": "what do you remember about kiwis?"})
        tools = [d for e, d in evs if e == "tool"]
        check(any(t["name"] == "recall" and t["status"] == "done" for t in tools),
              f"tool events streamed {[(t['name'], t['status']) for t in tools]}")
        check("nothing yet" in (done_of(evs) or {}).get("reply", ""), "reply after the tool call")

        # 4. temporary chat
        t = api.json("POST", "/api/conversations", {"temporary": True}, expect=201)
        api.sse(f"/api/conversations/{t['id']}/chat", {"text": "temporary chat line"})

        # 5. Main chat via /api/chat (no conversation_id) — desktop path, main port
        r = main_api.json("POST", "/api/chat", {"text": "hi from the desktop"})
        mm = api.json("GET", f"/api/conversations/main-{pid}/messages")["messages"]
        check(r.get("conversation_id") == f"main-{pid}"
              and [m["content"] for m in mm][-2:] == ["hi from the desktop", r["reply"]],
              "Main chat via /api/chat lands in /api/conversations/main-<pid>/messages")

        # 6. auto title (memory worker) + conversation_changed
        end = time.time() + 30
        title = ""
        while time.time() < end:
            title = api.json("GET", f"/api/conversations/{a['id']}")
            if title.get("title_source") == "auto":
                break
            time.sleep(0.5)
        check(title.get("title") == llm.title and title.get("title_source") == "auto",
              f"auto title {title.get('title')!r} ({title.get('title_source')})")
        tmp_now = api.json("GET", f"/api/conversations/{t['id']}")
        check(tmp_now["title"] == "temporary chat line" and tmp_now["title_source"] == "",
              "temporary chat keeps only the quick title")
        evs_all = api.json("GET", "/api/events?after=0&wait=0")["events"]
        check(any(e["type"] == "conversation_changed" and e.get("id") == a["id"]
                  for e in evs_all), "conversation_changed published for the title")
        # owner rename is never overwritten
        api.json("PATCH", f"/api/conversations/{b['id']}", {"title": "Owner named"})

        # 7. episodes: age chat A + the temporary chat past the episode gap
        # (time travel in the probe's OWN scratch DB; the real worker thread
        # then closes + summarises) -> recall in chat C
        llm.summary = "Title: Kiwi talk — Summary: The user said their secret word is BLUEBERRYZEBRA and asked about kiwis."
        import sqlite3
        db = sqlite3.connect(str(hub.data / "hub.db"), timeout=10)
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3 * 3600))
        db.execute("UPDATE messages SET created_at=? WHERE conversation_id IN (?, ?)",
                   (old, a["id"], t["id"]))
        db.commit()
        db.close()
        end = time.time() + 60
        eps = []
        while time.time() < end:
            eps = api.json("GET", "/api/memory/episodes?limit=50").get("episodes", [])
            if any(e.get("conversation_id") == a["id"] and e.get("summary") for e in eps):
                break
            time.sleep(2)
        check(any(e.get("conversation_id") == a["id"] and e.get("summary") for e in eps),
              "chat A's episode was summarised by the worker")
        check(not any(e.get("conversation_id") == t["id"] for e in eps),
              "temporary chat produced no episode")
        c = api.json("POST", "/api/conversations", {}, expect=201)
        api.sse(f"/api/conversations/{c['id']}/chat", {"text": "what was my secret word BLUEBERRYZEBRA about kiwis?"})
        texts = llm.last_turn_texts()
        a_title = api.json("GET", f"/api/conversations/{a['id']}")["title"]
        check(f'(chat "{a_title}")' in texts and "BLUEBERRYZEBRA" in texts,
              "chat A's episode recalled + labelled in chat C's prompt")
        end = time.time() + 30
        facts = []
        while time.time() < end:
            facts = api.json("GET", "/api/memory").get("facts", [])
            if any("BLUEBERRYZEBRA" in str(f.get("text", "")) for f in facts):
                break
            time.sleep(1)
        check(any("BLUEBERRYZEBRA" in str(f.get("text", "")) for f in facts),
              "chat A's episode reflected a fact")
        check(not any("temporary" in str(f.get("text", "")) for f in facts),
              "temporary chat wrote no facts")

        # 8. regenerate
        before = api.json("GET", f"/api/conversations/{c['id']}/messages")["messages"]
        llm.steps = [{"content": "A regenerated answer."}]
        st, evs, _ = api.sse(f"/api/conversations/{c['id']}/regenerate")
        after = api.json("GET", f"/api/conversations/{c['id']}/messages")["messages"]
        check(st == 200 and len(after) == len(before)
              and after[-1]["content"] == "A regenerated answer."
              and after[-2]["id"] == before[-2]["id"], "regenerate replaced only the last reply")

        # 9. edit last user message (+ 409 on a non-last one)
        st, evs, _ = api.sse(f"/api/conversations/{a['id']}/edit",
                             {"message_id": stored[0]["id"], "text": "nope"})
        check(st == 409, f"edit of a non-last user message -> {st}")
        msgs_a = api.json("GET", f"/api/conversations/{a['id']}/messages")["messages"]
        last_user = [m for m in msgs_a if m["role"] == "user"][-1]
        st, evs, _ = api.sse(f"/api/conversations/{a['id']}/edit",
                             {"message_id": last_user["id"], "text": "Edited: tell me about mangos"})
        msgs_a2 = api.json("GET", f"/api/conversations/{a['id']}/messages")["messages"]
        check(st == 200 and msgs_a2[-2]["content"] == "Edited: tell me about mangos"
              and len(msgs_a2) == len(msgs_a) and last_user["id"] not in [m["id"] for m in msgs_a2],
              "edit reran from the last user message")

        # 10. attachments: text + image on one turn, placeholder afterwards
        d = api.json("POST", "/api/conversations", {}, expect=201)
        st, txt = api.upload(d["id"], "notes.md", b"# Notes\nThe magic number is 4242.\n", "text/markdown")
        st2, img = api.upload(d["id"], "red.png", tiny_png())
        check(st == 201 and txt["kind"] == "text" and st2 == 201 and img["kind"] == "image",
              f"uploads -> {st} {txt and txt.get('kind')} / {st2} {img and img.get('kind')}")
        st3, bad = api.upload(d["id"], "fake.png", b"just text pretending")
        check(st3 == 422, f"a .png name with text content is rejected ({st3})")
        st, evs, _ = api.sse(f"/api/conversations/{d['id']}/chat",
                             {"text": "what is in these?", "attachments": [txt["id"], img["id"]]})
        user_msg = llm.turns[-1]["messages"][-1]
        parts = user_msg["content"] if isinstance(user_msg["content"], list) else []
        check(any(p.get("type") == "image_url" and p["image_url"]["url"].startswith("data:image/png;base64,")
                  for p in parts) and "4242" in message_text(user_msg)
              and '<attachment name="notes.md">' in message_text(user_msg),
              "image_url part + inlined text attachment on THAT turn")
        api.sse(f"/api/conversations/{d['id']}/chat", {"text": "and now?"})
        nxt = llm.turns[-1]["messages"]
        flat = json.dumps(nxt)
        check("[attached: red.png]" in flat and "image_url" not in flat
              and "[attached: notes.md]" in flat, "next turn: placeholders only, no image bytes")
        st, h, body = api.req("GET", f"/api/conversations/{d['id']}/attachments/{img['id']}")
        check(st == 200 and body == tiny_png() and h.get("content-type", h.get("Content-Type", "")).startswith("image/png"),
              "attachment GET serves the image")
        st, _h, _b = api.req("GET", f"/api/conversations/{d['id']}/attachments/..%2F..%2Fhub.db")
        check(st == 404, f"hostile attachment id -> {st}")
        # 10b. WC4 documents: xlsx + docx -> kind document, text in THAT turn
        xlsx, docx = tiny_xlsx(), tiny_docx()
        st, xa = api.upload(d["id"], "fruit.xlsx", xlsx)
        st2, da = api.upload(d["id"], "memo.docx", docx)
        check(st == 201 and xa["kind"] == "document" and xa.get("chars", 0) > 0
              and st2 == 201 and da["kind"] == "document" and da.get("chars", 0) > 0,
              f"document uploads -> {st} {xa} / {st2} {da}")
        check((hub.data / "attachments" / d["id"] / (xa["id"] + ".txt")).is_file(),
              "document text sidecar written")
        st, evs, _ = api.sse(f"/api/conversations/{d['id']}/chat",
                             {"text": "summarise these", "attachments": [xa["id"], da["id"]]})
        utext = message_text(llm.turns[-1]["messages"][-1])
        check(st == 200 and '<attachment name="fruit.xlsx" type="xlsx">' in utext
              and "## Sheet: Fruit" in utext and "| Mango | 4242 |" in utext
              and "# Probe memo" in utext and "papaya" in utext,
              "xlsx table + docx text inlined in that turn's prompt")
        st, h, body = api.req("GET", f"/api/conversations/{d['id']}/attachments/{xa['id']}")
        ctype = h.get("content-type", h.get("Content-Type", ""))
        check(st == 200 and body == xlsx and ctype == xa["mime"],
              f"document GET serves the original ({st}, {ctype})")
        st, h, body = api.req("GET", f"/api/conversations/{d['id']}/attachments/{da['id']}?as=text")
        check(st == 200 and body.decode().startswith("# Probe memo"), f"?as=text -> {st}")
        st, bad = api.upload(d["id"], "fake.xlsx", docx)
        check(st == 422, f"a .xlsx name with Word content is rejected ({st})")
        # images off -> 422 before the LLM
        llm.set_images(False)
        api.json("PUT", "/api/settings", {"llm": {"temperature": 0.7}})   # invalidates the caps cache
        caps = api.json("GET", "/api/conversations/capabilities")
        st, img2 = api.upload(d["id"], "red2.png", tiny_png((0, 0, 255)))
        n_turns = len(llm.turns)
        st, evs, _ = api.sse(f"/api/conversations/{d['id']}/chat",
                             {"text": "and this one?", "attachments": [img2["id"]]})
        check(caps["images"] is False and st == 422 and len(llm.turns) == n_turns,
              f"image turn with images=false -> {st} before the LLM")
        llm.set_images(True)

        # 11. search + export
        res = api.json("GET", "/api/conversations/search?q=" + urllib.request.quote("mangos"))["results"]
        check(any(r["conversation_id"] == a["id"] and r["message_id"] for r in res),
              f"search hit for 'mangos' ({len(res)} results)")
        res = api.json("GET", "/api/conversations/search?q=" + urllib.request.quote('c++ "foo'))
        check(isinstance(res.get("results"), list), "search with punctuation does not raise")
        st, h, md = api.req("GET", f"/api/conversations/{a['id']}/export.md")
        disp = h.get("content-disposition") or h.get("Content-Disposition") or ""
        check(st == 200 and md.decode().startswith(f"# {a_title}") and "### You" in md.decode()
              and 'filename="' in disp and disp.endswith('.md"'), "export.md")
        # delete a chat removes its attachment files
        api.req("DELETE", f"/api/conversations/{d['id']}")
        check(not (hub.data / "attachments" / d["id"]).exists(), "deleting a chat removes its attachments")
    finally:
        hub.stop()
        llm.close()
    return failures


def serve_forever():
    """--serve: a scratch hub + fake LLM for tests/webchat/capture.py --hub-url."""
    llm = FakeLLM()
    hub = ScratchHub(llm.base_url)
    # SIGTERM (process managers) cleans up like Ctrl-C: hub killed, data removed
    def _term(*_):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)   # one cleanup only
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, _term)
    try:
        hub.wait_ready()
        print(json.dumps({"hub_url": hub.chat, "key": KEY, "main": hub.base,
                          "llm": llm.base_url, "data": str(hub.data)}), flush=True)
        while hub.proc.poll() is None:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        hub.stop()
        llm.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--serve", action="store_true", help="run hub + fake LLM until killed")
    args = ap.parse_args()
    if args.serve:
        serve_forever()
        return 0
    failures = run_probe()
    print(f"[probe] {'FAILED: ' + '; '.join(failures) if failures else 'all checks passed'}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
