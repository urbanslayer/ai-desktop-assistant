#!/usr/bin/env python3
"""Cross-system probe: streamed voice (docs/VOICE_STREAM.md VS2, item 7).

A REAL scratch hub subprocess (`uv run python -m hub.server`, scratch port
and data dir, TZ=Europe/London) whose TTS base URL points at a pace-faithful
fake Breeze running in this process: POST /v1/audio/speech answers a WAV
header with max-length fields after ~100 ms, then about 2 s of s16le mono
24 kHz audio per ~0.7 s, ~16 chars of text per spoken second (the measured
Breeze ratio: 253 chars -> 15.6 s). The LLM is a local fake streaming
OpenAI server (scripts/webchat_cross_system_probe.FakeLLM) answering each
turn with a fixed ~250-char reply, so the probe never talks to a real model
host; `--llm-base-url` swaps in a real one (key from the env file, only its
LENGTH is printed).

The desktop side is REAL: riko.hub_client + riko.session (Session._turn ->
hub chat -> _speak) + riko.viewer (play / play_stream, the /stream/<token>
route). Only the page is faked: a thread that polls /next?r=1, GETs each
clip and records when its FIRST AUDIO BYTE arrives, then reports /done.

Prints time-to-first-audio (ChatResult arrived at the desktop -> first byte
at the page) for the stream path vs the old blocking /audio path.

Run:   uv run python scripts/voice_stream_cross_system_probe.py [--env-file F]
Exit:  0 measured and the stream path beat the old path (and <= 1.0 s),
       1 a check failed, 3 the hub has no audio_stream_url (VS1 not merged).
Kills only the hub process group it started.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "scripts"))
SCRATCH = os.environ.get("TMPDIR") or tempfile.gettempdir()
for var, prefix in (("RIKO_APP_STATE_DIR", "vsp-state-"), ("RIKO_CONFIG_DIR", "vsp-conf-"),
                    ("RIKO_AVATAR_CACHE", "vsp-av-")):
    os.environ.setdefault(var, tempfile.mkdtemp(prefix=prefix, dir=SCRATCH))

import requests  # noqa: E402

KEY = "test"
RATE = 24000
CHARS_PER_S = 16.2           # Breeze: 253 spoken chars -> 15.6 s
FORBIDDEN_PORTS = {8002, 8766, 8080}

REPLIES = [
    ("Sure thing! I had a look and the weather for this afternoon looks mostly dry, "
     "with a light breeze from the west and a few clouds rolling in after four. "
     "If you head out for a walk, take a thin jacket just in case it turns chilly."),
    ("Of course! Your timer is set for twenty minutes, so I will let you know when "
     "the pasta should be ready. Meanwhile, the sauce can simmer gently on a low "
     "heat; give it a stir now and then so nothing sticks to the bottom of the pan."),
    ("Good question! The library opens at nine tomorrow morning and closes at six "
     "in the evening, and the cafe next door does a decent flat white if you want "
     "one before you settle in. Do you want me to remind you to bring your card?"),
    ("Absolutely! I found three trains that work for you, and the quickest leaves "
     "at ten past eight, arriving just before ten with no changes on the way. It "
     "is usually quiet in the front carriage, so that might be the comfiest seat."),
]


def free_port() -> int:
    while True:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            p = s.getsockname()[1]
        if p not in FORBIDDEN_PORTS:
            return p


def env_file_default() -> Path:
    """The main checkout's .env (worktrees have none): <git common dir>/../.env."""
    try:
        common = subprocess.run(["git", "rev-parse", "--git-common-dir"], cwd=str(REPO),
                                capture_output=True, text=True, timeout=10).stdout.strip()
        if common:
            p = (REPO / common).resolve().parent / ".env"
            if p.is_file():
                return p
    except Exception:  # noqa: BLE001
        pass
    return REPO / ".env"


def read_env_value(path: Path, name: str) -> str:
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[7:]
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


# ── pace-faithful fake Breeze ─────────────────────────────────────────────

