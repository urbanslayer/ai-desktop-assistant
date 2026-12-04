"""Her body: a tiny web server for the avatar page (client/index.html).

The page asks /next four times a second. The answer carries a voice clip (if
one is waiting) plus UI events: what state she is in, what she said, what
she heard, when her persona changed. When a clip ends the page calls /done,
so the next turn only starts after she has finished talking.

The desktop app and riko-ctl talk to the same server:
    POST /say            {"text": "..."}                you typed something
    POST /control/<cmd>  {"...": ...}                   talk / talk-start / talk-stop /
                                                        type / forget / persona /
                                                        bbox (+parts, hips_y) /
                                                        touch / sit-state (docs/TOUCH.md) ...

GET /avatar.vrm streams the ACTIVE persona's avatar from the hub (cached on
disk by id + version), so the page never talks to the hub or needs its key.

No page open? The clip plays on your speakers instead.
"""
import json
import os
import io
import queue
import secrets
import shutil
import sys
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

from riko import appstate, hub_client, roam, shortcuts, voice_stream
from riko.config import ROOT
from riko.lazy import lazy_module

# audio playback modules: loaded on first play, not at import (BACKLOG 16)
sd = lazy_module("sounddevice")
sf = lazy_module("soundfile")

HOST = "127.0.0.1"  # 127.0.0.1, not localhost: behaves the same on Windows and Linux
PORT = int(os.environ.get("RIKO_PORT") or 8080)  # override with RIKO_PORT=... (see start())

_clips = queue.Queue()          # voice clips waiting for the page
_events = queue.Queue()         # UI events waiting for the page
_finished = threading.Event()   # set when the page says a clip ended
_clip_failed = threading.Event()   # the page reported /done reason=error
_clip_stopped = threading.Event()  # stop_page_clip cut the waiting clip
_current_clip = ""              # clip URL play() pushed (for /done matching)
_page_last_seen = float("-inf")  # when the page last asked /next (time.monotonic); never yet
_page_ready_seen = float("-inf")  # when the page last asked /next?r=1 (audio can play); never yet
_settings = {}                  # the desktop: section of the config, for the page
_handlers = {"say": None, "control": None}  # set by on_say() / on_control()
_streams = {}                   # one-time token -> voice_stream.StreamClip (play_stream)

# ── dance-state diagnostic (docs/DANCE.md Round D3) ──────────────────────
# The page POSTs a compact dance summary to /control/dance-state every time
# it changes (on/status/intensity/weights/move/busy-reason); the desktop
# prints it and we keep the latest here so `curl 127.0.0.1:8080/dance-state`
# answers "what does the PAGE actually believe right now" — the live-vs-
# harness question that no console scrollback could answer before.
_dance_state: dict = {"updated": None, "page": None, "verdict": None}


def record_dance_state(page=None, verdict=None):
    """Store one side of the dance diagnostic and return the whole snapshot."""
    if page is not None:
        _dance_state["page"] = page
    if verdict is not None:
        _dance_state["verdict"] = verdict
    _dance_state["updated"] = round(time.time(), 3)
    return dict(_dance_state)


def get_dance_state():
    return dict(_dance_state)



def on_say(fn):
    """Register fn(text) for text typed into the page."""
    _handlers["say"] = fn


def on_control(fn):
    """Register fn(cmd, args) for /control/<cmd> requests (args = the JSON body).
    Return value is sent back as JSON."""
    _handlers["control"] = fn


def emit(kind, **data):
    """Send a UI event to the page (status changes, speech bubbles, errors)."""
    _events.put({"type": kind, **data})


play_lock = threading.RLock()
"""Serialises viewer.play across threads: chat replies (worker) and
read-aloud chunks (narrator) share one mouth — never two clips at once
(docs/READ_ALOUD.md "One voice at a time")."""


