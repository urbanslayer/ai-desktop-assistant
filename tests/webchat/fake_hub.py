#!/usr/bin/env python3
"""Fake Riko hub for developing / capturing the web chat page (WC2).

Stdlib only. Implements the docs/WEBCHAT.md conversation routes with canned
in-memory data and a REAL SSE stream, and serves hub/webchat/ like the hub's
chat listener (GET / -> index.html, /webchat/* -> files, no listing, no
traversal). It is NOT the hub: wire shapes follow the contract text only.

    uv run python tests/webchat/fake_hub.py --port 0 --key test

Special user texts: containing "xss" -> the reply is an XSS probe;
containing "slow" -> a long slow reply (for the Stop button).
"""
from __future__ import annotations

import argparse
import email.parser
import email.policy
import json
import mimetypes
import re
import secrets
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WEBCHAT = ROOT / "hub" / "webchat"

REPLY_MD = (
    "Here's a small **Python** helper that groups chats by day:\n\n"
    "```python\n"
    "from datetime import date\n\n"
    "def group(chats, today=None):\n"
    "    today = today or date.today()\n"
    "    out = {}\n"
    "    for c in chats:\n"
    "        days = (today - c.day).days\n"
    "        key = 'Today' if days == 0 else 'Older'\n"
    "        out.setdefault(key, []).append(c)\n"
    "    return out\n"
    "```\n\n"
    "- Works with any `date` objects\n"
    "- See the [docs](https://docs.python.org/3/library/datetime.html) for more.\n"
)
XSS_MD = (
    "Probe: <img src=x onerror=alert(1)> and <script>alert(3)</script> "
    "plus a [bad link](javascript:alert(2)) and <a href=\"javascript:alert(4)\">raw</a> "
    "and <svg onload=alert(5)></svg>.\n"
)
WAV = (b"RIFF" + (36 + 1600).to_bytes(4, "little") + b"WAVEfmt " + (16).to_bytes(4, "little")
       + (1).to_bytes(2, "little") + (1).to_bytes(2, "little") + (8000).to_bytes(4, "little")
       + (16000).to_bytes(4, "little") + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
       + b"data" + (1600).to_bytes(4, "little") + b"\x00" * 1600)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Hub:
    def __init__(self):
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.events: list[dict] = []
        self.seq = 0
        self.next_id = 1
        self.personas = [
            {"id": "riko", "name": "Riko", "has_avatar": True, "avatar_version": 2},
            {"id": "asuka", "name": "Asuka", "has_avatar": False, "avatar_version": 0},
        ]
        self.convs: dict[str, dict] = {}
        self.msgs: list[dict] = []
        self.atts: dict[tuple, dict] = {}
        self.prewarms: list[dict] = []
        self.tts_calls: list[dict] = []
        self.images = True
        self._seed()

    # ── data ──
    def _conv(self, cid, persona, kind, title, when, **kw):
        c = {"id": cid, "persona": persona, "kind": kind, "title": title,
             "title_source": "owner" if title else "", "temporary": False, "archived": False,
             "pinned": False, "created_at": iso(when), "updated_at": iso(when),
             "last_message_at": iso(when)}
        c.update(kw)
        self.convs[cid] = c
        return c

    def _msg(self, cid, role, content, when=None, **kw):
        c = self.convs[cid]
        m = {"id": self.next_id, "persona": c["persona"], "role": role, "content": content,
             "source": "web", "emotion": "happy" if role == "assistant" else None, "actions": [],
             "tools_used": [], "memory_writes": [], "voice": False, "timer_id": None, "meta": {},
             "created_at": iso(when or datetime.now(timezone.utc)),
             "speech": re.sub(r"```.*?```|[*_`#\[\]()]", "", content, flags=re.S)[:400] if role == "assistant" else "",
             "conversation_id": cid, "attachments": []}
        m.update(kw)
        self.next_id += 1
        self.msgs.append(m)
        c["last_message_at"] = c["updated_at"] = m["created_at"]
        return m

    def _seed(self):
        now = datetime.now(timezone.utc)
        self._conv("main-riko", "riko", "main", "Riko", now - timedelta(hours=3))
        self._conv("main-asuka", "asuka", "main", "Asuka", now - timedelta(days=2))
        self._msg("main-riko", "user", "Good morning!", now - timedelta(hours=3), source="desktop", voice=True)
        self._msg("main-riko", "assistant", "Morning, senpai! Sleep well?", now - timedelta(hours=3), source="desktop")
        self._msg("main-asuka", "user", "Hey Asuka.", now - timedelta(days=2), source="android")
        self._msg("main-asuka", "assistant", "Hmph. What do you want?", now - timedelta(days=2), source="android")
        self._conv("c_tidal0000001", "riko", "chat", "TIDAL setup", now - timedelta(hours=1))
        self._msg("c_tidal0000001", "user", "How do I link TIDAL to the hub?", now - timedelta(hours=1))
        self._msg("c_tidal0000001", "assistant", "Open the **Settings** tab and paste your token.", now - timedelta(hours=1),
                  tools_used=[{"tool": "web_search", "label": "searching the web for “tidal api”", "args": {}}])
        self._conv("c_regex0000001", "asuka", "chat", "Regex for dates", now - timedelta(days=1, hours=2), pinned=True)
        self._msg("c_regex0000001", "user", "Regex for ISO dates?", now - timedelta(days=1, hours=2))
        self._msg("c_regex0000001", "assistant", "Use `\\d{4}-\\d{2}-\\d{2}`.", now - timedelta(days=1, hours=2))
        self._conv("c_trip00000001", "riko", "chat", "Weekend trip ideas", now - timedelta(days=4), temporary=True)
        self._msg("c_trip00000001", "user", "Ideas for a weekend trip?", now - timedelta(days=4))
        self._msg("c_trip00000001", "assistant", "The coast, a castle town, or a hiking loop.", now - timedelta(days=4))
        self._conv("c_old00000001", "riko", "chat", "Old notes", now - timedelta(days=60), archived=True)
        self._msg("c_old00000001", "user", "remember the old notes", now - timedelta(days=60))

    def publish(self, ev):
        with self.cond:
            self.seq += 1
            ev = {"seq": self.seq, "time": iso(datetime.now(timezone.utc)), **ev}
            self.events.append(ev)
            self.events = self.events[-500:]
            self.cond.notify_all()

    def conv_out(self, c):
        rows = [m for m in self.msgs if m["conversation_id"] == c["id"]]
        return {**c, "message_count": len(rows), "preview": rows[-1]["content"][:120] if rows else ""}