class FakeBreeze:
    """GET /health, GET/POST /v1/voices, POST /v1/audio/speech (streamed)."""

    def __init__(self, first_s=0.1, audio_per_step=2.0, step_s=0.7):
        self.requests: list[dict] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _json(self, obj, status=200):
                b = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def do_GET(self):
                if self.path.startswith("/health"):
                    return self._json({"status": "ok", "sample_rate": RATE})
                if self.path.startswith("/v1/voices"):
                    return self._json({"voices": []})
                self._json({"detail": "not found"}, 404)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                if self.path.startswith("/v1/voices"):
                    return self._json({"ok": True})
                if not self.path.startswith("/v1/audio/speech"):
                    return self._json({"detail": "not found"}, 404)
                body = json.loads(raw or b"{}")
                text = str(body.get("input") or "")
                seconds = max(1.0, len(text) / CHARS_PER_S)
                rec = {"t": time.monotonic(), "chars": len(text), "seconds": seconds}
                outer.requests.append(rec)
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                pcm = tone(seconds)
                hdr = (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVE" + b"fmt "
                       + struct.pack("<IHHIIHH", 16, 1, 1, RATE, RATE * 2, 2, 16)
                       + b"data" + struct.pack("<I", 0xFFFFFFFF - 36))
                try:
                    time.sleep(first_s)
                    first = pcm[:int(0.1 * RATE) * 2]        # tiny first chunk
                    self._chunk(hdr + first)
                    rec["first_at"] = time.monotonic()
                    step = int(audio_per_step * RATE) * 2
                    for off in range(len(first), len(pcm), step):
                        time.sleep(step_s)
                        self._chunk(pcm[off:off + step])
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                    rec["end_at"] = time.monotonic()
                except (BrokenPipeError, ConnectionResetError):
                    rec["aborted"] = True

            def _chunk(self, data):
                self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                self.wfile.flush()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", free_port()), H)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def tone(seconds):
    out = bytearray()
    for i in range(int(seconds * RATE)):
        t = i / RATE
        env = 0.5 + 0.5 * math.sin(2 * math.pi * 3 * t)
        out += struct.pack("<h", int(6000 * env * math.sin(2 * math.pi * 180 * t)))
    return bytes(out)


# ── scratch hub (the brief's exact launch recipe) ─────────────────────────

