"""Streamed hub voice, desktop side (docs/VOICE_STREAM.md VS2).

- the fallback matrix in Session._speak (no field / no page / error before
  the first byte -> blocking /audio; error after it -> 'failed', never a
  second playback), and audio_stream_url threaded through every caller;
- hub_client.open_audio_stream against a real local streaming server;
- the viewer's /stream/<token> route: the page gets the bytes as they
  arrive, the tee file equals the streamed bytes, a broken hub stream is a
  failed load (no clean chunked end) and play_stream reports 'failed';
- the page-ended timeout: estimate + slack, extended while bytes arrive.
No audio devices, no browser: the 'page' is a thread polling /next.
"""
import json
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests

from conftest import free_port, make_cfg
from riko import hub_client, session, viewer, voice_stream


# ── helpers ───────────────────────────────────────────────────────────────

def wav_header(rate=24000, data_len=0xFFFFFFFF - 36):
    """A streamed-style WAV header: max-length RIFF/data size fields."""
    byte_rate = rate * 2
    return (b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, byte_rate, 2, 16)
            + b"data" + struct.pack("<I", data_len))


def pcm(seconds, rate=24000, value=1000):
    return struct.pack("<h", value) * int(seconds * rate)


def make_stream(chunks, delay=0.0, fail_after=None, estimate=1.0,
                content_type="audio/wav"):
    """A HubAudioStream whose first chunk is chunks[0]; the rest are yielded
    with `delay` between them; raises after `fail_after` more chunks."""
    closed = threading.Event()

    def rest():
        for i, c in enumerate(chunks[1:]):
            if fail_after is not None and i >= fail_after:
                raise requests.exceptions.ChunkedEncodingError("truncated body")
            if delay:
                time.sleep(delay)
            if closed.is_set():
                return
            yield c
    s = voice_stream.HubAudioStream(chunks[0], rest(), content_type, estimate, closed.set)
    s.closed = closed
    return s


class FakePage:
    """Polls /next like the page; GETs a clip's stream URL in its own thread
    (polling keeps going, so page_open() stays true) and POSTs /done."""

    def __init__(self, base, report="auto"):
        self.base = base
        self.report = report          # auto | ended | never
        self.events = []
        self.clips = []
        self.received = {}            # clip url -> bytes
        self.read_error = {}          # clip url -> exception name
        self.first_byte_at = {}
        self.last_byte_at = {}
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 5
        while not viewer.page_open() and time.monotonic() < deadline:
            time.sleep(0.02)

    def _loop(self):
        while not self.stop.is_set():
            try:
                r = requests.get(f"{self.base}/next?r=1", timeout=5).json()
            except requests.RequestException:
                time.sleep(0.05)
                continue
            self.events += r["events"]
            if r["audio"]:
                self.clips.append(r["audio"])
                threading.Thread(target=self._play, args=(r["audio"],), daemon=True).start()
            time.sleep(0.04)

    def _play(self, clip):
        buf = bytearray()
        reason = "ended"
        try:
            with requests.get(f"{self.base}/{clip}", stream=True, timeout=10) as r:
                assert r.status_code == 200, r.status_code
                for c in r.iter_content(chunk_size=None):
                    if c:
                        if clip not in self.first_byte_at:
                            self.first_byte_at[clip] = time.monotonic()
                        self.last_byte_at[clip] = time.monotonic()
                        buf += c
        except Exception as e:  # noqa: BLE001 — truncated = the element's 'error'
            self.read_error[clip] = type(e).__name__
            reason = "error"
        self.received[clip] = bytes(buf)
        if self.report == "never":
            return
        if self.report == "ended":
            reason = "ended"
        requests.post(f"{self.base}/done", data=json.dumps({"reason": reason, "clip": clip}),
                      headers={"Content-Type": "application/json"}, timeout=5)

    def close(self):
        self.stop.set()
        self.thread.join(2)


@pytest.fixture
def viewer_env(monkeypatch, fake_hub, tmp_path):
    port = free_port()
    monkeypatch.setenv("RIKO_PORT", str(port))
    monkeypatch.setenv("RIKO_AVATAR_CACHE", str(tmp_path / "avatars"))
    cfg = make_cfg(fake_hub.url)
    server = viewer.start(cfg)
    hub_client.connect(cfg)
    # tee files go to a tmp "client/audio", never the checkout
    monkeypatch.setattr(viewer, "ROOT", tmp_path)
    base = f"http://127.0.0.1:{port}"
    requests.get(f"{base}/next", timeout=5)
    pages = []

    def page(report="auto"):
        p = FakePage(base, report)
        pages.append(p)
        return p
    yield base, page, tmp_path
    for p in pages:
        p.close()
    server.shutdown()
    server.server_close()


