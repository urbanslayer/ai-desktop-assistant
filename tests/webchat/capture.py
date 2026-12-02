#!/usr/bin/env python3
"""Headless DOM capture of the web chat page against tests/webchat/fake_hub.py.

Drives Chromium over CDP (--remote-debugging-pipe, stdlib only) and saves PNGs
(Page.captureScreenshot) into OUTDIR (default $TMPDIR/wc2_shots):

  a_dark.png        sidebar (Main chats + 3 chats) + a streamed markdown reply
                    with a fenced code block and a tool chip, dark theme
  b_light.png       the same chat, light theme
  c_narrow.png      420 px wide, drawer open;  c_narrow_closed.png drawer shut
  d_xss.png         XSS probe reply (<img onerror>, javascript: links, <script>, <svg onload>)
  e_login.png       login form (no key stored)
  f_stopped.png     a reply stopped with the Stop button

Asserts along the way (exit 1 on any failure): no JS dialog fired, no
on*-attribute / javascript: href / script in rendered messages, links have
target=_blank rel="noopener noreferrer", streaming used >= 3 deltas, prewarm
fired on composer focus, speak POSTed /api/tts with the chat persona, export
downloaded a .md file, a desktop turn injected into the open Main chat
appeared live (events long-poll + messages?after=), no uncaught page errors.

Heavy job (owner rule): run ONE at a time and silent:
    flock "$TMPDIR/riko-heavy.lock" uv run python tests/webchat/capture.py

Real-hub mode (WC3): point the page at a REAL hub's chat port instead of
the fake (e.g. the scratch hub of `scripts/webchat_cross_system_probe.py
--serve`, whose fake LLM replies with a fenced code block):

    uv run python tests/webchat/capture.py OUTDIR --hub-url http://127.0.0.1:PORT --key KEY

It seeds three chats through the API, then checks + shoots (r_*.png): the
sidebar (Main + 3 chats), a streamed markdown reply with a code block (dark
and light), search -> jump, export download, regenerate, edit-last, an
image attachment thumbnail. Never targets ports 8002/8005/8766.
"""
from __future__ import annotations

import base64
import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fake_hub  # noqa: E402

FORBIDDEN_PORTS = {8002, 8005, 8766}


def find_chromium() -> str:
    for name in ("chromium", "chromium-browser", "google-chrome-stable"):
        p = shutil.which(name)
        if p:
            return p
    sys.exit("no chromium binary found (chromium / chromium-browser / google-chrome-stable)")


def free_port() -> int:
    while True:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        if port not in FORBIDDEN_PORTS:
            return port


