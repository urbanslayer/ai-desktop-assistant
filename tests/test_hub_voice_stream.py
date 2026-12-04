"""Streamed message audio (docs/VOICE_STREAM.md VS1).

A fake breeze-server streams its WAV the way v0.1.6 does: chunked transfer,
a header with max-length RIFF/data fields and a tiny first chunk, then PCM
chunks. A per-request gate holds everything after the first chunk until the
test releases it, so "first bytes reach the client before breeze finishes"
is proved by ordering, not wall-clock luck. The stream routes run on a REAL
uvicorn server in a thread (Starlette's TestClient buffers whole bodies, so
it can neither show early bytes nor a body cut short); everything that is
not about streaming uses the TestClient on the same app.
"""
import io
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
import pytest
import requests
import soundfile as sf
import uvicorn
from fastapi.testclient import TestClient

from hub import voice_stream as vstream
from hub.server import create_app
from hub.speech import SPEECH_RULES_VERSION, speech_text
from hub.voice import reencode_wav
from test_hub_brain import FakeHubLLM
from test_hub_tools import ScriptedLLM, call_step

SR = 24000
GATE_TIMEOUT = 15.0     # a fake never blocks forever, even if a test breaks
REPLY = ("[happy] Good evening, senpai! The tea is steeping and the rain has "
         "finally stopped, so we could take a short walk later if you like.")


def stream_wav(seconds: float = 1.0) -> bytes:
    """What breeze streams: a WAV whose RIFF/data sizes are 0xFFFFFFFF."""
    buf = io.BytesIO()
    n = int(SR * seconds)
    sf.write(buf, 0.3 * np.sin(np.linspace(0.0, 600.0, n, dtype="float32")),
             SR, format="WAV", subtype="PCM_16")
    raw = bytearray(buf.getvalue())
    assert raw[36:40] == b"data"
    raw[4:8] = b"\xff\xff\xff\xff"
    raw[40:44] = b"\xff\xff\xff\xff"
    return bytes(raw)