# ── pure helpers ──────────────────────────────────────────────────────────

def test_wav_layout_reads_byte_rate_and_data_offset():
    h = wav_header()
    assert voice_stream.wav_layout(h) == (48000, 44)
    assert voice_stream.wav_layout(h[:30]) is None          # not all there yet
    assert voice_stream.wav_layout(b"ID3\x04" + b"\0" * 60) is None   # mp3
    # a LIST chunk before data is walked over
    lst = b"LIST" + struct.pack("<I", 6) + b"abcdef"
    h2 = h[:36] + lst + h[36:]
    assert voice_stream.wav_layout(h2) == (48000, 44 + 14)


def test_parse_estimate():
    assert voice_stream.parse_estimate("15.6") == 15.6
    for bad in (None, "", "x", "-1", "0", "inf", "nan"):
        assert voice_stream.parse_estimate(bad) is None, bad


def test_page_deadline_is_estimate_plus_slack_without_news():
    assert voice_stream.page_deadline(100.0, 15.0, slack=10) == 125.0


def test_page_deadline_extends_while_bytes_arrive():
    # estimate 5 s, but bytes still arrived at t=+40 (long reply, slow box)
    assert voice_stream.page_deadline(100.0, 5.0, last_byte_at=140.0, slack=10) == 150.0
    # and never before the audio actually received could have played out
    assert voice_stream.page_deadline(100.0, 5.0, last_byte_at=104.0,
                                      received_audio_s=60.0, slack=10) == 170.0


# ── hub_client.open_audio_stream + open_hub_stream ────────────────────────

class _StreamHub(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    mode = "ok"
    seen_auth = []
    body_chunks = [wav_header(), pcm(0.05), pcm(0.05)]

    def do_GET(self):
        type(self).seen_auth.append(self.headers.get("Authorization"))
        if self.mode == "503":
            body = b'{"detail": "tts unreachable"}'
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html" if self.mode == "html" else "audio/wav")
        self.send_header("X-Riko-Audio-Estimate-S", "3.5")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if self.mode == "empty":
            self.wfile.write(b"0\r\n\r\n")
            return
        for c in self.body_chunks:
            self.wfile.write(b"%x\r\n" % len(c) + c + b"\r\n")
            self.wfile.flush()
            time.sleep(0.05)
        self.wfile.write(b"0\r\n\r\n")

    def log_message(self, *a):
        pass


@pytest.fixture
def stream_hub():
    port = free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), _StreamHub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    _StreamHub.mode = "ok"
    _StreamHub.seen_auth = []
    yield hub_client.HubClient(f"http://127.0.0.1:{port}", api_key="k123")
    srv.shutdown()
    srv.server_close()


def test_open_hub_stream_reads_first_byte_and_estimate(stream_hub):
    s = voice_stream.open_hub_stream(stream_hub, "/api/messages/7/audio/stream")
    assert s.first == wav_header()
    assert s.estimate_s == 3.5
    assert s.content_type == "audio/wav"
    rest = b"".join(s.chunks)
    assert rest == pcm(0.05) * 2
    s.close()
    assert _StreamHub.seen_auth == ["Bearer k123"]   # the key rides the header


@pytest.mark.parametrize("mode", ["503", "empty", "html"])
def test_open_hub_stream_raises_before_the_first_byte(stream_hub, mode):
    _StreamHub.mode = mode
    with pytest.raises(Exception):
        voice_stream.open_hub_stream(stream_hub, "/api/messages/7/audio/stream")


def test_open_audio_stream_uses_split_timeouts(monkeypatch):
    seen = {}
    hc = hub_client.HubClient("http://127.0.0.1:9", api_key="k")

    def fake_call(method, path, timeout=None, **kw):
        seen.update(method=method, path=path, timeout=timeout, **kw)
        return "resp"
    monkeypatch.setattr(hc, "_call", fake_call)
    assert hc.open_audio_stream("/api/messages/1/audio/stream") == "resp"
    assert seen["stream"] is True
    connect, read = seen["timeout"]
    assert connect <= 10 and read < hub_client.AUDIO_TIMEOUT