HUB = Hub()
KEY = "test"
STREAM_DELAY = 0.08


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FakeRikoHub/1"

    def log_message(self, fmt, *args):  # quiet
        pass

    # ── plumbing ──
    def _send(self, code, body: object = b"", ctype="application/json", headers=None):
        if isinstance(body, (dict, list)):
            data = json.dumps(body).encode()
        elif isinstance(body, str):
            data = body.encode()
        else:
            data = bytes(body)  # type: ignore[arg-type]
        self.send_response(code)
        if code != 204:
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if code != 204 and self.command != "HEAD":
            self.wfile.write(data)

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            return None

    def _authed(self):
        if not KEY:
            return True
        return self.headers.get("Authorization", "") == "Bearer " + KEY

    def _static(self, rel):
        base = WEBCHAT.resolve()
        target = (base / rel).resolve()
        if base not in target.parents or not target.is_file():
            return self._send(404, {"detail": "not found"})
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix in (".js", ".mjs"):
            ctype = "text/javascript"
        self._send(200, target.read_bytes(), ctype + ("; charset=utf-8" if ctype.startswith("text") else ""),
                   {"Cache-Control": "no-store"})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PATCH(self):
        self._route("PATCH")

    def do_DELETE(self):
        self._route("DELETE")

    def _route(self, method):
        u = urllib.parse.urlsplit(self.path)
        path, q = u.path, dict(urllib.parse.parse_qsl(u.query))
        if method == "GET" and path == "/":
            return self._static("index.html")
        if method == "GET" and path.startswith("/webchat/"):
            return self._static(urllib.parse.unquote(path[len("/webchat/"):]))
        if not path.startswith("/api/"):
            return self._send(404, {"detail": "not found"})
        if path == "/api/health":
            return self._send(200, {"ok": True, "version": "1", "chat_port": self.server.server_address[1]})
        if not self._authed():
            return self._send(401, {"detail": "invalid api key"})
        for m, pattern, fn in ROUTES:
            if m != method:
                continue
            mm = re.fullmatch(pattern, path)
            if mm:
                return fn(self, q, *[urllib.parse.unquote(g) for g in mm.groups()])
        return self._send(404 if method == "GET" else 405, {"detail": f"no route {method} {path}"})

    # ── routes ──
    def personas(self, q):
        self._send(200, HUB.personas)

    def state(self, q):
        self._send(200, {"version": HUB.seq, "active": HUB.personas[0], "personas":
                         [{"id": p["id"], "name": p["name"]} for p in HUB.personas],
                         "last_message_id": HUB.next_id - 1, "llm_model": "fake"})

    def events(self, q):
        after = int(q.get("after") or 0)
        wait = min(float(q.get("wait") or 25), 30)
        deadline = time.time() + wait
        with HUB.cond:
            while True:
                evs = [e for e in HUB.events if e["seq"] > after]
                left = deadline - time.time()
                if evs or left <= 0:
                    break
                HUB.cond.wait(left)
            self._send(200, {"events": evs, "last": HUB.seq})

    def list_convs(self, q):
        archived = q.get("archived", "0") == "1"
        with HUB.lock:
            rows = [HUB.conv_out(c) for c in HUB.convs.values()
                    if c["kind"] == "main" or bool(c["archived"]) == archived]
        rows.sort(key=lambda c: (not c["pinned"], c["last_message_at"] or ""), reverse=False)
        rows.sort(key=lambda c: c["last_message_at"] or "", reverse=True)
        rows.sort(key=lambda c: not c["pinned"])
        self._send(200, {"conversations": rows})

    def create_conv(self, q):
        b = self._json_body() or {}
        with HUB.lock:
            cid = "c_" + secrets.token_urlsafe(9)[:12].replace("-", "x")
            c = HUB._conv(cid, b.get("persona") or "riko", "chat", b.get("title") or "",
                          datetime.now(timezone.utc), temporary=bool(b.get("temporary")))
            c["last_message_at"] = None
            out = HUB.conv_out(c)
        HUB.publish({"type": "conversation_changed", "id": cid})
        self._send(201, out)

    def get_conv(self, q, cid):
        c = HUB.convs.get(cid)
        if not c:
            return self._send(404, {"detail": "unknown conversation"})
        self._send(200, HUB.conv_out(c))

    def patch_conv(self, q, cid):
        b = self._json_body()
        c = HUB.convs.get(cid)
        if not c:
            return self._send(404, {"detail": "unknown conversation"})
        if b is None:
            return self._send(422, {"detail": "bad json"})
        if "persona" in b and c["kind"] == "main":
            return self._send(409, {"detail": "a Main chat cannot switch persona"})
        with HUB.lock:
            for k in ("persona", "temporary", "archived", "pinned"):
                if k in b:
                    c[k] = b[k]
            if "title" in b:
                c["title"], c["title_source"] = str(b["title"]), "owner"
            c["updated_at"] = iso(datetime.now(timezone.utc))
        HUB.publish({"type": "conversation_changed", "id": cid})
        self._send(200, HUB.conv_out(c))

    def delete_conv(self, q, cid):
        c = HUB.convs.get(cid)
        if not c:
            return self._send(404, {"detail": "unknown conversation"})
        if c["kind"] == "main":
            return self._send(409, {"detail": "Main chats cannot be deleted"})
        with HUB.lock:
            del HUB.convs[cid]
            HUB.msgs = [m for m in HUB.msgs if m["conversation_id"] != cid]
        HUB.publish({"type": "conversation_changed", "id": cid})
        self._send(204)

    def messages(self, q, cid):
        c = HUB.convs.get(cid)
        if not c:
            return self._send(404, {"detail": "unknown conversation"})
        after, before = int(q.get("after") or 0), int(q.get("before") or 0)
        limit = min(int(q.get("limit") or 50), 500)
        rows = [m for m in HUB.msgs if m["conversation_id"] == cid]
        if after:
            rows = [m for m in rows if m["id"] > after][:limit]
        else:
            if before:
                rows = [m for m in rows if m["id"] < before]
            rows = rows[-limit:]
        self._send(200, {"messages": rows, "conversation": HUB.conv_out(c)})

    def delete_message(self, q, cid, mid):
        HUB.msgs = [m for m in HUB.msgs if not (m["conversation_id"] == cid and str(m["id"]) == mid)]
        self._send(204)

    def capabilities(self, q):
        self._send(200, {"images": HUB.images, "model": "fake-model"})

    def search(self, q):
        term = (q.get("q") or "").lower()
        res = []
        for c in HUB.convs.values():
            if term and term in (c["title"] or "").lower():
                res.append({"conversation_id": c["id"], "title": c["title"], "message_id": None,
                            "role": None, "snippet": "", "created_at": c["created_at"]})
        for m in HUB.msgs:
            if term and term in m["content"].lower():
                c = HUB.convs.get(m["conversation_id"])
                res.append({"conversation_id": m["conversation_id"], "title": c["title"] if c else "",
                            "message_id": m["id"], "role": m["role"], "snippet": m["content"][:80],
                            "created_at": m["created_at"]})
        self._send(200, {"results": res[: int(q.get("limit") or 20)]})

    def export(self, q, cid):
        c = HUB.convs.get(cid)
        if not c:
            return self._send(404, {"detail": "unknown conversation"})
        lines = [f"# {c['title'] or 'Chat'}", ""]
        for m in HUB.msgs:
            if m["conversation_id"] == cid:
                who = "You" if m["role"] == "user" else c["persona"].title()
                lines += [f"### {who} ({m['created_at']})", "", m["content"], ""]
        slug = re.sub(r"[^a-z0-9]+", "-", (c["title"] or "chat").lower()).strip("-") or "chat"
        self._send(200, "\n".join(lines), "text/markdown; charset=utf-8",
                   {"Content-Disposition": f'attachment; filename="{slug}.md"'})

    def upload(self, q, cid):
        if cid not in HUB.convs:
            return self._send(404, {"detail": "unknown conversation"})
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
            b"Content-Type: " + self.headers.get("Content-Type", "").encode() + b"\r\n\r\n" + raw)
        part = next((p for p in msg.iter_parts() if p.get_param("name", header="content-disposition") == "file"), None)
        if part is None:
            return self._send(422, {"detail": "missing file"})
        data = part.get_payload(decode=True) or b""
        name = part.get_filename() or "file"
        kind = "image" if data[:4] in (b"\x89PNG", b"GIF8") or data[:3] == b"\xff\xd8\xff" or data[8:12] == b"WEBP" else "text"
        if kind == "image" and not HUB.images:
            return self._send(422, {"detail": "the current model can't see images"})
        aid = "a_" + secrets.token_hex(6)
        mime = part.get_content_type()
        HUB.atts[(cid, aid)] = {"id": aid, "name": name, "kind": kind, "mime": mime, "size": len(data), "data": data}
        self._send(201, {"id": aid, "name": name, "kind": kind, "mime": mime, "size": len(data)})

    def get_att(self, q, cid, aid):
        a = HUB.atts.get((cid, aid))
        if not a:
            return self._send(404, {"detail": "unknown attachment"})
        hdr = {} if a["kind"] == "image" else {"Content-Disposition": f'attachment; filename="{a["name"]}"'}
        self._send(200, a["data"], a["mime"] if a["kind"] == "image" else "text/plain; charset=utf-8", hdr)

    def prewarm(self, q):
        HUB.prewarms.append(self._json_body() or {})
        self._send(200, {"ok": True, "warmed": True})

    def tts(self, q):
        b = self._json_body() or {}
        if not (b.get("text") or "").strip():
            return self._send(422, {"detail": "empty text"})
        HUB.tts_calls.append(b)
        self._send(200, WAV, "audio/wav")

    # ── SSE turns ──
    def chat(self, q, cid):
        b = self._json_body() or {}
        return self._turn(cid, text=(b.get("text") or "").strip(), att_ids=b.get("attachments") or [])

    def regenerate(self, q, cid):
        rows = [m for m in HUB.msgs if m["conversation_id"] == cid]
        if rows and rows[-1]["role"] == "assistant":
            HUB.msgs.remove(rows[-1])
        users = [m for m in HUB.msgs if m["conversation_id"] == cid and m["role"] == "user"]
        if not users:
            return self._send(409, {"detail": "nothing to regenerate"})
        return self._turn(cid, text=users[-1]["content"], reuse=users[-1])

    def edit(self, q, cid):
        b = self._json_body() or {}
        users = [m for m in HUB.msgs if m["conversation_id"] == cid and m["role"] == "user"]
        if not users or users[-1]["id"] != b.get("message_id"):
            return self._send(409, {"detail": "only the last user message can be edited"})
        cut = users[-1]["id"]
        HUB.msgs = [m for m in HUB.msgs if not (m["conversation_id"] == cid and m["id"] >= cut)]
        return self._turn(cid, text=(b.get("text") or "").strip(), att_ids=b.get("attachments") or [])

    def _sse(self, event, data):
        self.wfile.write(f"event: {event}\ndata: {json.dumps(data)}\n\n".encode())
        self.wfile.flush()

    def _turn(self, cid, text, att_ids=(), reuse=None):
        c = HUB.convs.get(cid)
        if not c:
            return self._send(404, {"detail": "unknown conversation"})
        if not text and not att_ids:
            return self._send(422, {"detail": "empty text"})
        with HUB.lock:
            atts = [{k: v for k, v in HUB.atts[(cid, a)].items() if k != "data"} for a in att_ids if (cid, a) in HUB.atts]
            user = reuse or HUB._msg(cid, "user", text, attachments=atts)
            if not c["title"]:
                c["title"], c["title_source"] = text[:48], ""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        low = text.lower()
        if "xss" in low:
            thinking, reply, tool = "", XSS_MD, None
        elif "slow" in low:
            thinking, reply, tool = "", "This is a long slow reply. " * 60, None
        else:
            thinking, reply, tool = "Let me check my notes first.", REPLY_MD, ("web_search", "searching the web for “python dates”")
        written = ""
        try:
            self.wfile.write(b": ping\n\n")
            self._sse("start", {"user_message_id": user["id"], "conversation_id": cid, "persona": c["persona"]})
            tools_used = []
            if tool:
                for piece in re.findall(r".{1,12}", thinking, flags=re.S):
                    self._sse("delta", {"text": piece})
                    time.sleep(STREAM_DELAY)
                self._sse("tool", {"name": tool[0], "label": tool[1], "status": "running"})
                time.sleep(STREAM_DELAY * 3)
                self._sse("tool", {"name": tool[0], "label": tool[1], "status": "done"})
                tools_used.append({"tool": tool[0], "label": tool[1], "args": {}})
            delay = 0.25 if "slow" in low else STREAM_DELAY
            for piece in re.findall(r".{1,40}", reply, flags=re.S):
                self._sse("delta", {"text": piece})
                written += piece
                time.sleep(delay)
            with HUB.lock:
                a = HUB._msg(cid, "assistant", reply, tools_used=tools_used)
                title = None
                if c["title_source"] == "" and not c["temporary"]:
                    c["title"], c["title_source"] = "Python date grouping", "auto"
                    title = c["title"]
            self._sse("done", {"reply": reply, "speech": a["speech"], "emotion": "happy",
                               "message_ids": [user["id"], a["id"]], "assistant_message_id": a["id"],
                               "tools_used": tools_used, **({"title": title} if title else {})})
            HUB.publish({"type": "turn_finished", "persona": c["persona"], "conversation_id": cid,
                         "source": "webchat", "message_id": a["id"]})
            HUB.publish({"type": "conversation_changed", "id": cid})
        except (BrokenPipeError, ConnectionResetError):
            with HUB.lock:
                HUB._msg(cid, "assistant", written + " …(stopped)")
            HUB.publish({"type": "conversation_changed", "id": cid})

    # ── test hooks (not hub routes) ──
    def inject(self, q, cid):
        """Simulate a desktop turn landing in a Main chat."""
        b = self._json_body() or {}
        with HUB.lock:
            HUB._msg(cid, "user", b.get("user", "hello from the desktop"), source="desktop")
            a = HUB._msg(cid, "assistant", b.get("reply", "Hi from your desktop!"), source="desktop")
        HUB.publish({"type": "turn_finished", "persona": HUB.convs[cid]["persona"], "message_id": a["id"]})
        self._send(200, {"ok": True})