class CDP:
    """Minimal CDP client over Chromium's --remote-debugging-pipe (fd 3 in, fd 4 out)."""

    def __init__(self, binary: str, profile: str):
        cmd_r, self._cmd_w = os.pipe()
        self._res_r, res_w = os.pipe()

        def child_fds():
            a = fcntl.fcntl(cmd_r, fcntl.F_DUPFD, 100)
            b = fcntl.fcntl(res_w, fcntl.F_DUPFD, 100)
            os.dup2(a, 3)
            os.dup2(b, 4)

        args = [binary, "--headless=new", "--mute-audio", "--remote-debugging-pipe",
                f"--user-data-dir={profile}", "--no-first-run", "--no-default-browser-check",
                "--disable-extensions", "--disable-sync", "--disable-background-networking",
                "--autoplay-policy=no-user-gesture-required", "--hide-scrollbars",
                "--no-proxy-server", "about:blank"]
        env = dict(os.environ, PULSE_SERVER="/nonexistent")
        self.proc = subprocess.Popen(args, preexec_fn=child_fds, close_fds=False, start_new_session=True,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        os.close(cmd_r)
        os.close(res_w)
        self._id = 0
        self._lock = threading.Lock()
        self._waiters: dict[int, list] = {}
        self.events: list[dict] = []
        self._ev_cond = threading.Condition()
        self.session = None
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        buf = b""
        while True:
            try:
                chunk = os.read(self._res_r, 1 << 16)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b"\0" in buf:
                raw, buf = buf.split(b"\0", 1)
                msg = json.loads(raw)
                if "id" in msg and msg["id"] in self._waiters:
                    w = self._waiters[msg["id"]]
                    w.append(msg)
                    w[0].set()
                else:
                    with self._ev_cond:
                        self.events.append(msg)
                        self._ev_cond.notify_all()
                    if msg.get("method") == "Page.javascriptDialogOpening":
                        threading.Thread(target=self.send, args=("Page.handleJavaScriptDialog",),
                                         kwargs={"accept": False}, daemon=True).start()

    def send(self, method, browser=False, timeout=30, **params):
        with self._lock:
            self._id += 1
            mid = self._id
        ev = threading.Event()
        self._waiters[mid] = [ev]
        msg = {"id": mid, "method": method, "params": params}
        if self.session and not browser:
            msg["sessionId"] = self.session
        os.write(self._cmd_w, json.dumps(msg).encode() + b"\0")
        if not ev.wait(timeout):
            raise TimeoutError(method)
        res = self._waiters.pop(mid)[1]
        if "error" in res:
            raise RuntimeError(f"{method}: {res['error']}")
        return res.get("result", {})

    def attach(self):
        t = self.send("Target.createTarget", browser=True, url="about:blank")
        self.session = self.send("Target.attachToTarget", browser=True, targetId=t["targetId"], flatten=True)["sessionId"]

    def eval(self, expr, timeout=30):
        r = self.send("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True, timeout=timeout)
        if r.get("exceptionDetails"):
            raise RuntimeError(f"eval failed: {expr[:80]}: {r['exceptionDetails'].get('text')} "
                               f"{r['exceptionDetails'].get('exception', {}).get('description', '')}")
        return r.get("result", {}).get("value")

    def wait_for(self, expr, timeout=15, what=""):
        end = time.time() + timeout
        while time.time() < end:
            try:
                if self.eval(expr):
                    return True
            except RuntimeError:
                pass
            time.sleep(0.1)
        raise TimeoutError(f"timed out waiting for {what or expr}")

    def close(self):
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)
            self.proc.wait(5)
        except Exception:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except Exception:
                pass
        for fd in (self._cmd_w, self._res_r):
            try:
                os.close(fd)
            except OSError:
                pass


def _api(base: str, key: str, method: str, path: str, body=None):
    import urllib.request
    req = urllib.request.Request(base.rstrip("/") + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + key,
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = r.read()
    if r.headers.get("Content-Type", "").startswith("text/event-stream"):
        return data.decode()
    return json.loads(data) if data else None


def main_real(outdir: Path, hub_url: str, key: str) -> int:
    """--hub-url mode: the page against a REAL hub API (see module doc)."""
    from urllib.parse import urlparse
    port = urlparse(hub_url).port
    if port in FORBIDDEN_PORTS:
        sys.exit(f"refusing to drive the owner's live port {port}")
    base = hub_url.rstrip("/") + "/"
    outdir.mkdir(parents=True, exist_ok=True)
    scratch = os.environ.get("TMPDIR") or tempfile.gettempdir()
    profile = tempfile.mkdtemp(prefix="wc3-chrome-", dir=scratch)
    dl_dir = tempfile.mkdtemp(prefix="wc3-dl-", dir=scratch)
    failures: list[str] = []

    def check(cond, msg):
        print(("  ok   " if cond else "  FAIL ") + msg, flush=True)
        if not cond:
            failures.append(msg)

    # seed: three chats with one turn each (titles via the owner rename so
    # the sidebar is readable; one pinned, one temporary)
    seeded = []
    for title, text, extra in [("Tidal setup", "How do I link TIDAL to the hub?", {"pinned": True}),
                               ("Regex help", "A regex for ISO dates please", {}),
                               ("", "Temporary scratch question", {"temporary": True})]:
        conv = _api(base, key, "POST", "/api/conversations",
                    {"temporary": True} if extra.get("temporary") else {})
        _api(base, key, "POST", f"/api/conversations/{conv['id']}/chat", {"text": text})
        patch = {k: v for k, v in extra.items() if k == "pinned"}
        if title:
            patch["title"] = title
        if patch:
            _api(base, key, "PATCH", f"/api/conversations/{conv['id']}", patch)
        seeded.append(conv["id"])
    print(f"[capture] real hub {base} seeded {seeded}  out {outdir}", flush=True)

    cdp = CDP(find_chromium(), profile)
    try:
        cdp.attach()
        cdp.send("Page.enable")
        cdp.send("Runtime.enable")
        cdp.send("Log.enable")
        cdp.send("Browser.setDownloadBehavior", browser=True, behavior="allow", downloadPath=dl_dir)
        cdp.send("Emulation.setDeviceMetricsOverride", width=1280, height=800, deviceScaleFactor=1, mobile=False)

        def shot(name):
            time.sleep(0.4)
            data = cdp.send("Page.captureScreenshot", format="png")["data"]
            p = outdir / name
            p.write_bytes(base64.b64decode(data))
            print(f"[capture] {p}", flush=True)

        def load(theme="dark", chat=""):
            cdp.send("Page.navigate", url=base + (f"#c={chat}" if chat else ""))
            cdp.wait_for("document.readyState === 'complete'", what="page load")
            cdp.eval(f"localStorage.setItem('riko_webchat_theme', {json.dumps(theme)});"
                     f"localStorage.setItem('riko_webchat_key', {json.dumps(key)})")
            cdp.send("Page.reload", ignoreCache=True)
            cdp.wait_for("document.readyState === 'complete' && !!window.__webchat", what="app boot")

        def send_text(text):
            cdp.eval("document.getElementById('input').focus()")
            cdp.send("Input.insertText", text=text)
            for t in ("keyDown", "keyUp"):
                cdp.send("Input.dispatchKeyEvent", type=t, key="Enter", code="Enter",
                         windowsVirtualKeyCode=13, nativeVirtualKeyCode=13, **({"text": "\r"} if t == "keyDown" else {}))  # type: ignore[arg-type]

        def stream_done(timeout=60):
            cdp.wait_for("window.__webchat.state.stream === null && !document.querySelector('.msg.streaming')",
                         timeout, "stream to finish")

        load("dark")
        cdp.wait_for("document.querySelectorAll('.chat-row').length >= 4", what="sidebar")
        cdp.events.clear()   # the keyless first navigation's 401 is expected
        labels = cdp.eval("[...document.querySelectorAll('.group-label')].map(n => n.textContent)")
        check(labels[:1] == ["Main chats"] and "Pinned" in labels, f"sidebar groups {labels}")
        n_main = cdp.eval("document.querySelectorAll('.chat-row.is-main').length")
        n_rows = cdp.eval("document.querySelectorAll('.chat-row').length")
        check(n_main >= 1 and n_rows - n_main >= 3, f"sidebar: {n_main} Main + {n_rows - n_main} chats")
        check(cdp.eval("!!document.querySelector('.chat-row .clock')"), "temporary chat clock badge")
        # streamed reply in the Regex chat
        cdp.eval(f"location.hash = '#c={seeded[1]}'")
        cdp.wait_for(f"window.__webchat.state.current && window.__webchat.state.current.id === '{seeded[1]}'", what="open chat")
        cdp.send("Network.enable")
        send_text("Show me a Python helper for grouping rows by day")
        cdp.wait_for("!!document.querySelector('.msg.streaming')", 10, "streaming bubble")
        stream_done()
        chunks = sum(1 for e in cdp.events if e.get("method") == "Network.dataReceived")
        check(chunks >= 3, f"stream arrived in {chunks} network chunks (>= 3)")
        check(cdp.eval("!!document.querySelector('.msg.assistant:last-child .code-block .hljs')"),
              "streamed reply renders a highlighted code block")
        stored = _api(base, key, "GET", f"/api/conversations/{seeded[1]}/messages")["messages"]
        shown = cdp.eval("document.querySelector('.msg.assistant:last-child .prose').textContent")
        check("group_by_day" in shown and stored[-1]["role"] == "assistant", "page shows the stored reply")
        cdp.eval("document.getElementById('messages').scrollTop = 1e6")
        shot("r_dark_stream.png")
        # regenerate
        before_ids = [m["id"] for m in stored]
        cdp.eval("document.querySelector('.msg.assistant:last-child .act[title=Regenerate]').click()")
        cdp.wait_for("!!document.querySelector('.msg.streaming')", 10, "regenerate stream")
        stream_done()
        after = _api(base, key, "GET", f"/api/conversations/{seeded[1]}/messages")["messages"]
        check(len(after) == len(before_ids) and after[-1]["id"] != before_ids[-1]
              and after[-2]["id"] == before_ids[-2], "regenerate replaced the last reply (real API)")
        # edit last
        cdp.eval("[...document.querySelectorAll('.msg.user .act[title=Edit]')].pop().click()")
        cdp.wait_for("!!document.querySelector('.msg.user.editing textarea')", 5, "edit box")
        cdp.eval("{ const t = document.querySelector('.msg.user.editing textarea'); t.value = 'Edited: grouping by week instead';"
                 "document.querySelector('.msg.user.editing .primary').click() }")
        cdp.wait_for("!!document.querySelector('.msg.streaming')", 10, "edit stream")
        stream_done()
        after2 = _api(base, key, "GET", f"/api/conversations/{seeded[1]}/messages")["messages"]
        check(after2[-2]["content"] == "Edited: grouping by week instead", "edit reran from the last user message (real API)")
        # light theme of the same chat
        load("light", chat=seeded[1])
        cdp.wait_for("!!document.querySelector('.msg.assistant .code-block')", 10, "history reload")
        cdp.eval("document.getElementById('messages').scrollTop = 1e6")
        shot("r_light.png")
        load("dark", chat=seeded[1])
        cdp.wait_for("!!document.querySelector('.msg.assistant .code-block')", 10, "history reload")
        # search -> jump to the Tidal chat
        cdp.eval("{ const s = document.getElementById('search'); s.value = 'TIDAL'; s.dispatchEvent(new Event('input')) }")
        cdp.wait_for("!!document.querySelector('.search-hit')", 8, "search results")
        hits = cdp.eval("[...document.querySelectorAll('.search-hit')].map(n => n.textContent)")
        check(any("Tidal setup" in h for h in hits), f"search hits {hits[:3]}")
        shot("r_search.png")
        cdp.eval("([...document.querySelectorAll('.search-hit')].find(n => n.textContent.includes('Tidal setup'))"
                 " || document.querySelector('.search-hit')).click()")
        cdp.wait_for(f"window.__webchat.state.current && window.__webchat.state.current.id === '{seeded[0]}'", 8, "search jump")
        check(True, "search hit opened the chat")
        cdp.eval("{ const s = document.getElementById('search'); s.value = ''; s.dispatchEvent(new Event('input')) }")
        # export
        cdp.eval("document.getElementById('export-btn').click()")
        end = time.time() + 8
        while time.time() < end and not any(f.endswith(".md") for f in os.listdir(dl_dir)):
            time.sleep(0.1)
        mds = [f for f in os.listdir(dl_dir) if f.endswith(".md")]
        check(bool(mds), f"export downloaded {mds}")
        if mds:
            body = Path(dl_dir, mds[0]).read_text()
            check(body.startswith("# Tidal setup") and "### You" in body, "exported markdown content")
        # image attachment (capabilities say images: true on the probe fake)
        import struct
        import zlib
        raw = b"".join(b"\x00" + bytes((220, 30, 30)) * 32 for _ in range(32))

        def chunk(t, d):
            return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
        png = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 32, 8, 2, 0, 0, 0))
               + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
        img_path = os.path.join(dl_dir, "red.png")
        Path(img_path).write_bytes(png)
        cdp.eval("document.getElementById('new-chat').click()")
        doc = cdp.send("DOM.getDocument")
        node = cdp.send("DOM.querySelector", nodeId=doc["root"]["nodeId"], selector="#file")
        cdp.send("DOM.setFileInputFiles", files=[img_path], nodeId=node["nodeId"])
        cdp.wait_for("document.querySelectorAll('#pending .pend').length === 1", 10, "pending image")
        send_text("What colour is this square?")
        stream_done()
        cdp.wait_for("!!document.querySelector('.msg.user .att-thumb[src^=\"blob:\"]')", 8, "image thumbnail via blob URL")
        check(True, "image attachment thumbnail loaded through the real attachment GET")
        shot("r_attach.png")
        load("dark")
        cdp.wait_for("document.querySelectorAll('.chat-row').length >= 5", what="sidebar")
        shot("r_sidebar.png")
        errors = [e for e in cdp.events if e.get("method") == "Runtime.exceptionThrown"]
        log_errs = [e["params"]["entry"] for e in cdp.events
                    if e.get("method") == "Log.entryAdded" and e["params"]["entry"].get("level") == "error"]
        check(not errors, f"no uncaught page errors {[e['params']['exceptionDetails'].get('text') for e in errors]}")
        check(not log_errs, f"no console/network errors {[(x.get('text'), x.get('url')) for x in log_errs]}")
    except Exception as e:  # noqa: BLE001
        failures.append(f"exception: {e!r}")
        print(f"[capture] ERROR {e!r}", flush=True)
    finally:
        cdp.close()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
    print(f"[capture] {'FAILED: ' + '; '.join(failures) if failures else 'all checks passed'}", flush=True)
    return 1 if failures else 0


