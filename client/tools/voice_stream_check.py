#!/usr/bin/env python3
"""Headless proof for streamed voice (docs/VOICE_STREAM.md VS2, item 6).

A local fake hub serves the avatar AND a progressive WAV at
/api/messages/1/audio/stream: a tiny first chunk (the 44-byte WAV header
with max-length fields) after ~100 ms, then ~2 s of audio per real second,
a speech-like signal (glottal harmonics through moving vowel formants,
syllable amplitude envelope). The REAL desktop code plays it: riko.session
Session._speak (stream path) -> voice_stream.open_hub_stream -> viewer
.play_stream -> the viewer's /stream/<token> route -> the real page
(client/index.html) in a SILENT headless Chromium (--mute-audio,
PULSE_SERVER=/nonexistent, temp profile).

Over CDP it samples voice.currentTime / duration and the lip-sync vowel
weights every ~50 ms and proves:
  1. voice.currentTime > 0 BEFORE the server sent its last byte,
  2. the page's /done 'ended' arrives AFTER the last byte,
  3. lip-sync vowel weights are non-zero while it plays,
  4. the bytes the page route served == the bytes the server sent == tee file.

Owner rules: ONE capture at a time, never during a pytest run; run it under
  flock $TMPDIR/riko-heavy.lock uv run python client/tools/voice_stream_check.py
Exit 0 = pass, 1 = fail, 2 = setup problem.
"""
import argparse
import json
import math
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
os.environ.setdefault("RIKO_APP_STATE_DIR", tempfile.mkdtemp(prefix="vs-state-"))
os.environ.setdefault("RIKO_CONFIG_DIR", tempfile.mkdtemp(prefix="vs-conf-"))
os.environ.setdefault("RIKO_AVATAR_CACHE", tempfile.mkdtemp(prefix="vs-av-"))
os.environ.setdefault("RIKO_ROAM_STATE", os.path.join(os.environ["RIKO_APP_STATE_DIR"], "roam.json"))

RATE = 24000


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def speech_like_pcm(seconds, rate=RATE):
    """s16le mono: 120-180 Hz glottal pulse train (harmonics to ~3.5 kHz)
    shaped by two moving formants and a ~4 Hz syllable envelope with short
    pauses — what the analyser's band energies see in real speech."""
    vowels = [(730, 1090), (270, 2290), (300, 870), (570, 840), (530, 1840)]  # aa ee ou oh eh
    out = bytearray()
    n = int(seconds * rate)
    phase = 0.0
    for i in range(n):
        t = i / rate
        f0 = 150 + 30 * math.sin(2 * math.pi * 0.7 * t)
        phase += 2 * math.pi * f0 / rate
        syl = int(t * 4)
        f1, f2 = vowels[syl % len(vowels)]
        s = 0.0
        for h in range(1, 24):
            fh = h * f0
            if fh > 3800:
                break
            g = (1.0 / (1 + ((fh - f1) / 120) ** 2) + 0.6 / (1 + ((fh - f2) / 160) ** 2)) / h ** 0.3
            s += g * math.sin(h * phase)
        env = max(0.0, math.sin(math.pi * ((t * 4) % 1.0))) ** 0.6
        if syl % 7 == 6:
            env *= 0.05          # a short pause between "words"
        v = int(max(-32767, min(32767, 5200 * s * env)))
        out += struct.pack("<h", v)
    return bytes(out)


def stream_header():
    """The header Breeze's OpenAI route streams: unknown/max length fields."""
    return (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, RATE, RATE * 2, 2, 16)
            + b"data" + struct.pack("<I", 0xFFFFFFFF - 36))