P = r"([^/]+)"
ROUTES = [
    ("GET", r"/api/personas", Handler.personas),
    ("GET", r"/api/state", Handler.state),
    ("GET", r"/api/events", Handler.events),
    ("GET", r"/api/conversations", Handler.list_convs),
    ("POST", r"/api/conversations", Handler.create_conv),
    ("GET", r"/api/conversations/capabilities", Handler.capabilities),
    ("GET", r"/api/conversations/search", Handler.search),
    ("GET", rf"/api/conversations/{P}", Handler.get_conv),
    ("PATCH", rf"/api/conversations/{P}", Handler.patch_conv),
    ("DELETE", rf"/api/conversations/{P}", Handler.delete_conv),
    ("GET", rf"/api/conversations/{P}/messages", Handler.messages),
    ("DELETE", rf"/api/conversations/{P}/messages/{P}", Handler.delete_message),
    ("POST", rf"/api/conversations/{P}/chat", Handler.chat),
    ("POST", rf"/api/conversations/{P}/regenerate", Handler.regenerate),
    ("POST", rf"/api/conversations/{P}/edit", Handler.edit),
    ("POST", rf"/api/conversations/{P}/attachments", Handler.upload),
    ("GET", rf"/api/conversations/{P}/attachments/{P}", Handler.get_att),
    ("GET", rf"/api/conversations/{P}/export\.md", Handler.export),
    ("POST", r"/api/chat/prewarm", Handler.prewarm),
    ("POST", r"/api/tts", Handler.tts),
    ("POST", rf"/api/_test/inject/{P}", Handler.inject),
]


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        if isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            return  # a closed tab / aborted long-poll is normal
        super().handle_error(request, client_address)


def serve(port: int = 0, key: str = "test", host: str = "127.0.0.1") -> ThreadingHTTPServer:
    """Start the fake hub in a daemon thread; returns the server (server_address has the port)."""
    global KEY
    KEY = key
    srv = QuietServer((host, port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--key", default="test", help="hub key ('' = open hub)")
    a = ap.parse_args()
    srv = serve(a.port, a.key)
    print(f"fake hub on http://127.0.0.1:{srv.server_address[1]}/  (key {'set' if a.key else 'none'})", flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    main()