# ── viewer.play_stream + /stream/<token> ──────────────────────────────────

def test_stream_reaches_the_page_progressively_and_tee_equals_bytes(viewer_env):
    base, page, root = viewer_env
    p = page()
    chunks = [wav_header()[:20], wav_header()[20:]] + [pcm(0.1)] * 6
    stream = make_stream(chunks, delay=0.15, estimate=0.7)
    t0 = time.monotonic()
    result = viewer.play_stream(stream, "hello there", emotion="happy", actions=[])
    assert result == "ended"
    clip = p.clips[-1]
    assert clip.startswith("stream/")
    want = b"".join(chunks)
    assert p.received[clip] == want
    # progressive: the page had its first byte long before the hub finished
    assert p.first_byte_at[clip] - t0 < 0.5
    assert p.last_byte_at[clip] - p.first_byte_at[clip] > 0.5
    # the tee file holds exactly the streamed bytes
    tees = list((root / "client" / "audio").glob("stream-*.wav"))
    assert len(tees) == 1 and tees[0].read_bytes() == want
    say = [e for e in p.events if e["type"] == "say"][-1]
    assert say == {"type": "say", "text": "hello there", "seconds": 0.7,
                   "emotion": "happy", "actions": []}
    # one-time token: gone after the play
    assert requests.get(f"{base}/{clip}", timeout=5).status_code == 404


def test_stream_token_never_carries_the_hub_key(viewer_env):
    _base, page, _root = viewer_env
    p = page()
    viewer.play_stream(make_stream([wav_header(), pcm(0.05)], estimate=0.5), "x")
    clip = p.clips[-1]
    assert "k123" not in clip and "api" not in clip and "Bearer" not in clip


def test_say_falls_back_to_a_text_estimate_without_the_header(viewer_env):
    _base, page, _root = viewer_env
    p = page()
    text = "a" * 150
    viewer.play_stream(make_stream([wav_header(), pcm(0.05)], estimate=None), text)
    say = [e for e in p.events if e["type"] == "say"][-1]
    assert say["seconds"] == pytest.approx(10.0)


def test_error_after_first_byte_is_failed_and_a_failed_load(viewer_env):
    _base, page, _root = viewer_env
    p = page()
    chunks = [wav_header(), pcm(0.1), pcm(0.1), pcm(0.1)]
    stream = make_stream(chunks, delay=0.1, fail_after=1, estimate=0.5)
    assert viewer.play_stream(stream, "oops") == "failed"
    clip = p.clips[-1]
    # the browser saw a broken chunked body (no clean end), not 'ended'
    assert clip in p.read_error
    assert p.received[clip] == wav_header() + pcm(0.1)


def test_error_after_first_byte_is_failed_even_if_the_page_says_ended(viewer_env):
    _base, page, _root = viewer_env
    page(report="ended")
    stream = make_stream([wav_header(), pcm(0.1), pcm(0.1)], delay=0.05,
                         fail_after=1, estimate=0.3)
    assert viewer.play_stream(stream, "oops") == "failed"


class _FakeClock:
    """A time.monotonic() that only moves when the test advances it.

    The real-time version of test_timeout_extends_while_bytes_are_still_arriving
    flaked in the full suite: under in-process GIL contention a 0.2 s chunk
    gap stretches (measured up to ~2 s with 8 busy threads), bytes 'stop' for
    longer than PAGE_SLACK_S, and play_stream times out EARLY — which is what
    page_deadline is designed to do, so no real-time slack/delay ratio can be
    made safe. With a fake clock the deadline arithmetic is deterministic at
    any load; only the test's wall-clock duration varies.
    """

    def __init__(self):
        self._t = 0.0
        self._lock = threading.Lock()

    def now(self):
        with self._lock:
            return self._t

    def advance(self, dt):
        with self._lock:
            self._t += dt

    def as_module(self):
        clock = self

        class _TimeProxy:
            def __getattr__(self, name):    # time.time(), time.sleep(), ... stay real
                return getattr(time, name)

            def monotonic(self):
                return clock.now()

        return _TimeProxy()