class FakeHub(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    vrm_bytes = b""
    persona = {"id": "vs", "name": "VS", "avatar_version": 1}
    pcm = b""
    pace = 2.0              # seconds of audio per real second
    log = {}                # first_byte_at, last_byte_at, sent (bytes)

    def _send(self, body, ctype, status=200):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/state":
            return self._send(json.dumps({"active": self.persona}).encode(), "application/json")
        if path == "/api/personas":
            return self._send(json.dumps([self.persona]).encode(), "application/json")
        if path.endswith("/avatar"):
            return self._send(self.vrm_bytes, "model/gltf-binary")
        if path == "/api/messages/1/audio/stream":
            return self._stream()
        return self._send(b'{"detail":"nope"}', "application/json", 404)

    def _chunk(self, data):
        self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
        self.wfile.flush()
        log = type(self).log
        log.setdefault("first_byte_at", time.monotonic())
        log["last_byte_at"] = time.monotonic()
        log["sent"] = log.get("sent", b"") + data

    def _stream(self):
        audio_s = len(self.pcm) / (RATE * 2)
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("X-Riko-Audio-Estimate-S", f"{audio_s * 1.1:.2f}")
        self.end_headers()
        time.sleep(0.1)                         # Breeze's first audio ~100 ms
        self._chunk(stream_header())            # the tiny first chunk
        step = int(0.25 * self.pace * RATE) * 2  # every 0.25 s: pace * 0.25 s of audio
        t0 = time.monotonic()
        for k, off in enumerate(range(0, len(self.pcm), step)):
            wait = t0 + 0.25 * (k + 1) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._chunk(self.pcm[off:off + step])
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()
        type(self).log["end_at"] = time.monotonic()

    def log_message(self, *a):  # noqa: D401
        pass


class Cdp:
    def __init__(self, port):
        import urllib.request
        from websockets.sync.client import connect
        deadline = time.monotonic() + 30
        tgt = None
        while tgt is None and time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=3) as r:
                    tgt = next((t for t in json.load(r) if t.get("type") == "page"
                                and "desktop=1" in t.get("url", "")), None)
            except OSError:
                pass
            if tgt is None:
                time.sleep(0.3)
        if tgt is None:
            raise RuntimeError("no devtools page target")
        self.ws = connect(tgt["webSocketDebuggerUrl"], max_size=None, legacy=True)
        self.mid = 0

    def eval(self, expr, timeout=5):
        self.mid += 1
        mid = self.mid
        self.ws.send(json.dumps({"id": mid, "method": "Runtime.evaluate",
                                 "params": {"expression": expr, "returnByValue": True}}))
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            m = json.loads(self.ws.recv(timeout=max(0.05, end - time.monotonic())))
            if m.get("id") == mid:
                return m.get("result", {}).get("result", {}).get("value")
        return None