def main() -> int:
    import argparse
    ap = argparse.ArgumentParser(description="headless capture of the web chat page")
    ap.add_argument("outdir", nargs="?", default=os.path.join(os.environ.get("TMPDIR", "/tmp"), "wc2_shots"))
    ap.add_argument("--hub-url", default="", help="a REAL hub chat-port URL instead of the fake hub")
    ap.add_argument("--key", default="", help="hub key for --hub-url")
    args = ap.parse_args()
    if args.hub_url:
        return main_real(Path(args.outdir), args.hub_url, args.key)
    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)
    scratch = os.environ.get("TMPDIR") or tempfile.gettempdir()
    profile = tempfile.mkdtemp(prefix="wc2-chrome-", dir=scratch)
    dl_dir = tempfile.mkdtemp(prefix="wc2-dl-", dir=scratch)
    port = free_port()
    srv = fake_hub.serve(port, "test")
    base = f"http://127.0.0.1:{port}/"
    print(f"[capture] fake hub {base}  out {outdir}", flush=True)
    failures: list[str] = []

    def check(cond, msg):
        print(("  ok   " if cond else "  FAIL ") + msg, flush=True)
        if not cond:
            failures.append(msg)

    cdp = CDP(find_chromium(), profile)
    try:
        cdp.attach()
        cdp.send("Page.enable")
        cdp.send("Runtime.enable")
        cdp.send("Log.enable")
        cdp.send("Browser.setDownloadBehavior", browser=True, behavior="allow", downloadPath=dl_dir)

        def viewport(w, h, mobile=False):
            cdp.send("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=1, mobile=mobile)

        def shot(name):
            time.sleep(0.35)
            data = cdp.send("Page.captureScreenshot", format="png")["data"]
            p = outdir / name
            p.write_bytes(base64.b64decode(data))
            print(f"[capture] {p}", flush=True)

        def load(theme="dark", key="test", chat=""):
            cdp.send("Page.navigate", url=base + (f"#c={chat}" if chat else ""))
            cdp.wait_for("document.readyState === 'complete'", what="page load")
            cdp.eval(f"localStorage.setItem('riko_webchat_theme', {json.dumps(theme)});"
                     + (f"localStorage.setItem('riko_webchat_key', {json.dumps(key)})" if key
                        else "localStorage.removeItem('riko_webchat_key')"))
            cdp.send("Page.reload", ignoreCache=True)
            cdp.wait_for("document.readyState === 'complete' && !!window.__webchat", what="app boot")

        def send_text(text):
            cdp.eval("document.getElementById('input').focus()")
            cdp.send("Input.insertText", text=text)
            for t in ("keyDown", "keyUp"):
                cdp.send("Input.dispatchKeyEvent", type=t, key="Enter", code="Enter",
                         windowsVirtualKeyCode=13, nativeVirtualKeyCode=13, **({"text": "\r"} if t == "keyDown" else {}))  # type: ignore[arg-type]

        def stream_done(timeout=20):
            cdp.wait_for("window.__webchat.state.stream === null && !document.querySelector('.msg.streaming')",
                         timeout, "stream to finish")

        def delta_count():
            return sum(1 for e in cdp.events if e.get("method") == "Network.dataReceived")

        # (e) login form when no key is stored
        viewport(1280, 800)
        load(theme="dark", key="")
        cdp.wait_for("!document.getElementById('login').hidden", what="login form")
        shot("e_login.png")
        # log in through the form
        cdp.eval("document.getElementById('login-key').value = 'test';"
                 "document.getElementById('login-form').requestSubmit()")
        cdp.wait_for("document.getElementById('login').hidden && document.querySelectorAll('.chat-row').length >= 5",
                     what="login + sidebar")
        check(cdp.eval("localStorage.getItem('riko_webchat_key')") == "test", "login stored the key under riko_webchat_key")
        cdp.events.clear()   # the keyless probe's 401s above are expected

        # (a) dark: sidebar + streamed markdown reply with a code block
        load(theme="dark")
        cdp.wait_for("document.querySelectorAll('.chat-row').length >= 5", what="sidebar")
        labels = cdp.eval("[...document.querySelectorAll('.group-label')].map(n => n.textContent)")
        check(labels[:1] == ["Main chats"] and "Pinned" in labels and "Today" in labels, f"sidebar groups {labels}")
        check(cdp.eval("document.querySelectorAll('.chat-row.is-main').length") == 2, "two Main chats listed")
        check(cdp.eval("!!document.querySelector('.chat-row .clock')"), "temporary chat shows a clock badge")
        cdp.eval("location.hash = '#c=c_tidal0000001'")
        cdp.wait_for("window.__webchat.state.current && window.__webchat.state.current.id === 'c_tidal0000001'", what="open chat")
        cdp.send("Network.enable")
        pre_prewarm = len(fake_hub.HUB.prewarms)
        send_text("Show me a Python helper for grouping chats by day")
        cdp.wait_for("!!document.querySelector('.msg.streaming')", 5, "streaming bubble")
        cdp.wait_for("!!document.querySelector('.msg.streaming .chip')", 8, "live tool chip")
        stream_done()
        check(delta_count() >= 3, f"stream arrived in {delta_count()} network chunks (>= 3)")
        check(len(fake_hub.HUB.prewarms) == pre_prewarm + 1 and
              fake_hub.HUB.prewarms[-1].get("conversation_id") == "c_tidal0000001", "prewarm on composer focus with conversation_id")
        check(cdp.eval("!!document.querySelector('.msg.assistant:last-child .code-block .hljs')"), "code block highlighted")
        check(cdp.eval("!!document.querySelector('.msg.assistant:last-child .copy-code')"), "copy-code button present")
        check(cdp.eval("document.querySelector('.msg.assistant:last-child .prose a').rel") == "noopener noreferrer"
              and cdp.eval("document.querySelector('.msg.assistant:last-child .prose a').target") == "_blank",
              "links get target=_blank rel=noopener noreferrer")
        check(cdp.eval("!!document.querySelector('.msg.assistant:last-child .act[title=Regenerate]')"), "regenerate on last reply")
        check(cdp.eval("!!document.querySelector('.msg.user .act[title=Edit]')"), "edit on last user message")
        cdp.eval("document.getElementById('input').blur(); document.getElementById('messages').scrollTop = 1e6")
        shot("a_dark.png")

        # speak: POST /api/tts with the chat persona
        n_tts = len(fake_hub.HUB.tts_calls)
        cdp.eval("document.querySelector('.msg.assistant:last-child .act.speak').click()")
        time.sleep(0.8)
        check(len(fake_hub.HUB.tts_calls) == n_tts + 1 and fake_hub.HUB.tts_calls[-1].get("persona") == "riko"
              and "```" not in fake_hub.HUB.tts_calls[-1].get("text", ""), "speak posts /api/tts {text: speech, persona}")

        # export via fetch+blob with the auth header -> a downloaded .md
        cdp.eval("document.getElementById('export-btn').click()")
        end = time.time() + 5
        while time.time() < end and not any(f.endswith(".md") for f in os.listdir(dl_dir)):
            time.sleep(0.1)
        check(any(f.endswith(".md") for f in os.listdir(dl_dir)), f"export downloaded {os.listdir(dl_dir)}")

        # (g) attachments: an image + a text file via the file input, thumbnails via blob URLs
        import struct
        import zlib

        def png(w=48, h=32):
            raw = b"".join(b"\x00" + b"".join(bytes((x * 5 % 256, y * 7 % 256, 200)) for x in range(w))
                           for y in range(h))
            def chunk(t, d):
                return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))
            return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
                    + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
        img_path = os.path.join(dl_dir, "sketch.png")
        txt_path = os.path.join(dl_dir, "notes.md")
        Path(img_path).write_bytes(png())
        Path(txt_path).write_text("# notes\nhello\n")
        cdp.eval("document.getElementById('new-chat').click()")
        doc = cdp.send("DOM.getDocument")
        node = cdp.send("DOM.querySelector", nodeId=doc["root"]["nodeId"], selector="#file")
        cdp.send("DOM.setFileInputFiles", files=[img_path, txt_path], nodeId=node["nodeId"])
        cdp.wait_for("document.querySelectorAll('#pending .pend').length === 2", 8, "two pending attachments")
        send_text("What is in these files?")
        stream_done()
        cdp.wait_for("!!document.querySelector('.msg.user .att-thumb[src^=\"blob:\"]')", 5, "image thumbnail via blob URL")
        check(cdp.eval("!!document.querySelector('.msg.user .att-chip')"), "text attachment chip rendered")
        cdp.eval("document.getElementById('messages').scrollTop = 0")
        shot("g_attach.png")
        # regenerate + edit-last on this chat
        n_before = cdp.eval("document.querySelectorAll('.msg').length")
        cdp.eval("document.querySelector('.msg.assistant:last-child .act[title=Regenerate]').click()")
        cdp.wait_for("!!document.querySelector('.msg.streaming')", 5, "regenerate stream")
        stream_done()
        check(cdp.eval("document.querySelectorAll('.msg').length") == n_before, "regenerate replaced the last reply")
        cdp.eval("document.querySelector('.msg.user .act[title=Edit]').click()")
        cdp.wait_for("!!document.querySelector('.msg.user.editing textarea')", 5, "edit box")
        cdp.eval("{ const t = document.querySelector('.msg.user.editing textarea'); t.value = 'Edited question';"
                 "document.querySelector('.msg.user.editing .primary').click() }")
        stream_done()
        users = cdp.eval("[...document.querySelectorAll('.msg.user .bubble')].map(n => n.textContent.trim())")
        check(users == ["Edited question"], f"edit reran from the last user message: {users}")
        # search -> jump to the message
        cdp.eval("{ const s = document.getElementById('search'); s.value = 'ISO dates'; s.dispatchEvent(new Event('input')) }")
        cdp.wait_for("!!document.querySelector('.search-hit')", 5, "search results")
        cdp.eval("[...document.querySelectorAll('.search-hit')].find(n => n.textContent.includes('ISO')).click()")
        cdp.wait_for("window.__webchat.state.current && window.__webchat.state.current.id === 'c_regex0000001'", 5, "search jump")
        check(cdp.eval("!!document.querySelector('.msg.flash')"), "search hit opened the chat and flashed the message")
        cdp.eval("{ const s = document.getElementById('search'); s.value = ''; s.dispatchEvent(new Event('input')) }")
        # archived toggle
        cdp.eval("{ const a = document.getElementById('show-archived'); a.checked = true; a.dispatchEvent(new Event('change')) }")
        cdp.wait_for("[...document.querySelectorAll('.chat-title')].some(n => n.textContent === 'Old notes')", 5, "archived list")
        check(True, "archived toggle lists archived chats")
        fake_hub.HUB.images = False
        load(theme="dark")
        cdp.wait_for("document.getElementById('attach').title.includes(\"can't see images\")", 5, "image gating")
        check("image/png" not in cdp.eval("document.getElementById('file').accept"), "image attach disabled when capabilities.images is false")
        fake_hub.HUB.images = True

        # (b) light
        load(theme="light", chat="c_tidal0000001")
        cdp.wait_for("!!document.querySelector('.msg.assistant .code-block')", what="history reload")
        cdp.eval("document.getElementById('messages').scrollTop = 1e6")
        bg = cdp.eval("getComputedStyle(document.body).backgroundColor")
        check(bg == "rgb(255, 255, 255)", f"light theme background {bg}")
        shot("b_light.png")

        # (c) narrow 420 px with drawer
        viewport(420, 860, mobile=True)
        load(theme="dark", chat="c_tidal0000001")
        cdp.wait_for("!!document.querySelector('.msg.assistant .code-block')", what="narrow load")
        cdp.eval("document.getElementById('messages').scrollTop = 1e6")
        check(cdp.eval("getComputedStyle(document.getElementById('menu-btn')).display") != "none", "menu button shown < 800px")
        shot("c_narrow_closed.png")
        cdp.eval("document.getElementById('menu-btn').click()")
        cdp.wait_for("document.getElementById('app').classList.contains('drawer-open')", what="drawer")
        time.sleep(0.3)
        shot("c_narrow.png")
        viewport(1280, 800)

        # live update: a desktop turn lands in the open Main chat
        load(theme="dark")
        cdp.eval("location.hash = '#c=main-riko'")
        cdp.wait_for("window.__webchat.state.current && window.__webchat.state.current.id === 'main-riko'", what="main chat")
        time.sleep(0.6)  # events loop bootstrapped
        import urllib.request
        urllib.request.urlopen(urllib.request.Request(
            base + "api/_test/inject/main-riko", method="POST", data=b'{"reply":"Live from the desktop!"}',
            headers={"Authorization": "Bearer test", "Content-Type": "application/json"})).read()
        try:
            cdp.wait_for("[...document.querySelectorAll('.msg.assistant')].some(n => n.textContent.includes('Live from the desktop!'))",
                         8, "live desktop message")
            check(True, "desktop turn appeared live in the open Main chat")
        except TimeoutError:
            check(False, "desktop turn appeared live in the open Main chat")
        # persona picker in a Main chat opens the other Main
        cdp.eval("{ const s = document.getElementById('persona-pick'); s.value = 'asuka'; s.dispatchEvent(new Event('change')) }")
        cdp.wait_for("window.__webchat.state.current && window.__webchat.state.current.id === 'main-asuka'", 5, "main-asuka")
        check(True, "Main chat persona picker opened main-asuka")

        # (f) Stop button
        cdp.eval("document.getElementById('new-chat').click()")
        send_text("please be slow")
        cdp.wait_for("!!document.querySelector('.msg.streaming .prose')", 8, "slow stream started")
        time.sleep(0.6)
        check(cdp.eval("!document.getElementById('stop').hidden"), "Stop button visible while streaming")
        cdp.eval("document.getElementById('stop').click()")
        stream_done(10)
        cdp.wait_for("!!document.querySelector('.msg.assistant .stopped')", 5, "stopped badge")
        check(True, "stopped reply shows its marker")
        auto_title = cdp.eval("document.getElementById('title').value")
        check(auto_title.startswith("please be slow"), f"quick title from first message: {auto_title!r}")
        shot("f_stopped.png")

        # (d) XSS probe
        cdp.eval("document.getElementById('new-chat').click()")
        send_text("xss probe")
        stream_done()
        time.sleep(0.5)
        dialogs = [e for e in cdp.events if e.get("method") == "Page.javascriptDialogOpening"]
        check(not dialogs, f"no JS dialog fired ({len(dialogs)})")
        bad = cdp.eval("""(() => {
          const out = [];
          for (const n of document.querySelectorAll('#messages *')) {
            for (const a of n.attributes) if (/^on/i.test(a.name)) out.push(n.tagName + '[' + a.name + ']');
            if (n.tagName === 'SCRIPT' || n.tagName === 'IFRAME') out.push(n.tagName);
            const h = n.getAttribute('href') || '';
            if (/^\\s*javascript:/i.test(h)) out.push('href=' + h);
          }
          return out;
        })()""")
        check(bad == [], f"no on*-attributes / script / javascript: hrefs in messages: {bad}")
        check(cdp.eval("!!document.querySelector('#messages img') ? !document.querySelector('#messages img[onerror]') : true"),
              "probe <img> has no onerror attribute")
        title = cdp.eval("document.getElementById('title').value")
        check(title == "Python date grouping", f"auto title from done.title: {title!r}")
        shot("d_xss.png")

        errors = [e for e in cdp.events if e.get("method") == "Runtime.exceptionThrown"]
        log_errs = [e["params"]["entry"] for e in cdp.events
                    if e.get("method") == "Log.entryAdded" and e["params"]["entry"].get("level") == "error"]
        check(not errors, f"no uncaught page errors {[e['params']['exceptionDetails'].get('text') for e in errors]}")
        check(not log_errs, f"no console/network errors {[(x.get('text'), x.get('url')) for x in log_errs]}")
    except Exception as e:  # noqa: BLE001
        failures.append(f"exception: {e!r}")
        print(f"[capture] ERROR {e!r}", flush=True)
    finally:
        cdp.close()
        srv.shutdown()
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(dl_dir, ignore_errors=True)
    print(f"[capture] {'FAILED: ' + '; '.join(failures) if failures else 'all checks passed'}", flush=True)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