def test_timeout_extends_while_bytes_are_still_arriving(viewer_env, monkeypatch):
    _base, page, _root = viewer_env
    page(report="never")
    monkeypatch.setattr(voice_stream, "PAGE_SLACK_S", 0.4)

    clock = _FakeClock()
    fake_time = clock.as_module()
    monkeypatch.setattr(voice_stream, "time", fake_time)   # StreamClip stamps,
    monkeypatch.setattr(viewer, "time", fake_time)         # play_stream's wait

    # see the clip play_stream builds, so the test can watch pump progress
    clips = []
    real_clip = voice_stream.StreamClip

    class _SpyClip(real_clip):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            clips.append(self)

    monkeypatch.setattr(voice_stream, "StreamClip", _SpyClip)

    # estimate 0.1 s + 0.4 s slack = 0.5 s, but bytes keep coming until fake
    # t = 1.6 s: 8 chunks the pump may only yield once the clock reaches them
    gap, chunk = 0.2, b"\0\0" * 10
    n = 8

    def timed_chunks():
        for i in range(1, n + 1):
            while clock.now() < gap * i:          # real wait for a clock step
                time.sleep(0.01)
            yield chunk
    stream = voice_stream.HubAudioStream(wav_header(), timed_chunks(),
                                         "audio/wav", 0.1, None)

    out = []
    worker = threading.Thread(
        target=lambda: out.append((viewer.play_stream(stream, "long"), clock.now())),
        daemon=True)
    worker.start()

    def wait_until(cond, limit=20.0):             # real-clock bound: slow != stuck
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.01)
        return False

    assert wait_until(lambda: bool(clips), 10.0), "play_stream never built a clip"
    clip = clips[0]
    assert wait_until(lambda: clip.byte_count >= 44), "pump never started"
    # advance the fake clock at a fixed 1 fake s per real s and wait for the
    # pump after each step, so a stalled pump only slows the test — the clock
    # never runs far enough ahead of the bytes for the slack to expire
    # mid-stream. Each chunk lands at fake t in [0.2i, 0.2i + 0.05].
    for i in range(1, n + 1):
        while clock.now() < gap * i - 1e-9:
            clock.advance(0.05)
            time.sleep(0.05)
        clock.advance(0.05)
        assert wait_until(lambda c=i: clip.byte_count >= 44 + 20 * c), \
            f"chunk {i} never reached the pump"
    assert clip.byte_count == 44 + 20 * n      # every byte flowed

    # bytes are over: let the clock run on (1 fake s per real s) until the
    # wait gives up; the last byte sits at ~1.6 fake s, so ~0.4 fake s to go
    end = time.monotonic() + 30.0
    while not out and time.monotonic() < end:
        clock.advance(0.05)
        time.sleep(0.05)
    assert out, "play_stream never returned"
    result, fake_return = out[0]
    assert result == "timeout"
    # the wait rode the LAST byte + slack (>= 2.0 fake s), not estimate+slack
    # (which the 0.1 s estimate alone would have given at 0.5 fake s)
    assert fake_return >= 1.6 + 0.4, fake_return
    assert fake_return < 1.6 + 0.4 + 0.5, fake_return


def test_timeout_without_news_is_estimate_plus_slack(viewer_env, monkeypatch):
    _base, page, _root = viewer_env
    page(report="never")
    monkeypatch.setattr(voice_stream, "PAGE_SLACK_S", 0.3)
    stream = make_stream([wav_header(), pcm(0.01)], estimate=0.4)
    t0 = time.monotonic()
    assert viewer.play_stream(stream, "short") == "timeout"
    assert 0.6 <= time.monotonic() - t0 < 1.5


def test_stop_page_clip_stops_a_stream_and_closes_the_hub_side(viewer_env):
    _base, page, _root = viewer_env
    page(report="never")
    stream = make_stream([wav_header()] + [pcm(0.1)] * 50, delay=0.1, estimate=5)
    threading.Timer(0.5, viewer.stop_page_clip).start()
    assert viewer.play_stream(stream, "cut me") == "stopped"
    assert stream.closed.wait(2)


def test_no_page_drains_the_stream_to_the_speakers(viewer_env, monkeypatch):
    played = []
    monkeypatch.setattr(viewer, "page_open", lambda: False)

    class FakeSd:
        def play(self, data, rate):
            played.append((len(data), rate))

        def wait(self):
            pass
    monkeypatch.setattr(viewer, "sd", FakeSd())
    hdr = wav_header(data_len=len(pcm(0.2)))
    stream = make_stream([hdr, pcm(0.1), pcm(0.1)], delay=0.02, estimate=0.2)
    assert viewer.play_stream(stream, "speakers") == "ended"
    assert played == [(4800, 24000)]