SAMPLE_JS = r"""(() => {
  const v = document.getElementById('voice');
  const m = window.riko && window.riko.motion;
  const sm = (m && m._vowel) || {}, tg = (m && m._vowels) || {};
  const mx = (o) => Math.max(0, ...['aa','ih','ee','oh','ou'].map(k => +o[k] || 0));
  return JSON.stringify({ ct: v.currentTime,
    dur: Number.isFinite(v.duration) ? v.duration : String(v.duration),
    paused: v.paused, ended: v.ended, src: v.currentSrc || '', rs: v.readyState,
    vs: mx(sm), vt: mx(tg), vsd: sm });
})()"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=6.0, help="audio length")
    ap.add_argument("--pace", type=float, default=2.0, help="audio s per real s")
    ap.add_argument("--vrm", default=str(REPO / "character_files" / "sample_avatar.vrm"))
    args = ap.parse_args()

    FakeHub.vrm_bytes = Path(args.vrm).read_bytes()
    FakeHub.pcm = speech_like_pcm(args.seconds)
    FakeHub.pace = args.pace
    hub_port = free_port()
    hub = ThreadingHTTPServer(("127.0.0.1", hub_port), FakeHub)
    threading.Thread(target=hub.serve_forever, daemon=True).start()

    from riko import hub_client, session, viewer
    hub_client._reset()
    hub_client.connect({"hub": {"mode": "local", "local_port": hub_port}})
    hub_client.note_active(hub_client.get().state())
    viewer.PORT = free_port()
    server = viewer.start({"desktop": {"width": 420, "height": 680, "bubble_seconds": 8}})

    done_log = []
    real_finish = viewer._finish_report

    def spy_finish(raw):
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        done_log.append((time.monotonic(), body.get("reason"), body.get("clip")))
        return real_finish(raw)
    viewer._finish_report = spy_finish

    profile = tempfile.mkdtemp(prefix="vs-chrome-")
    devtools = free_port()
    url = f"http://127.0.0.1:{viewer.PORT}/?desktop=1"
    cmd = ["chromium", "--headless=new", f"--user-data-dir={profile}", "--no-sandbox",
           "--enable-unsafe-swiftshader", "--use-gl=angle", "--use-angle=swiftshader",
           "--autoplay-policy=no-user-gesture-required", "--mute-audio",
           "--window-size=420,680", "--disable-dev-shm-usage", "--hide-scrollbars",
           f"--remote-debugging-port={devtools}", "--enable-logging=stderr", url]
    assert "--mute-audio" in cmd                       # owner rule: always silent
    env = dict(os.environ, PULSE_SERVER="/nonexistent")
    outdir = tempfile.mkdtemp(prefix="vs-out-")
    errlog = open(os.path.join(outdir, "chromium.log"), "wb")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=errlog,
                            start_new_session=True, env=env)
    failed = []
    try:
        deadline = time.monotonic() + 120
        while not viewer.page_ready() and time.monotonic() < deadline:
            if proc.poll() is not None:
                print("[vs] chromium died; see", os.path.join(outdir, "chromium.log"))
                return 2
            time.sleep(0.2)
        if not viewer.page_ready():
            print("[vs] page never reported audio-ready (?r=1)")
            return 2
        print("[vs] page is audio-ready", flush=True)
        cdp = Cdp(devtools)

        # the REAL session speak path, stream branch (no mic, no recorder)
        s = object.__new__(session.Session)
        s.cfg = {"tts": "hub"}
        s.hub = hub_client.get()
        s._hub_audio_down = False
        s._hub_stream_down = False
        s._spoke_last_turn = False
        s._vad = None
        s.on_speak = None
        result = {}
        text = ("Streaming check: she should start talking while the rest of this "
                "line is still being generated, and her mouth should move with it.")
        t_req = time.monotonic()

        def speak():
            orig = viewer.play_stream

            def spy(stream, *a, **k):
                result["first_byte_at"] = stream.opened_at
                r = orig(stream, *a, **k)
                result["play"] = r
                return r
            viewer.play_stream = spy
            try:
                s._speak(text, audio_url="/api/messages/1/audio",
                         audio_stream_url="/api/messages/1/audio/stream")
            finally:
                viewer.play_stream = orig
                result["returned_at"] = time.monotonic()
        th = threading.Thread(target=speak, daemon=True)
        th.start()

        samples = []
        clip_seen = {}
        while th.is_alive() and time.monotonic() - t_req < args.seconds + 25:
            raw = cdp.eval(SAMPLE_JS)
            now = time.monotonic()
            if raw:
                d = json.loads(raw)
                samples.append((now - t_req, d))
            # remember the StreamClip while it's registered (for byte checks)
            for tok, c in list(viewer._streams.items()):
                clip_seen[tok] = c
            time.sleep(0.05)
        th.join(5)

        log = FakeHub.log
        rel = lambda t: (t - t_req) if t is not None else None  # noqa: E731
        last_byte = rel(log.get("last_byte_at"))
        first_ct = next((t for t, d in samples if d["ct"] > 0 and "stream/" in d["src"]), None)
        ended_at = next((rel(t) for t, reason, clip in done_log
                         if reason == "ended" and clip and "stream/" in clip), None)
        playing = [d for t, d in samples if d["ct"] > 0 and not d["paused"] and not d["ended"]]
        vmax_s = max((d["vs"] for d in playing), default=0.0)
        vmax_t = max((d["vt"] for d in playing), default=0.0)
        nonzero = sum(1 for d in playing if d["vs"] > 0.02)
        durs = sorted({round(d["dur"], 2) if isinstance(d["dur"], (int, float)) else str(d["dur"])
                       for t, d in samples if "stream/" in d["src"]}, key=str)
        clip = next(iter(clip_seen.values()), None)

        print(f"[vs] audio {args.seconds:.1f}s, pace {args.pace:.1f}x, "
              f"sent {len(log.get('sent', b''))} B")
        print(f"[vs] server first byte       t={rel(log.get('first_byte_at')):.3f}s")
        print(f"[vs] page route first byte   t={rel(clip.first_page_byte_at):.3f}s"
              if clip and clip.first_page_byte_at else "[vs] page route first byte   n/a")
        print(f"[vs] first currentTime>0     t={first_ct:.3f}s" if first_ct is not None
              else "[vs] first currentTime>0     NEVER")
        print(f"[vs] server last byte sent   t={last_byte:.3f}s")
        print(f"[vs] page /done 'ended'      t={ended_at:.3f}s" if ended_at is not None
              else f"[vs] page /done: {done_log}")
        print(f"[vs] play_stream returned    {result.get('play')!r} "
              f"t={rel(result.get('returned_at')):.3f}s")
        print(f"[vs] voice.duration seen: {durs[:6]}")
        print(f"[vs] lip sync while playing: {len(playing)} samples, smoothed max={vmax_s:.3f}, "
              f"target max={vmax_t:.3f}, samples with smoothed>0.02: {nonzero}")
        mid = playing[len(playing) // 2][1] if False else (playing[len(playing) // 2]
                                                            if playing else None)
        if mid:
            print("[vs] mid-play vowels: " + json.dumps({k: round(v, 3) for k, v in
                                                          (mid["vsd"] or {}).items()}))
        for t, d in samples[:: max(1, len(samples) // 14)]:
            print(f"[vs]   t={t:6.2f}s ct={d['ct']:.3f} dur={d['dur']} paused={d['paused']} "
                  f"ended={d['ended']} vowel={d['vs']:.3f}")

        # ── gates ────────────────────────────────────────────────────────
        if first_ct is None:
            failed.append("voice.currentTime never advanced on the stream clip")
        elif last_byte is None or first_ct >= last_byte:
            failed.append(f"playback started at {first_ct:.2f}s, not before the last byte "
                          f"({last_byte})")
        if ended_at is None:
            failed.append("no 'ended' /done for the stream clip")
        elif last_byte is not None and ended_at <= last_byte:
            failed.append("'ended' arrived before the last byte was sent")
        if result.get("play") != "ended":
            failed.append(f"play_stream returned {result.get('play')!r}")
        if vmax_s <= 0.02 or nonzero < 3:
            failed.append("lip-sync vowel weights stayed ~0 while playing")
        if clip is not None:
            sent = log.get("sent", b"")
            if bytes(clip.buf) != sent:
                failed.append("viewer buffer != bytes the server sent")
            if clip.tee_path and Path(clip.tee_path).read_bytes() != sent:
                failed.append("tee file != bytes the server sent")
            elif clip.tee_path:
                print(f"[vs] tee file == streamed bytes ({len(sent)} B)")
                try:
                    Path(clip.tee_path).unlink()
                except OSError:
                    pass
            if clip.page_bytes < len(log.get("sent", b"")):
                failed.append(f"page route served {clip.page_bytes} of {len(sent)} B")
        else:
            failed.append("no stream clip registered")
    finally:
        proc.terminate()
        try:
            proc.wait(8)
        except subprocess.TimeoutExpired:
            subprocess.run(["pkill", "-TERM", "-P", str(proc.pid)], check=False)
            proc.kill()
        errlog.close()
        server.shutdown()
        server.server_close()
        hub.shutdown()
        hub.server_close()

    for f in failed:
        print("[vs] FAIL:", f)
    print("[vs]", "FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