def stop_page_clip():
    """Stop the clip the page is playing RIGHT NOW (read-aloud barge-in /
    pause). The waiting play() returns immediately (report "stopped"); a
    late /done is harmless (it only re-sets the event)."""
    emit("command", cmd="voice:stop")
    _clip_stopped.set()
    _finished.set()
    if not page_open():
        # the no-page fallback plays on the speakers: cut that too
        try:
            import sounddevice as sd
            sd.stop()
        except Exception:  # noqa: BLE001 — no audio backend: nothing to cut
            pass


def page_open():
    return time.monotonic() - _page_last_seen < 2


def page_ready():
    """The page is open AND her voice can ACTUALLY play right now.

    The page marks its /next polls with ?r=1 only once the VRM is attached,
    frames are painting and the AudioContext clock is measurably advancing
    (client/js/voice_gate.js). Before that, playing a clip burns its head
    into silent dead air (the startup greeting only-hear-the-tail bug), so
    greet_on_start waits for this instead of mere polling.
    """
    return time.monotonic() - _page_ready_seen < 2


class _Handler(SimpleHTTPRequestHandler):
    # HTTP/1.1 + keep-alive: the page polls /next every 200 ms and probes
    # /alive every 15 s; with HTTP/1.0 every request closed the socket and
    # the ThreadingHTTPServer spawned a fresh thread per poll (the live
    # snapshot caught one mid-life). With keep-alive the connection — and
    # its handler thread — lives across polls, so ~12 threads/s become 1.
    # Every reply declares Content-Length (see _send; SimpleHTTPRequestHandler
    # closes the connection itself when it cannot), and every POST path here
    # drains the body before answering, so no response desync is possible.
    # The timeout unlinks wedged connections (browser killed mid-poll) so a
    # handler thread never lingers forever.
    protocol_version = "HTTP/1.1"
    timeout = 30  # socket timeout, honoured by BaseHTTPRequestHandler
    def do_GET(self):
        global _page_last_seen, _page_ready_seen
        path, _, query = self.path.partition("?")  # route on the path; queries only cache-bust
        if path.startswith("/avatar.vrm"):
            # The page may ask ?v=<id>-<version>; we always serve the ACTIVE persona
            # (the query just busts the browser cache), fetched from the hub once
            # per id+version and cached on disk after that.
            try:
                state = hub_client.get().state()
                hub_client.note_active(state)
                active = state["active"]
                path = hub_client.get().avatar_file(active["id"], active["avatar_version"])
                return self._send(path.read_bytes(), "model/gltf-binary")
            except hub_client.HubError as e:
                return self._send(json.dumps({"error": str(e)}).encode(), "application/json", 503)
        if path == "/settings":
            settings = dict(_settings)
            active = hub_client.active_persona() or {}
            settings["persona_name"] = active.get("name")
            # id+version too: the page names its per-persona FIT CACHE with
            # them (the persona the page LOADED with), so switching back to
            # a persona reuses that persona's fresh-start framing numbers
            # instead of re-measuring the rig under a different live pose.
            settings["persona_id"] = active.get("id")
            settings["avatar_version"] = active.get("avatar_version")
            # the size the owner last scrolled her to FOR THIS PERSONA
            # (~/.config/riko/avatar_scale.json); the page seeds its scale
            # from this on load and after every persona switch, so the
            # window, the page and the file always agree.
            saved = appstate.load_scale(active.get("id"))
            settings["avatar_scale"] = saved if saved is not None else \
                float(settings.get("avatar_scale") or 1.0)
            return self._send(json.dumps(settings).encode(), "application/json")
        if path == "/animations.json":
            # Optional VRMA gesture clips the owner dropped into client/animations/:
            # wave.vrma replaces the built-in wave, etc. Files starting with '_' are ignored.
            anims = sorted(
                (
                    {"name": p.name.split(".", 1)[0], "url": f"animations/{p.name}"}
                    for p in (ROOT / "client" / "animations").glob("*.vrma")
                    if not p.name.startswith(".") and not p.name.startswith("_")
                ),
                key=lambda a: a["name"],
            )
            return self._send(json.dumps({"animations": anims}).encode(), "application/json")
        if path == "/custom-animations.json":
            # Custom animations (docs/SELF_ANIMATION.md): the desktop's cache
            # of the ACTIVE persona's hub list — refreshed at startup, on
            # persona switches and on `animations_changed`. The page
            # re-requests it when the bridge sends custom-animations:reload.
            # Round M2: entries carry kind 'keyframes'|'vrma'; vrma entries
            # point at /custom-vrma/<name>.vrma served from the same cache.
            return self._send(json.dumps(
                {"animations": hub_client.custom_animation_entries()}).encode(),
                "application/json")
        if path.startswith("/custom-vrma/"):
            # generated animation files (Round M2): desktop-cached hub bytes
            data = hub_client.custom_vrma_bytes(
                unquote(path[len("/custom-vrma/"):]).removesuffix(".vrma"))
            if data is None:
                return self._send(b"{}", "application/json", status=404)
            return self._send(data, "model/gltf-binary")
        if path == "/dance-state":
            # loopback diagnostic (D3): latest page summary + desktop verdict
            return self._send(json.dumps(get_dance_state()).encode(), "application/json")
        if path.startswith("/stream/"):
            # docs/VOICE_STREAM.md VS2: her voice while Breeze still makes it
            return self._serve_stream(path[len("/stream/"):])
        if path != "/next":
            return super().do_GET()  # the page and the voice clip, from client/
        _page_last_seen = time.monotonic()
        if "r=1" in query.split("&"):  # the page's voice gate says: audio can play now
            _page_ready_seen = _page_last_seen
        try:
            clip = _clips.get_nowait()
        except queue.Empty:
            clip = None
        events = []
        while True:
            try:
                events.append(_events.get_nowait())
            except queue.Empty:
                break
        self._send(json.dumps({"audio": clip, "events": events}).encode(), "application/json")

    def do_POST(self):
        if self.path == "/done":
            _finish_report(self._read_body())  # drain: keep-alive must not desync
            return self._send(b"{}", "application/json")
        # Everything else changes state, so insist on JSON: a random web page can't send that
        # cross-origin without a CORS preflight, which this server never approves.
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            self._read_body()  # drain the unclaimed body (keep-alive sync)
            return self._send(b'{"error": "send application/json"}', "application/json", 415)
        try:
            body = json.loads(self._read_body() or b"{}")
        except json.JSONDecodeError:
            return self._send(b'{"error": "bad json"}', "application/json", 400)
        if not isinstance(body, dict):
            return self._send(b'{"error": "expected a JSON object"}', "application/json", 400)

        try:
            if self.path == "/say":
                if not _handlers["say"]:
                    return self._send(b'{"error": "nothing is listening"}', "application/json", 503)
                text = str(body.get("text", "")).strip()
                if text:
                    _handlers["say"](text)
                return self._send(b'{"ok": true}', "application/json")
            if self.path.startswith("/control/"):
                if self.path == "/control/dance-state":
                    # D3 page diagnostic: keep the latest here so GET
                    # /dance-state answers even if no control handler is
                    # wired; the desktop twin below prints it on change.
                    record_dance_state(page=body)
                if not _handlers["control"]:
                    return self._send(b'{"error": "nothing is listening"}', "application/json", 503)
                result = _handlers["control"](self.path.removeprefix("/control/"), body)
                return self._send(json.dumps(result if result is not None else {"ok": True}).encode(),
                                  "application/json")
        except Exception as e:  # a handler bug should not hang up on the caller
            print(f"[viewer] {self.path} raised {type(e).__name__}: {e}")
            return self._send(json.dumps({"error": f"{type(e).__name__}: {e}"}).encode(),
                              "application/json", 500)
        self._send(b'{"error": "not found"}', "application/json", 404)

    def _serve_stream(self, token):
        """Pipe a streamed reply (play_stream) to the page AS IT ARRIVES.

        The token is the only key: random, registered for one play and
        dropped after it, so the hub key never reaches the page. Every
        request replays from byte 0 then follows live (the media element
        may re-request). Chunked framing keeps the keep-alive connection
        sound; a hub stream that ended badly closes the connection WITHOUT
        the terminating chunk, so the browser sees a failed load, never a
        clean (truncated) end."""
        clip = _streams.get(token)
        if clip is None:
            return self._send(b'{"error": "no such stream"}', "application/json", 404)
        self.send_response(200)
        self.send_header("Content-Type", clip.content_type)
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        offset = 0
        try:
            while True:
                data, finished, failed = clip.read_from(offset, timeout=0.5)
                if data:
                    self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                    self.wfile.flush()
                    clip.note_page_bytes(len(data))
                    offset += len(data)
                if failed:
                    self.close_connection = True   # truncated: no terminator
                    return
                if finished:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                    return
                if _streams.get(token) is not clip and not data and not clip.done:
                    self.close_connection = True   # play is over, stream isn't
                    return
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.close_connection = True           # the page dropped it

    def _read_body(self):
        """Read exactly Content-Length bytes, or until a chunked body ends."""
        length = self.headers.get("Content-Length")
        if length is not None:
            try:
                remaining = max(0, int(length))
            except ValueError:
                return b""
            data = b""
            while remaining:  # read() can return short
                chunk = self.rfile.read(remaining)
                if not chunk:
                    break
                data += chunk
                remaining -= len(chunk)
            return data
        if self.headers.get("Transfer-Encoding", "").lower() != "chunked":
            return b""
        data = b""
        while True:
            try:
                size = int(self.rfile.readline().split(b";")[0], 16)
            except ValueError:
                break
            if size <= 0:
                self.rfile.readline()  # trailing CRLF
                break
            data += self.rfile.read(size)
            self.rfile.readline()  # CRLF after each chunk
        return data

    def _send(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # keep the terminal readable


def _desktop_settings(cfg):
    """The desktop: config section plus the resolved shortcut map the page keys off.

    Bad bindings (Super, typos, clashes) are warned about here, once, at startup.
    """
    settings = dict(cfg.get("desktop") or {})
    resolved, warnings = shortcuts.resolve(settings.get("shortcuts"))
    for w in warnings:
        print(f"[shortcuts] {w}", flush=True)
    settings["shortcuts"] = resolved
    settings["roam_x"] = roam.load_x()   # where she stood on the strip last time
    return settings


def start(cfg):
    global _settings, PORT
    _settings = _desktop_settings(cfg)
    PORT = int(os.environ.get("RIKO_PORT") or PORT)  # re-read: tests (and scripts) may set it late
    try:
        server = ThreadingHTTPServer((HOST, PORT), partial(_Handler, directory=str(ROOT / "client")))
    except OSError:
        sys.exit(f"[setup] Port {PORT} is busy (is Riko already running?). Close it, set RIKO_PORT to "
                 f"another port, or change PORT in riko/viewer.py.")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    active = hub_client.active_persona() or {}
    if active:
        print(f"[viewer] persona: {active.get('name')} (avatar comes from the hub)")
    print(f"[viewer] avatar page: http://{HOST}:{PORT}  (open it, then click once)")
    return server


def _clip_id(url):
    """(basename, query) of a clip URL: what identifies one pushed clip."""
    u = str(url or "").strip()
    if not u:
        return ("", "")
    path, _, query = u.partition("?")
    return (path.replace("\\", "/").rsplit("/", 1)[-1], query)


def _finish_report(raw_body):
    """Report from the page's /done: tell a clean finish from a failed load.

    The page posts {reason, clip} (client/js/voice_done.js): reason 'error'
    means the clip never played (404, decode failure) — the old body-less
    report made a failed load look like the end of the sentence, which is
    how an unheard read-aloud chunk marked its document 'finished'. A clip
    that doesn't match the one play() pushed is a late report for an
    already-cut clip: harmless, ignored. A body-less /done (old page) keeps
    the old meaning: the current clip ended.
    """
    reason, clip = "ended", None
    if raw_body:
        try:
            body = json.loads(raw_body)
        except (ValueError, TypeError):
            body = None
        if isinstance(body, dict):
            reason = str(body.get("reason") or "ended")
            clip = body.get("clip")
    if (clip is not None and _current_clip
            and _clip_id(clip) != _clip_id(_current_clip)):
        return  # late report for a clip already replaced/cut
    if reason == "error":
        _clip_failed.set()
    _finished.set()


def _stage_clip(wav_path):
    """Make `wav_path` reachable by the page.

    The page loads clips from the viewer's static root (client/audio/), so
    a narrator wav living in the reading cache (or anywhere else) 404s and
    is never heard. Copies it into the served dir under a unique name;
    returns (path_to_serve, error_or_None). Old files are pruned to keep
    the dir bounded (riko.wav and friends are never touched)."""
    src = Path(wav_path)
    audio_dir = ROOT / "client" / "audio"
    try:
        if src.resolve().parent == audio_dir.resolve():
            return src, None
    except OSError:
        pass
    try:
        audio_dir.mkdir(parents=True, exist_ok=True)
        staged = audio_dir / f"clip-{int(time.time() * 1000)}-{os.getpid()}-{src.name}"
        shutil.copyfile(src, staged)
    except OSError as exc:
        return src, f"{src.name}: {exc}"
    try:
        clips = sorted(audio_dir.glob("clip-*-*-*"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        for old in clips[12:]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass
    return staged, None


def play(wav_path, text=None, emotion="neutral", actions=None):
    """Show her line and play her voice on the avatar page (or the speakers if no page is open).

    wav_path may be None (tts: none): then only the speech bubble shows. Returns when she is done,
    with a report of what the page actually did: "ended" (played to the end), "failed" (the clip
    never played — bad file or staging failure), "stopped" (stop_page_clip cut it) or "timeout"
    (the page never reported). Callers that must only count REAL speech (read-aloud bookmarks)
    act on this report; callers that ignore it keep working.

    emotion is forwarded to the page (the director turns it into a face + gesture);
    old hubs may not send one, hence the default.
    actions is the ChatResult's body-action list (docs/BODY.md §5): [{name, at}]
    scheduled by the page's director against her speech; absent/None = [].
    """
    global _current_clip
    emotion = emotion or "neutral"
    actions = actions or []
    if wav_path is None:
        if text:
            emit("say", text=text, emotion=emotion, actions=actions)
        return "ended"
    duration = sf.info(wav_path).duration
    with play_lock:  # one mouth: a chat reply and a read-aloud chunk never overlap
        if page_open():
            wav_path, err = _stage_clip(wav_path)
            if err:
                print(f"[viewer] clip never reached the page: {err}", flush=True)
                emit("error", text=f"audio clip failed to load: {err}")
                return "failed"
            if text:
                emit("say", text=text, seconds=duration, emotion=emotion, actions=actions)
            _finished.clear()
            _clip_failed.clear()
            _clip_stopped.clear()
            _current_clip = f"audio/{wav_path.name}?v={time.time()}"  # ?v= so the browser never replays the old clip
            _clips.put(_current_clip)
            if not _finished.wait(timeout=duration + 10):
                print("[viewer] the page never said the clip ended; carrying on", flush=True)
                _current_clip = ""
                return "timeout"
            _current_clip = ""
            if _clip_stopped.is_set():
                return "stopped"
            if _clip_failed.is_set():
                return "failed"
            return "ended"
        else:
            print("[viewer] no avatar page open, playing on speakers")
            data, sample_rate = sf.read(wav_path)
            sd.play(data, sample_rate)
            sd.wait()
            return "ended"


def _stream_tee_path(content_type):
    """Where a streamed clip is teed: client/audio/stream-<ms>-<pid>-<n>.<ext>,
    pruned like _stage_clip (newest 12 kept). None if the dir can't be made."""
    audio_dir = ROOT / "client" / "audio"
    try:
        audio_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    ext = "mp3" if ("mpeg" in content_type or "mp3" in content_type) else "wav"
    path = audio_dir / f"stream-{int(time.time() * 1000)}-{os.getpid()}-{secrets.token_hex(3)}.{ext}"
    try:
        olds = sorted(audio_dir.glob("stream-*-*-*"),
                      key=lambda p: p.stat().st_mtime, reverse=True)
        for old in olds[11:]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass
    return path


def play_stream(stream, text=None, emotion="neutral", actions=None):
    """play() for a streamed hub reply (docs/VOICE_STREAM.md VS2).

    `stream` is a voice_stream.HubAudioStream whose first byte already
    arrived. Same lock, same 'say' emit (seconds = the hub's estimate, else
    ~15 chars/s), same return values: "ended" / "failed" (the page could not
    play it, or the hub stream broke after its first byte — never replayed
    from another source) / "stopped" / "timeout". The page-ended wait is
    estimate + 10 s, extended while bytes are still arriving.
    With no page open, the stream is drained and played on the speakers.
    """
    global _current_clip
    emotion = emotion or "neutral"
    actions = actions or []
    estimate = stream.estimate_s or voice_stream.text_estimate(text)
    token = secrets.token_urlsafe(18)
    clip = voice_stream.StreamClip(stream, _stream_tee_path(stream.content_type), token)
    _streams[token] = clip
    clip.start()   # pump now: the tee grows even while play_lock is busy
    try:
        with play_lock:
            if not page_open():
                return _play_stream_on_speakers(clip)
            if text:
                emit("say", text=text, seconds=estimate, emotion=emotion, actions=actions)
            _finished.clear()
            _clip_failed.clear()
            _clip_stopped.clear()
            started = time.monotonic()
            _current_clip = f"stream/{token}?v={time.time()}"
            _clips.put(_current_clip)
            while True:
                remaining = clip.deadline(estimate, started=started) - time.monotonic()
                if remaining <= 0:
                    print("[viewer] the page never said the streamed clip ended; carrying on",
                          flush=True)
                    _current_clip = ""
                    return "timeout"
                if _finished.wait(timeout=min(remaining, 0.25)):
                    break
            _current_clip = ""
            if _clip_stopped.is_set():
                return "stopped"
            if clip.done and clip.error:
                print(f"[viewer] her streamed voice broke off: {clip.error}", flush=True)
                return "failed"
            if _clip_failed.is_set():
                return "failed"
            secs = clip.audio_seconds()
            if secs:
                print(f"[viewer] streamed {secs:.1f}s of audio (estimate {estimate:.1f}s)",
                      flush=True)
            return "ended"
    finally:
        _streams.pop(token, None)
        clip.cancel()   # no-op once the hub stream is done


def _play_stream_on_speakers(clip):
    """No page: wait for the whole stream, then play it like play() does."""
    print("[viewer] no avatar page open, playing on speakers")
    clip.wait_done()
    if clip.error:
        print(f"[viewer] her streamed voice broke off: {clip.error}", flush=True)
        return "failed"
    try:
        data, sample_rate = sf.read(io.BytesIO(bytes(clip.buf)))
    except Exception as e:  # noqa: BLE001 — undecodable (e.g. no mp3 support)
        print(f"[viewer] streamed clip unreadable: {type(e).__name__}: {e}", flush=True)
        return "failed"
    sd.play(data, sample_rate)
    sd.wait()
    return "ended"