def test_tee_files_are_pruned(viewer_env):
    _base, _page, root = viewer_env
    audio = root / "client" / "audio"
    audio.mkdir(parents=True, exist_ok=True)
    for i in range(20):
        f = audio / f"stream-{i}-1-aa.wav"
        f.write_bytes(b"x")
        t = time.time() - 100 + i
        import os
        os.utime(f, (t, t))
    (audio / "riko.wav").write_bytes(b"keep")
    path = viewer._stream_tee_path("audio/wav")
    assert path.name.startswith("stream-") and path.suffix == ".wav"
    left = sorted(p.name for p in audio.glob("stream-*"))
    assert len(left) == 11 and "stream-19-1-aa.wav" in left
    assert (audio / "riko.wav").exists()
    assert viewer._stream_tee_path("audio/mpeg").suffix == ".mp3"


# ── Session._speak fallback matrix ────────────────────────────────────────

class _Hub:
    def __init__(self, open_result=None, open_error=None):
        self.open_result = open_result
        self.open_error = open_error
        self.calls = []

    def open_audio_stream(self, url):
        self.calls.append(("stream", url))
        if self.open_error:
            raise self.open_error
        return self.open_result

    def get_audio(self, url):
        self.calls.append(("audio", url))
        return b"WAV"


class _Resp:
    """requests.Response stand-in for open_audio_stream."""

    def __init__(self, chunks, headers=None, fail_after=None):
        self.headers = {"Content-Type": "audio/wav", "X-Riko-Audio-Estimate-S": "2.0",
                        **(headers or {})}
        self._chunks = chunks
        self._fail_after = fail_after
        self.closed = False

    def iter_content(self, chunk_size=None):
        for i, c in enumerate(self._chunks):
            if self._fail_after is not None and i >= self._fail_after:
                raise requests.exceptions.ChunkedEncodingError("Connection broken")
            yield c

    def close(self):
        self.closed = True


@pytest.fixture
def speak_env(monkeypatch):
    plays = []
    monkeypatch.setattr(hub_client, "active_persona", lambda: {"name": "Riko"})
    monkeypatch.setattr(viewer, "emit", lambda *a, **k: None)
    monkeypatch.setattr(viewer, "page_open", lambda: True)
    monkeypatch.setattr(session.tts, "from_hub_audio", lambda b: "/tmp/fake.wav")

    def fake_play(wav, text=None, emotion="neutral", actions=None):
        plays.append(("play", wav))
        return "ended"

    def fake_play_stream(stream, text=None, emotion="neutral", actions=None):
        # drain like the viewer pump does: errors after byte 1 = 'failed'
        data = bytearray(stream.first)
        try:
            for c in stream.chunks:
                data += c
            result = "ended"
        except Exception:  # noqa: BLE001
            result = "failed"
        stream.close()
        plays.append(("stream", bytes(data), result))
        return result
    monkeypatch.setattr(viewer, "play", fake_play)
    monkeypatch.setattr(viewer, "play_stream", fake_play_stream)

    def make(hub):
        s = object.__new__(session.Session)
        s.cfg = {"tts": "hub"}
        s.hub = hub
        s._hub_audio_down = False
        s._hub_stream_down = False
        s._spoke_last_turn = False
        s._vad = None
        s.on_speak = None
        return s
    return make, plays


AU = "/api/messages/5/audio"
SU = "/api/messages/5/audio/stream"


def test_matrix_no_field_uses_the_blocking_path(speak_env):
    make, plays = speak_env
    hub = _Hub()
    make(hub)._speak("hi", audio_url=AU)
    assert hub.calls == [("audio", AU)]
    assert plays == [("play", "/tmp/fake.wav")]


def test_matrix_no_page_uses_the_blocking_path(speak_env, monkeypatch):
    make, plays = speak_env
    monkeypatch.setattr(viewer, "page_open", lambda: False)
    hub = _Hub(open_result=_Resp([b"RIFF"]))
    make(hub)._speak("hi", audio_url=AU, audio_stream_url=SU)
    assert hub.calls == [("audio", AU)]
    assert plays == [("play", "/tmp/fake.wav")]


