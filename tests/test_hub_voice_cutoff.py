"""Voice cut-off recovery wiring (docs/VOICE_STREAM.md VS3, round VS3-B).

The reply-1123 fixture (tests/test_hub_cutoff.py): 379 spoken chars, expected
~23 s, Breeze produced 13.12 s with the `thinking` style hint. The fake
Breeze here follows test_hub_voice_stream.py's StreamingBreeze but answers
PER REQUEST: the fixture text WITH the thinking hint comes out cut at
CUT_SECONDS, a remainder request (no hint) gets the full-length clip. The
fake ASR is the duck-typed client from test_hub_cutoff, injected via
app.state.asr_client. Audio is real-duration sine WAVs (numpy writes them
instantly; the fake streams them over localhost as fast as the socket goes),
so the suspect ratios are the measured ones without any wall-clock wait.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hub import voice_stream as vstream
from hub.speech import SPEECH_RULES_VERSION
from hub.voice import reencode_wav
from test_hub_brain import FakeHubLLM
from test_hub_cutoff import (CUT_SECONDS, EXPECTED_REMAINDER, HEALTHY_SECONDS,
                             SPOKEN, TRANSCRIPT, FakeAsr)
from test_hub_voice_stream import (LiveHub, chat, make_app, split_chunks,
                                   stream_wav)

HINT = "slow, thoughtful, musing"        # emotion.tts_hint("thinking")
FULL_SECONDS = HEALTHY_SECONDS[0]        # 21.84 s — the same text, no cut


def cache_file(tmp_path, mid=2, sub="hubdata"):
    return tmp_path / sub / "audio" / f"{mid}-v1-r{SPEECH_RULES_VERSION}-thinking.wav"


class CutoffBreeze:
    """StreamingBreeze stand-in that answers per request body: a request
    whose instructions carry the thinking HINT gets the cut clip, any other
    request (the remainder, which goes out without the hint) gets the full
    clip. `remainder_short` makes even the hint-less clip short (the
    at-most-one-recovery case); `fail_second` 500s the second request."""

    def __init__(self, remainder_short=False, fail_second=False):
        self.cut_raw = stream_wav(CUT_SECONDS)
        self.full_raw = stream_wav(FULL_SECONDS)
        self.remainder_short = remainder_short
        self.fail_second = fail_second
        self.speech_requests = []
        self.n_requests = 0
        self.hold = False
        self.gate = threading.Event()
        self.first_sent = threading.Event()
        self.finished = threading.Event()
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

            def do_POST(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path != "/v1/audio/speech":
                    return self._json({"detail": "not found"}, 404)
                body = json.loads(raw or b"{}")
                outer.speech_requests.append(body)
                outer.n_requests += 1
                if outer.fail_second and outer.n_requests == 2:
                    return self._json({"detail": "boom"}, 500)
                hinted = HINT in str(body.get("instructions") or "")
                raw_out = outer.cut_raw if hinted or outer.remainder_short \
                    else outer.full_raw
                chunks = split_chunks(raw_out)
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                for i, chunk in enumerate(chunks):
                    self._chunk(chunk)
                    if i == 0:
                        outer.first_sent.set()
                        if outer.hold:
                            outer.gate.wait(15.0)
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


@pytest.fixture
def breeze():
    server = CutoffBreeze()
    yield server
    server.stop()


@pytest.fixture
def fake_llm():
    server = FakeHubLLM(reply="[thinking] " + SPOKEN)
    yield server
    server.stop()


@pytest.fixture
def hub(tmp_path, fake_llm, breeze):
    live = LiveHub(make_app(tmp_path, fake_llm, breeze))
    yield live
    live.stop()


# ── (a)+(b) streamed route: one response, joined cache ──────────────────────

def test_streamed_route_appends_remainder_to_same_response(hub, breeze, tmp_path):
    hub.app.state.asr_client = FakeAsr(TRANSCRIPT)
    res = chat(hub)
    breeze.hold = True
    with hub.get(res["audio_stream_url"], stream=True) as r:
        assert r.status_code == 200
        it = r.iter_content(chunk_size=None)
        first = next(it)
        # the client has audio while breeze is still held mid-generation
        assert not breeze.gate.is_set() and not breeze.finished.is_set()
        assert first[:4] == b"RIFF" and first[4:8] == b"\xff\xff\xff\xff"
        assert not cache_file(tmp_path).exists()   # nothing cached before the clean end
        breeze.gate.set()
        body = first + b"".join(it)
    # first part + remainder in ONE response, header transparent
    assert body == breeze.cut_raw + breeze.full_raw[44:]
    # the cache file is the joined clip (re-encoded, proper header)
    cached = cache_file(tmp_path).read_bytes()
    assert cached == reencode_wav(body)
    assert vstream.wav_seconds(cache_file(tmp_path)) == \
        pytest.approx(CUT_SECONDS + FULL_SECONDS, abs=0.05)
    assert len(breeze.speech_requests) == 2
    assert len(hub.app.state.audio_flights) == 0


# ── (c) blocking /audio and POST /api/tts recover too ───────────────────────

def test_blocking_audio_and_tts_recover(tmp_path, fake_llm, breeze):
    tc = LiveHub(make_app(tmp_path, fake_llm, breeze))
    try:
        tc.app.state.asr_client = FakeAsr(TRANSCRIPT)
        res = chat(tc)
        r = tc.get(res["audio_url"])
        assert r.status_code == 200
        assert vstream.wav_bytes_seconds(r.content) == \
            pytest.approx(CUT_SECONDS + FULL_SECONDS, abs=0.05)
        assert r.content == cache_file(tmp_path).read_bytes()
        assert len(breeze.speech_requests) == 2
        r2 = tc.tc.post("/api/tts", json={"text": SPOKEN, "emotion": "thinking"})
        assert r2.status_code == 200
        assert vstream.wav_bytes_seconds(r2.content) == \
            pytest.approx(CUT_SECONDS + FULL_SECONDS, abs=0.05)
        assert len(breeze.speech_requests) == 4   # /api/tts never caches
    finally:
        tc.stop()


# ── (d) a healthy clip triggers no ASR call and no second request ───────────

def test_healthy_clip_no_asr_no_second_request(tmp_path, fake_llm, breeze):
    llm = FakeHubLLM(reply=SPOKEN)               # no emotion tag -> no hint
    try:
        tc = LiveHub(make_app(tmp_path, llm, breeze))
        try:
            tc.app.state.asr_client = FakeAsr(TRANSCRIPT)
            res = chat(tc)
            r = tc.get(res["audio_url"])
            assert r.status_code == 200
            assert r.content == reencode_wav(breeze.full_raw)
            assert tc.app.state.asr_client.calls == 0
            assert len(breeze.speech_requests) == 1
        finally:
            tc.stop()
    finally:
        llm.stop()


# ── (e) ASR says complete -> no second request ──────────────────────────────

def test_asr_complete_means_no_resynthesis(hub, breeze, tmp_path):
    hub.app.state.asr_client = FakeAsr(SPOKEN)   # transcript reaches the end
    res = chat(hub)
    r = hub.get(res["audio_url"])
    assert r.status_code == 200
    assert r.content == reencode_wav(breeze.cut_raw)
    assert hub.app.state.asr_client.calls == 1
    assert len(breeze.speech_requests) == 1


# ── (f) ASR disabled or erroring -> today's behaviour, no crash ─────────────

def test_asr_disabled_keeps_first_take(tmp_path, fake_llm, breeze):
    tc = LiveHub(make_app(tmp_path, fake_llm, breeze))
    try:
        tc.app.state.asr_client = None
        res = chat(tc)
        r = tc.get(res["audio_url"])
        assert r.status_code == 200
        assert r.content == reencode_wav(breeze.cut_raw)
        assert len(breeze.speech_requests) == 1
    finally:
        tc.stop()


def test_asr_erroring_stream_still_caches_first_take(hub, breeze, tmp_path):
    class BoomAsr:
        enabled = True

        def transcribe(self, wav_bytes):
            raise RuntimeError("asr exploded")

    hub.app.state.asr_client = BoomAsr()
    res = chat(hub)
    r = hub.get(res["audio_stream_url"])
    assert r.status_code == 200
    assert r.content == breeze.cut_raw           # first take, clean end
    assert cache_file(tmp_path).read_bytes() == reencode_wav(breeze.cut_raw)
    assert len(hub.app.state.audio_flights) == 0


# ── (g) at most one recovery per reply ──────────────────────────────────────

def test_at_most_one_recovery(tmp_path, fake_llm):
    breeze = CutoffBreeze(remainder_short=True)  # even the hint-less clip is short
    try:
        tc = LiveHub(make_app(tmp_path, fake_llm, breeze))
        try:
            tc.app.state.asr_client = FakeAsr(TRANSCRIPT)
            res = chat(tc)
            r = tc.get(res["audio_url"])
            assert r.status_code == 200
            # kept anyway: cut take + the (still short) remainder, once
            assert vstream.wav_bytes_seconds(r.content) == \
                pytest.approx(2 * CUT_SECONDS, abs=0.05)
            assert len(breeze.speech_requests) == 2
        finally:
            tc.stop()
    finally:
        breeze.stop()


# ── (h) the remainder request: no hint, same voice/seed, remainder text ─────

def test_remainder_request_carries_no_hint_same_seed(hub, breeze):
    hub.app.state.asr_client = FakeAsr(TRANSCRIPT)
    res = chat(hub)
    breeze.hold = True
    with hub.get(res["audio_stream_url"], stream=True) as r:
        it = r.iter_content(chunk_size=None)
        next(it)
        breeze.gate.set()
        b"".join(it)
    first, rest = breeze.speech_requests
    assert HINT in first["instructions"]
    assert HINT not in rest["instructions"]          # no style hint on the remainder
    assert rest["input"] == EXPECTED_REMAINDER
    assert rest["seed"] == first["seed"]
    assert rest.get("cfg_scale") == first.get("cfg_scale")
    assert rest.get("voice") == first.get("voice")


# ── (i) an exception inside the extend hook still caches the first take ─────

def test_extend_exception_caches_first_take(tmp_path, fake_llm):
    breeze = CutoffBreeze(fail_second=True)          # the remainder request 500s
    try:
        tc = LiveHub(make_app(tmp_path, fake_llm, breeze))
        try:
            tc.app.state.asr_client = FakeAsr(TRANSCRIPT)
            res = chat(tc)
            r = tc.get(res["audio_stream_url"])
            assert r.status_code == 200
            assert r.content == breeze.cut_raw       # clean end with the first take
            assert cache_file(tmp_path).read_bytes() == reencode_wav(breeze.cut_raw)
            assert len(tc.app.state.audio_flights) == 0
        finally:
            tc.stop()
    finally:
        breeze.stop()