class ScratchHub:
    def __init__(self, tts_url, llm_url, llm_key, model):
        self.port = free_port()
        self.data = Path(tempfile.mkdtemp(prefix="vsp-hub-", dir=SCRATCH))
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("RIKO_", "LLM_", "HA_"))}
        env.update({
            "RIKO_HUB_PORT": str(self.port), "RIKO_HUB_HOST": "127.0.0.1",
            "RIKO_CHAT_PORT": str(free_port()),
            "RIKO_HUB_KEY": KEY, "RIKO_LLM_API_KEY": llm_key,
            "RIKO_LLM_BASE_URL": llm_url, "RIKO_LLM_MODEL": model,
            "RIKO_HUB_DATA": str(self.data), "TZ": "Europe/London",
            "RIKO_TTS_BASE_URL": tts_url, "RIKO_SEARXNG_URL": "",
            "PYTHONUNBUFFERED": "1"})
        self.log_path = self.data / "hub.log"
        self._log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(["uv", "run", "python", "-m", "hub.server"],
                                     cwd=str(REPO), env=env, stdout=self._log,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        self.base = f"http://127.0.0.1:{self.port}"

    def wait_ready(self, timeout=120.0):
        end = time.time() + timeout
        while time.time() < end:
            if self.proc.poll() is not None:
                raise RuntimeError("hub exited early:\n" + self.log_path.read_text()[-3000:])
            try:
                urllib.request.urlopen(self.base + "/api/health", timeout=2).read()
                return
            except Exception:  # noqa: BLE001
                time.sleep(0.25)
        raise RuntimeError("hub never became healthy:\n" + self.log_path.read_text()[-3000:])

    def stop(self):
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
                self.proc.wait(10)
            except Exception:  # noqa: BLE001
                os.killpg(self.proc.pid, signal.SIGKILL)
        self._log.close()


# ── the faked page ────────────────────────────────────────────────────────

class FakePage:
    """Polls /next?r=1 (audio-ready), GETs each clip, records its first
    audio byte (monotonic), reads it to the end, then POSTs /done."""

    def __init__(self, base):
        self.base = base
        self.clips: list[dict] = []
        self.stop = threading.Event()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self.stop.is_set():
            try:
                r = requests.get(f"{self.base}/next?r=1", timeout=5).json()
            except requests.RequestException:
                time.sleep(0.05)
                continue
            if r.get("audio"):
                rec = {"clip": r["audio"], "queued_at": time.monotonic()}
                self.clips.append(rec)
                threading.Thread(target=self._fetch, args=(rec,), daemon=True).start()
            time.sleep(0.04)

    def _fetch(self, rec):
        reason = "ended"
        n = 0
        try:
            with requests.get(f"{self.base}/{rec['clip']}", stream=True, timeout=30) as r:
                for c in r.iter_content(chunk_size=None):
                    if c:
                        if "first_byte_at" not in rec:
                            rec["first_byte_at"] = time.monotonic()
                        n += len(c)
        except Exception as e:  # noqa: BLE001
            rec["error"] = f"{type(e).__name__}: {e}"
            reason = "error"
        rec["bytes"] = n
        rec["end_at"] = time.monotonic()
        requests.post(f"{self.base}/done", data=json.dumps({"reason": reason,
                                                            "clip": rec["clip"]}),
                      headers={"Content-Type": "application/json"}, timeout=5)


def run_turn(s, hub_client, text):
    """Session._turn('text') with the ChatResult arrival time recorded."""
    real_chat = s.hub.chat
    box = {}

    def chat(*a, **k):
        r = real_chat(*a, **k)
        box["result_at"] = time.monotonic()
        box["result"] = r
        return r
    s.hub.chat = chat
    try:
        s._turn("text", text)
    finally:
        s.hub.chat = real_chat
    box["done_at"] = time.monotonic()
    return box


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env-file", default="", help="env file with LLM_API_KEY (default: "
                    "the main checkout's .env)")
    ap.add_argument("--llm-base-url", default="", help="use a REAL OpenAI-compatible LLM "
                    "instead of the in-process fake")
    ap.add_argument("--llm-model", default="auto")
    ap.add_argument("--rounds", type=int, default=1)
    args = ap.parse_args()

    env_file = Path(args.env_file) if args.env_file else env_file_default()
    llm_key = read_env_value(env_file, "LLM_API_KEY")
    print(f"[probe] env file present: {env_file.is_file()}; LLM_API_KEY length: {len(llm_key)}")

    breeze = FakeBreeze()
    llm = None
    if args.llm_base_url:
        llm_url, model = args.llm_base_url, args.llm_model
    else:
        from webchat_cross_system_probe import FakeLLM
        llm = FakeLLM()
        for _ in range(args.rounds):
            for r in REPLIES[:2]:
                llm.steps.append({"content": r})
        llm_url, model = llm.base_url, "auto"
    hub = ScratchHub(breeze.url, llm_url, llm_key or "fake", model)
    failures = []
    exit_code = 0
    try:
        hub.wait_ready()
        print(f"[probe] scratch hub healthy on a scratch port; fake Breeze + "
              f"{'fake' if llm else 'real'} LLM")

        os.environ["RIKO_PROBE_HUB_KEY"] = KEY
        from riko import hub_client, session, viewer
        cfg = {"hub": {"mode": "remote", "url": hub.base, "api_key_env": "RIKO_PROBE_HUB_KEY"},
               "tts": "hub", "desktop": {"width": 420, "height": 680}}
        hub_client._reset()
        hub_client.connect(cfg)
        hub_client.note_active(hub_client.get().state())
        viewer.PORT = free_port()
        server = viewer.start(cfg)
        page = FakePage(f"http://127.0.0.1:{viewer.PORT}")
        deadline = time.monotonic() + 10
        while not viewer.page_ready() and time.monotonic() < deadline:
            time.sleep(0.05)

        class Window:
            def restart(self):
                pass

            def close(self):
                pass

        s = object.__new__(session.Session)
        s.cfg = cfg
        s.hub = hub_client.get()
        s.source = "desktop"
        s.reading_filter = None
        s._gate_window = Window()
        s._hub_audio_down = False
        s._hub_stream_down = False
        s._spoke_last_turn = False
        s._vad = None
        s.on_speak = None

        rows = []
        for rnd in range(args.rounds):
            for mode in ("stream", "old"):
                n_before = len(page.clips)
                if mode == "old":
                    # the old path: same code, the field hidden (= an older hub)
                    real = s.hub.chat

                    def no_stream(*a, _real=real, **k):
                        r = _real(*a, **k)
                        r.pop("audio_stream_url", None)
                        return r
                    s.hub.chat = no_stream
                try:
                    box = run_turn(s, hub_client, f"probe question {rnd}-{mode}")
                finally:
                    if mode == "old":
                        s.hub.chat = real
                res = box.get("result") or {}
                if mode == "stream" and not res.get("audio_stream_url"):
                    print("[probe] ChatResult has no audio_stream_url: the hub lacks the VS1 "
                          "stream route (VS1 not merged) -> stream path UNRUN")
                    exit_code = 3
                clip = page.clips[n_before] if len(page.clips) > n_before else {}
                ttfa = (clip.get("first_byte_at", float("nan")) - box["result_at"])
                spoken = len(str(res.get("speech") or res.get("reply") or ""))
                rows.append((mode, ttfa, spoken, clip.get("clip", "-")[:24],
                             clip.get("bytes", 0), clip.get("error")))
                print(f"[probe] {mode:6s} reply {spoken} spoken chars -> first audio byte at the "
                      f"page {ttfa:.3f} s after the ChatResult arrived "
                      f"(clip {clip.get('clip', '-')[:26]}, {clip.get('bytes', 0)} B"
                      + (f", error {clip['error']}" if clip.get("error") else "") + ")")
                time.sleep(0.5)
        page.stop.set()
        server.shutdown()
        server.server_close()

        print(f"[probe] fake Breeze requests: {len(breeze.requests)} "
              + json.dumps([{k: (round(v, 1) if isinstance(v, float) and k == 'seconds' else v)
                             for k, v in r.items() if k in ('chars', 'seconds', 'aborted')}
                            for r in breeze.requests]))
        if exit_code == 3:
            return 3
        st = [r[1] for r in rows if r[0] == "stream"]
        old = [r[1] for r in rows if r[0] == "old"]
        best_s, best_o = min(st), min(old)
        print(f"[probe] time-to-first-audio: stream {best_s:.3f} s vs old path {best_o:.3f} s "
              f"(target <= 1.0 s for ~250 chars)")
        if any(r[5] for r in rows):
            failures.append("a page fetch failed: " + "; ".join(str(r[5]) for r in rows if r[5]))
        if not (best_s < best_o):
            failures.append("the stream path was not faster than the old path")
        if not (best_s <= 1.0):
            failures.append(f"stream time-to-first-audio {best_s:.3f} s > 1.0 s")
        stream_clips = [r for r in rows if r[0] == "stream"]
        if not all(r[3].startswith("stream/") for r in stream_clips):
            failures.append("the stream turn did not play through /stream/<token>")
    except Exception as e:  # noqa: BLE001
        failures.append(f"{type(e).__name__}: {e}")
    finally:
        hub.stop()
        breeze.close()
        if llm is not None:
            llm.close()
    for f in failures:
        print("[probe] FAIL:", f)
    if failures:
        print(f"[probe] hub log: {hub.log_path}")
        return 1
    print("[probe] PASS")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