@pytest.mark.parametrize("case", ["hub_error", "unreachable", "empty", "read_error"])
def test_matrix_error_before_first_byte_falls_back_once(speak_env, case):
    make, plays = speak_env
    if case == "hub_error":
        hub = _Hub(open_error=hub_client.HubError("503", status=503))
    elif case == "unreachable":
        hub = _Hub(open_error=hub_client.HubUnreachable("down"))
    elif case == "empty":
        hub = _Hub(open_result=_Resp([]))
    else:
        hub = _Hub(open_result=_Resp([b"RIFF"], fail_after=0))
    make(hub)._speak("hi", audio_url=AU, audio_stream_url=SU)
    assert hub.calls == [("stream", SU), ("audio", AU)]
    assert plays == [("play", "/tmp/fake.wav")]
    if hub.open_result is not None:
        assert hub.open_result.closed


def test_matrix_error_after_first_byte_is_failed_and_never_replayed(speak_env):
    make, plays = speak_env
    resp = _Resp([b"RIFF", b"more", b"never"], fail_after=2)
    hub = _Hub(open_result=resp)
    after = []
    make(hub)._speak("hi", audio_url=AU, audio_stream_url=SU,
                     after_speech=lambda: after.append(1))
    assert hub.calls == [("stream", SU)]          # no /audio fallback
    assert plays == [("stream", b"RIFFmore", "failed")]
    assert after == [1]
    assert resp.closed


def test_matrix_stream_ok_plays_streamed_with_duck_and_vad_tail(speak_env):
    make, plays = speak_env
    resp = _Resp([b"RIFF", b"data"])
    hub = _Hub(open_result=resp)
    s = make(hub)
    ducks, tails = [], []
    s.on_speak = ducks.append

    class Vad:
        def tail(self):
            tails.append(1)
    s._vad = Vad()
    s._speak("hi", audio_url=AU, audio_stream_url=SU)
    assert hub.calls == [("stream", SU)]
    assert plays == [("stream", b"RIFFdata", "ended")]
    assert ducks == [True, False]
    assert tails == [1]
    assert s._spoke_last_turn is True


def test_matrix_tts_not_hub_ignores_the_stream(speak_env, monkeypatch):
    make, plays = speak_env
    hub = _Hub(open_result=_Resp([b"RIFF"]))
    s = make(hub)
    s.cfg = {"tts": "none"}
    monkeypatch.setattr(session.tts, "speak", lambda *a, **k: None)
    s._speak("hi", audio_url=AU, audio_stream_url=SU)
    assert hub.calls == []
    assert plays == [("play", None)]


# ── audio_stream_url threaded through every caller ────────────────────────

def _capture_speak(monkeypatch, s):
    got = []
    monkeypatch.setattr(s, "_speak", lambda *a, **k: got.append(k))
    return got


def test_touch_reply_threads_audio_stream_url(monkeypatch):
    s = object.__new__(session.Session)
    got = _capture_speak(monkeypatch, s)
    s.play_touch({"reacted": True, "text": "eek", "audio_url": AU, "audio_stream_url": SU})
    assert got[0]["audio_stream_url"] == SU and got[0]["audio_url"] == AU


def test_timer_turn_threads_audio_stream_url(monkeypatch):
    s = object.__new__(session.Session)
    got = _capture_speak(monkeypatch, s)
    monkeypatch.setattr(s, "_new_turn", lambda: None, raising=False)
    s._turn("timer", {"reply": "time's up", "audio_url": AU, "audio_stream_url": SU})
    assert got[0]["audio_stream_url"] == SU


def test_chat_result_threads_audio_stream_url(monkeypatch):
    s = object.__new__(session.Session)
    got = _capture_speak(monkeypatch, s)

    class Hub:
        def chat(self, text, **kw):
            return {"reply": "hello", "audio_url": AU, "audio_stream_url": SU,
                    "persona": "riko"}

    class Window:
        def restart(self):
            pass
    s.hub = Hub()
    s.cfg = {"tts": "hub"}
    s.source = "desktop"
    s.reading_filter = None
    s._gate_window = Window()
    monkeypatch.setattr(viewer, "emit", lambda *a, **k: None)
    monkeypatch.setattr(hub_client, "active_persona", lambda: {"id": "riko"})
    s._turn("text", "hi")
    assert got[0]["audio_stream_url"] == SU and got[0]["audio_url"] == AU