def split_chunks(raw: bytes, n: int = 5) -> list[bytes]:
    """Tiny first chunk (header + 10 ms), then n roughly equal PCM chunks."""
    first = 44 + 480
    rest = raw[first:]
    size = -(-len(rest) // n)
    return [raw[:first]] + [rest[i:i + size] for i in range(0, len(rest), size)]


class StreamingBreeze:
    """breeze-server v0.1.6 stand-in that streams /v1/audio/speech chunked."""

    def __init__(self, seconds: float = 1.0):
        self.raw = stream_wav(seconds)
        self.chunks = split_chunks(self.raw)
        self.speech_requests = []
        self.saved_voices = set()
        self.registrations = []
        self.hold = False             # True -> wait for self.gate after chunk 1
        self.gate = threading.Event()
        self.first_sent = threading.Event()
        self.finished = threading.Event()   # set after the LAST byte of a body
        self.truncate_after = None    # int -> close the socket after N chunks
        self.busy_once = 0
        self.fail_speech = False
        self.delay_between = 0.0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _json(self, payload, status):
                body = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _chunk(self, data: bytes):
                self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
                self.wfile.flush()

            def do_GET(self):
                if self.path == "/health":
                    return self._json({"status": "ok", "sample_rate": SR}, 200)
                self._json({"detail": "not found"}, 404)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/v1/voices":
                    name = raw.split(b'name="name"\r\n\r\n', 1)[1].split(b"\r\n", 1)[0].decode()
                    outer.registrations.append(name)
                    outer.saved_voices.add(name)
                    return self._json({"ok": True, "name": name}, 200)
                if self.path != "/v1/audio/speech":
                    return self._json({"detail": "not found"}, 404)
                body = json.loads(raw or b"{}")
                outer.speech_requests.append(body)
                voice = body.get("voice")
                if voice and voice not in outer.saved_voices:
                    return self._json({"detail": f"unknown voice: {voice}"}, 404)
                if outer.busy_once > 0:
                    outer.busy_once -= 1
                    return self._json({"detail": "all slots busy"}, 409)
                if outer.fail_speech:
                    return self._json({"detail": "boom"}, 500)
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for i, chunk in enumerate(outer.chunks):
                    if outer.truncate_after is not None and i >= outer.truncate_after:
                        # breeze fails mid-generation: connection closed, no final chunk
                        self.close_connection = True
                        return
                    self._chunk(chunk)
                    if i == 0:
                        outer.first_sent.set()
                        if outer.hold:
                            outer.gate.wait(GATE_TIMEOUT)
                    elif outer.delay_between:
                        time.sleep(outer.delay_between)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
                outer.finished.set()

            def log_message(self, *args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def stop(self):
        self.gate.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class LiveHub:
    """The real app on a real uvicorn server (thread), plus a TestClient."""

    def __init__(self, app):
        self.app = app
        self.port = free_port()
        self.server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="critical",
            lifespan="off"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started:
            assert time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.02)
        self.tc = TestClient(app)

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def get(self, path, **kw):
        kw.setdefault("timeout", 20)
        return requests.get(self.url(path), **kw)

    def stop(self):
        self.server.should_exit = True
        self.thread.join(10)


@pytest.fixture
def fake_llm():
    server = FakeHubLLM(reply=REPLY)
    yield server
    server.stop()


@pytest.fixture
def breeze():
    server = StreamingBreeze()
    yield server
    server.stop()


def make_app(tmp_path, llm, tts, sub="hubdata", **kw):
    return create_app(tmp_path / sub,
                      llm_defaults={"base_url": llm.base_url, "model": "auto"},
                      tts_defaults={"base_url": tts.base_url, "timeout": 20} if tts else None,
                      **kw)


@pytest.fixture
def hub(tmp_path, fake_llm, breeze):
    live = LiveHub(make_app(tmp_path, fake_llm, breeze))
    yield live
    live.stop()


def chat(hub_or_tc, text="hi"):
    tc = hub_or_tc.tc if isinstance(hub_or_tc, LiveHub) else hub_or_tc
    r = tc.post("/api/chat", json={"text": text, "source": "desktop"})
    assert r.status_code == 200, r.text
    return r.json()


def cache_file(tmp_path, mid=2, sub="hubdata"):
    return tmp_path / sub / "audio" / f"{mid}-v1-r{SPEECH_RULES_VERSION}-happy.wav"


def wait_until(pred, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "condition never became true"
        time.sleep(0.02)


def pcm_of(wav: bytes):
    data, sr = sf.read(io.BytesIO(wav), dtype="int16")
    assert sr == SR
    return data


# ── (a) first bytes before breeze finishes + the stream format ──────────────

def test_first_bytes_reach_client_before_breeze_finishes(hub, breeze, tmp_path):
    res = chat(hub)
    assert res["audio_stream_url"] == res["audio_url"] + "/stream"
    breeze.hold = True
    with hub.get(res["audio_stream_url"], stream=True) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("audio/wav")
        assert r.headers["x-riko-audio-source"] == "stream"
        assert r.headers.get("transfer-encoding") == "chunked"
        assert "content-length" not in r.headers
        est = float(r.headers["x-riko-audio-estimate-s"])
        assert est == vstream.estimate_seconds(speech_text(REPLY.split("] ", 1)[1]))
        assert est > 3.0
        it = r.iter_content(chunk_size=None)
        first = next(it)
        # the client has audio while breeze is still held mid-generation
        assert not breeze.gate.is_set() and not breeze.finished.is_set()
        assert first[:4] == b"RIFF" and first[8:12] == b"WAVE"
        assert first[4:8] == b"\xff\xff\xff\xff"   # breeze's max-length header, forwarded
        assert not cache_file(tmp_path).exists()  # nothing cached before a clean end
        breeze.gate.set()
        body = first + b"".join(it)
    assert breeze.finished.is_set()
    assert body == breeze.raw                     # byte-transparent forwarding
    # clean end: the cache file exists by the time the client saw the end
    cached = cache_file(tmp_path).read_bytes()
    assert cached == reencode_wav(breeze.raw)
    assert np.array_equal(pcm_of(cached), np.frombuffer(body[44:], dtype="<i2"))
    assert len(breeze.speech_requests) == 1
    assert len(hub.app.state.audio_flights) == 0


def test_stream_request_matches_plain_request(hub, breeze):
    """Same breeze request body (voice, emotion hint, input) as /audio."""
    res = chat(hub)
    assert hub.get(res["audio_stream_url"]).status_code == 200
    stream_req = breeze.speech_requests[-1]
    assert hub.tc.put("/api/personas/riko/voice", json={"style": "soft"}).status_code == 200
    assert hub.tc.put("/api/personas/riko/voice", json={"style": ""}).status_code == 200
    assert hub.tc.get(res["audio_url"]).status_code == 200   # new voice_version: synth again
    assert breeze.speech_requests[-1] == stream_req
    assert stream_req["response_format"] == "wav"
    assert stream_req["input"] == res["speech"]


# ── (b) the cache after a stream == the plain route's file ──────────────────

def test_cache_after_stream_equals_plain_route_file(tmp_path, fake_llm, breeze):
    live = LiveHub(make_app(tmp_path, fake_llm, breeze, sub="a"))
    try:
        res = chat(live)
        assert live.get(res["audio_stream_url"]).status_code == 200
    finally:
        live.stop()
    plain = TestClient(make_app(tmp_path, fake_llm, breeze, sub="b"))
    res_b = chat(plain)
    assert res_b["audio_url"] == res["audio_url"]
    r = plain.get(res_b["audio_url"])
    assert r.status_code == 200
    a_file = cache_file(tmp_path, sub="a").read_bytes()
    b_file = cache_file(tmp_path, sub="b").read_bytes()
    assert a_file == b_file == r.content


# ── (c) truncated breeze stream ─────────────────────────────────────────────

def test_truncated_breeze_stream_closes_early_and_caches_nothing(hub, breeze, tmp_path):
    res = chat(hub)
    breeze.truncate_after = 3
    got = b""
    with hub.get(res["audio_stream_url"], stream=True) as r:
        assert r.status_code == 200          # headers went out with the first chunk
        with pytest.raises(requests.exceptions.RequestException):
            for chunk in r.iter_content(chunk_size=None):
                got += chunk
    assert 0 < len(got) < len(breeze.raw)
    assert got == breeze.raw[:len(got)]
    audio_dir = tmp_path / "hubdata" / "audio"
    assert not cache_file(tmp_path).exists()
    assert list(audio_dir.glob("*.tmp")) == []
    wait_until(lambda: len(hub.app.state.audio_flights) == 0)
    # the key is free again: a later fetch synthesises afresh and caches
    breeze.truncate_after = None
    r = hub.get(res["audio_url"])
    assert r.status_code == 200 and r.content == reencode_wav(breeze.raw)
    assert len(breeze.speech_requests) == 2


def test_empty_or_failed_breeze_before_audio_maps_to_json_errors(hub, breeze, tmp_path):
    res = chat(hub)
    breeze.truncate_after = 0                # 200 headers, then closed with no audio
    r = hub.get(res["audio_stream_url"])
    assert r.status_code == 502 and "StreamTruncated" in r.json()["detail"]
    breeze.truncate_after = None
    breeze.fail_speech = True
    r = hub.get(res["audio_stream_url"])
    assert r.status_code == 502 and "500" in r.json()["detail"]
    assert not cache_file(tmp_path).exists()


# ── (d) single flight ───────────────────────────────────────────────────────

def test_plain_audio_during_stream_waits_and_makes_one_breeze_request(hub, breeze, tmp_path):
    res = chat(hub)
    breeze.hold = True
    out = {}
    with hub.get(res["audio_stream_url"], stream=True) as r:
        it = r.iter_content(chunk_size=None)
        first = next(it)

        def plain():
            out["r"] = hub.get(res["audio_url"])

        t = threading.Thread(target=plain)
        t.start()
        time.sleep(0.5)
        assert t.is_alive()                 # waiting on the in-flight stream
        assert len(breeze.speech_requests) == 1
        breeze.gate.set()
        body = first + b"".join(it)
        t.join(20)
    assert out["r"].status_code == 200
    assert out["r"].content == cache_file(tmp_path).read_bytes() == reencode_wav(body)
    assert len(breeze.speech_requests) == 1


def test_second_stream_joins_the_in_flight_one(hub, breeze):
    res = chat(hub)
    breeze.hold = True
    with hub.get(res["audio_stream_url"], stream=True) as r1:
        it1 = r1.iter_content(chunk_size=None)
        first1 = next(it1)
        with hub.get(res["audio_stream_url"], stream=True) as r2:
            assert r2.headers["x-riko-audio-source"] == "stream"
            it2 = r2.iter_content(chunk_size=None)
            first2 = next(it2)              # replayed from offset 0 (header first)
            assert first2[:4] == b"RIFF" and not breeze.gate.is_set()
            breeze.gate.set()
            body2 = first2 + b"".join(it2)
        body1 = first1 + b"".join(it1)
    assert body1 == body2 == breeze.raw
    assert len(breeze.speech_requests) == 1


def test_stream_during_plain_audio_waits_for_its_file(hub, breeze):
    res = chat(hub)
    breeze.hold = True
    out = {}
    t1 = threading.Thread(target=lambda: out.__setitem__("plain", hub.get(res["audio_url"])))
    t1.start()
    assert breeze.first_sent.wait(10)
    t2 = threading.Thread(target=lambda: out.__setitem__(
        "stream", hub.get(res["audio_stream_url"])))
    t2.start()
    time.sleep(0.4)
    assert t2.is_alive()
    breeze.gate.set()
    t1.join(20)
    t2.join(20)
    assert out["plain"].status_code == out["stream"].status_code == 200
    assert out["stream"].headers["x-riko-audio-source"] == "cache"
    assert out["stream"].content == out["plain"].content
    assert len(breeze.speech_requests) == 1


def test_client_disconnect_keeps_reading_breeze_and_caches(hub, breeze, tmp_path):
    res = chat(hub)
    breeze.hold = True
    breeze.delay_between = 0.05
    r = hub.get(res["audio_stream_url"], stream=True)
    next(r.iter_content(chunk_size=None))
    r.close()                                # the client goes away mid-stream
    breeze.gate.set()
    wait_until(lambda: cache_file(tmp_path).exists()
               and len(hub.app.state.audio_flights) == 0)
    assert cache_file(tmp_path).read_bytes() == reencode_wav(breeze.raw)
    # the desktop's /audio fallback is now a cache hit
    assert hub.get(res["audio_url"]).status_code == 200
    assert len(breeze.speech_requests) == 1


# ── (e) cache hit ───────────────────────────────────────────────────────────

def test_cache_hit_serves_the_file_with_exact_duration(hub, breeze, tmp_path):
    res = chat(hub)
    plain = hub.get(res["audio_url"])
    assert plain.status_code == 200
    r = hub.get(res["audio_stream_url"])
    assert r.status_code == 200
    assert r.headers["x-riko-audio-source"] == "cache"
    assert r.headers["content-type"].startswith("audio/wav")
    assert float(r.headers["x-riko-audio-estimate-s"]) == pytest.approx(1.0, abs=0.01)
    assert r.content == plain.content == cache_file(tmp_path).read_bytes()
    assert len(breeze.speech_requests) == 1


# ── unchanged 404 / 409 / 503 / retry behaviour ─────────────────────────────

def test_stream_404_409_503_like_plain(tmp_path, fake_llm, breeze):
    tc = TestClient(make_app(tmp_path, fake_llm, breeze))
    for path in ("/api/messages/999/audio", "/api/messages/999/audio/stream"):
        assert tc.get(path).status_code == 404
    chat(tc)
    for path in ("/api/messages/1/audio", "/api/messages/1/audio/stream"):
        assert tc.get(path).status_code == 404     # user message
    assert tc.put("/api/personas/riko/voice", json={"mode": "off"}).status_code == 200
    for path in ("/api/messages/2/audio", "/api/messages/2/audio/stream"):
        assert tc.get(path).status_code == 409
    assert breeze.speech_requests == []

    off = TestClient(make_app(tmp_path, fake_llm, None, sub="off"))
    res = chat(off)
    assert res["audio_url"] is None and res["audio_stream_url"] is None
    assert off.get("/api/messages/2/audio/stream").status_code == 503


def test_emote_only_message_is_409_on_stream(tmp_path, fake_llm, breeze):
    app = make_app(tmp_path, fake_llm, breeze)
    tc = TestClient(app)
    mid = app.state.store.add_message("riko", "assistant", "*waves*", "desktop")
    for suffix in ("", "/stream"):
        assert tc.get(f"/api/messages/{mid}/audio{suffix}").status_code == 409
    assert breeze.speech_requests == []


def test_stream_route_needs_the_hub_key(tmp_path, fake_llm, breeze):
    tc = TestClient(create_app(tmp_path / "hubdata", api_key="k",
                               llm_defaults={"base_url": fake_llm.base_url, "model": "auto"},
                               tts_defaults={"base_url": breeze.base_url}))
    assert tc.get("/api/messages/2/audio/stream").status_code == 401
    auth = {"Authorization": "Bear" + "er k"}
    assert tc.get("/api/messages/2/audio/stream", headers=auth).status_code == 404
    assert tc.get("/api/health").status_code == 200


def test_stream_busy_409_is_retried_before_audio(hub, breeze, tmp_path):
    res = chat(hub)
    breeze.busy_once = 1
    r = hub.get(res["audio_stream_url"])
    assert r.status_code == 200 and r.content == breeze.raw
    assert len(breeze.speech_requests) == 2
    assert cache_file(tmp_path).exists()


def test_stream_clone_404_reregisters_and_retries(hub, breeze, tmp_path):
    buf = io.BytesIO()
    sf.write(buf, np.zeros(16000 * 4, dtype="float32"), 16000, format="WAV")
    up = hub.tc.put("/api/personas/riko/voice/reference",
                    files={"file": ("clip.wav", buf.getvalue(), "audio/wav")},
                    data={"ref_text": "Exactly what she says."})
    assert up.status_code == 200, up.text
    assert hub.tc.put("/api/personas/riko/voice", json={"mode": "clone"}).status_code == 200
    vid = breeze.registrations[-1]
    breeze.saved_voices.discard(vid)         # breeze was reset
    res = chat(hub)
    r = hub.get(res["audio_stream_url"])
    assert r.status_code == 200 and r.content == breeze.raw
    assert [q.get("voice") for q in breeze.speech_requests] == [vid, vid]
    assert breeze.registrations[-1] == vid


# ── (f) audio_stream_url on chat / timer / touch results ────────────────────

def test_chat_audio_stream_url_presence(tmp_path, fake_llm, breeze):
    tc = TestClient(make_app(tmp_path, fake_llm, breeze))
    res = chat(tc)
    mid = res["message_ids"][1]
    assert res["audio_url"] == f"/api/messages/{mid}/audio"
    assert res["audio_stream_url"] == f"/api/messages/{mid}/audio/stream"
    quiet = tc.post("/api/chat", json={"text": "hi", "speak": False}).json()
    assert quiet["audio_url"] is None and quiet["audio_stream_url"] is None
    assert breeze.speech_requests == []      # chat never waits for audio


def timer_events(tc, ev_type):
    return [e for e in tc.get("/api/events?after=0").json()["events"] if e["type"] == ev_type]


@pytest.mark.parametrize("tts_on", [True, False])
def test_timer_turn_carries_audio_stream_url(tmp_path, breeze, tts_on):
    from datetime import UTC, datetime, timedelta
    llm = ScriptedLLM([
        call_step("timer", {"prompt": "tell the owner the tea is ready",
                            "time": "20 seconds", "label": "tea"}),
        {"content": "[happy] OK, I'll remind you."},
        {"content": "[happy] Your tea is ready!"},
    ])
    try:
        app = make_app(tmp_path, llm, breeze if tts_on else None,
                       tools_defaults={"searxng_url": ""})
        tc = TestClient(app)
        assert tc.post("/api/chat", json={"text": "tea timer for 20 seconds"}).status_code == 200
        sched = app.state.timer_scheduler
        sched.clock = lambda: datetime.now(UTC) + timedelta(seconds=60)
        assert sched.tick() == 1
        tf = timer_events(tc, "turn_finished")[-1]
        fired = timer_events(tc, "timer_fired")[-1]
    finally:
        llm.stop()
    assert tf["origin"] == "timer"
    for ev in (tf, fired):
        if tts_on:
            assert ev["audio_url"] == f"/api/messages/{tf['message_id']}/audio"
            assert ev["audio_stream_url"] == ev["audio_url"] + "/stream"
        else:
            assert ev["audio_url"] is None and ev["audio_stream_url"] is None


@pytest.mark.parametrize("tts_on", [True, False])
def test_touch_reply_carries_audio_stream_url(tmp_path, fake_llm, breeze, tts_on):
    tc = TestClient(make_app(tmp_path, fake_llm, breeze if tts_on else None))
    assert tc.put("/api/settings", json={"touch": {"mode": "chatty", "cooldown_s": 0}}
                  ).status_code == 200
    r = tc.post("/api/touch", json={"kind": "pat", "source": "desktop"}).json()
    assert r["spoke"] is True
    if tts_on:
        assert r["audio_url"].startswith("/api/messages/")
        assert r["audio_stream_url"] == r["audio_url"] + "/stream"
    else:
        assert r["audio_url"] is None and r["audio_stream_url"] is None
    # fast path (grab never speaks): both null
    g = tc.post("/api/touch", json={"kind": "grab", "source": "desktop"}).json()
    assert g["audio_url"] is None and g["audio_stream_url"] is None


def test_estimate_seconds_calibration():
    # a 253-char reply measured 15.0-15.6 s live
    assert 14.0 <= vstream.estimate_seconds("x" * 253) <= 16.5
    assert vstream.estimate_seconds("") == vstream.MIN_ESTIMATE_S
