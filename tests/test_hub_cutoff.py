"""Voice cut-off detection (docs/VOICE_STREAM.md VS3, hub/cutoff.py).

The reply-1123 fixture (measured 2026-12-10): 379 spoken chars, expected
~23 s, Breeze produced 13.12 s and stopped after "…saying not_home." The ASR
transcript of the cut clip ends "…saying not on" (ASR mishears not_home,
drops punctuation, lowercases). Healthy durations for the same text must not
be suspects at the default ratio. The AsrClient tests run against a tiny
local fake HTTP server on a random free port.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hub import cutoff
from hub.cutoff import AsrClient, align_remainder, check_and_plan, is_suspect, pcm_to_wav

SPOKEN = ('Smart move — if the iOS app only sends location when it\'s actually '
          'open, or permissions are set to "while using," the tracker never '
          'gets fresh coordinates and just sits there saying not_home. Check '
          'that location permission is set to Always, and that background '
          'refresh is allowed for it. That\'d explain the whole thing '
          'perfectly. Ping me what you find and I\'ll help fix the rest.')
TRANSCRIPT = ("smart move if the ios app only sends location when it's actually "
              "open or permissions are set to while using the tracker never gets "
              "fresh coordinates and just sits there saying not on")
EXPECTED_REMAINDER = ("Check that location permission is set to Always, and "
                      "that background refresh is allowed for it. That'd explain "
                      "the whole thing perfectly. Ping me what you find and I'll "
                      "help fix the rest.")
CUT_SECONDS = 13.12
HEALTHY_SECONDS = [21.84, 21.12, 17.76, 24.4, 24.72]  # measured for the same text


class FakeAsr:
    """Duck-typed AsrClient: counts calls, returns a canned transcript."""

    def __init__(self, transcript, enabled=True):
        self.transcript = transcript
        self.enabled = enabled
        self.calls = 0

    def transcribe(self, wav_bytes):
        self.calls += 1
        return self.transcript


# ── suspect check ────────────────────────────────────────────────────────

def test_fixture_is_suspect_at_measured_duration():
    assert is_suspect(SPOKEN, CUT_SECONDS)


@pytest.mark.parametrize("seconds", HEALTHY_SECONDS)
def test_healthy_durations_are_not_suspects(seconds):
    assert not is_suspect(SPOKEN, seconds)


def test_short_text_exempt():
    assert not is_suspect("Hi there.", 0.2)
    assert not is_suspect("x" * (cutoff.MIN_CHARS - 1), 0.01)


def test_expected_seconds_uses_shared_ratio():
    from hub.voice_stream import SPOKEN_CHARS_PER_S
    assert cutoff.expected_seconds(SPOKEN) == round(len(SPOKEN) / SPOKEN_CHARS_PER_S, 2)


# ── alignment ────────────────────────────────────────────────────────────

def test_fixture_remainder_exact():
    assert align_remainder(SPOKEN, TRANSCRIPT) == EXPECTED_REMAINDER


def test_transcript_reaching_end_is_complete():
    assert align_remainder(SPOKEN, SPOKEN) is None
    # last 3 words present -> complete
    assert align_remainder(SPOKEN, "ping me what you find and i'll help fix the rest") is None


def test_mid_sentence_cut():
    spoken = ("Alpha beta gamma delta epsilon. Zeta eta theta iota kappa. "
              "Lambda mu nu xi omicron pi.")
    transcript = "alpha beta gamma delta epsilon zeta"
    assert align_remainder(spoken, transcript) == "eta theta iota kappa. Lambda mu nu xi omicron pi."


def test_mid_sentence_cut_tolerates_garbled_word_at_cut():
    spoken = ("Alpha beta gamma delta epsilon. Zeta eta theta iota kappa. "
              "Lambda mu nu.")
    transcript = "alpha beta gamma delta epsilon zetaa"  # 'zeta' garbled to 'zetaa'
    assert align_remainder(spoken, transcript) == "eta theta iota kappa. Lambda mu nu."


def test_weak_alignment_is_none():
    assert align_remainder(SPOKEN, "completely different words entirely here now") is None
    assert align_remainder(SPOKEN, "") is None
    assert align_remainder("", TRANSCRIPT) is None


# ── check_and_plan ───────────────────────────────────────────────────────

def test_plan_suspect_with_remainder():
    asr = FakeAsr(TRANSCRIPT)
    out = check_and_plan(SPOKEN, CUT_SECONDS, b"wav", asr)
    assert out == {"suspect": True, "outcome": "remainder",
                   "remainder": EXPECTED_REMAINDER,
                   "expected_s": cutoff.expected_seconds(SPOKEN),
                   "got_s": CUT_SECONDS}
    assert asr.calls == 1


def test_plan_complete_per_asr():
    asr = FakeAsr(SPOKEN)
    out = check_and_plan(SPOKEN, CUT_SECONDS, b"wav", asr)
    assert out["outcome"] == "complete_per_asr" and out["remainder"] is None


def test_plan_asr_disabled():
    out = check_and_plan(SPOKEN, CUT_SECONDS, b"wav", FakeAsr(TRANSCRIPT, enabled=False))
    assert out["outcome"] == "asr_unavailable" and out["suspect"] is True


def test_plan_asr_returning_none_is_unavailable():
    class NoneAsr:
        enabled = True

        def transcribe(self, wav_bytes):
            return None

    out = check_and_plan(SPOKEN, CUT_SECONDS, b"wav", NoneAsr())
    assert out["outcome"] == "asr_unavailable"


def test_plan_non_suspect_makes_zero_asr_calls():
    asr = FakeAsr(TRANSCRIPT)
    out = check_and_plan(SPOKEN, 21.84, b"wav", asr)
    assert out["outcome"] == "ok" and out["suspect"] is False
    assert asr.calls == 0


# ── AsrClient against a local fake server ────────────────────────────────

class _FakeAsrServer:
    def __init__(self, transcript="hello world"):
        self.transcript = transcript
        self.seen = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(length)
                outer.seen = {
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "body": body,
                }
                payload = json.dumps({"text": outer.transcript}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"


def test_asr_client_multipart_and_no_auth_without_key():
    with _FakeAsrServer() as srv:
        client = AsrClient(base_url=srv.url + "/", api_key="")
        assert client.enabled
        assert client.transcribe(b"RIFFfake") == "hello world"
        body = srv.seen["body"]
        assert srv.seen["path"] == "/v1/audio/transcriptions"
        assert b'name="file"' in body and b"a.wav" in body
        assert b"audio/wav" in body and b"whisper" in body and b"RIFFfake" in body
        assert srv.seen["auth"] is None


def test_asr_client_sends_bearer_with_key():
    with _FakeAsrServer() as srv:
        key = "abc" + "123key"
        client = AsrClient(base_url=srv.url, api_key=key)
        assert client.transcribe(b"x") == "hello world"
        assert srv.seen["auth"] == "Bearer " + key


def test_asr_client_disabled_and_errors_return_none():
    client = AsrClient(base_url="", api_key="")
    assert not client.enabled
    assert client.transcribe(b"x") is None
    # unreachable server -> None, never raises
    dead = AsrClient(base_url="http://127.0.0.1:1", api_key="", timeout=0.5)
    assert dead.transcribe(b"x") is None


def test_asr_client_reads_env(monkeypatch):
    monkeypatch.setenv("RIKO_ASR_URL", "http://asr.example.com:9/")
    monkeypatch.setenv("RIKO_ASR_KEY", "k")
    client = AsrClient()
    assert client.enabled and client.base_url == "http://asr.example.com:9"
    monkeypatch.setenv("RIKO_ASR_URL", "")
    assert not AsrClient().enabled


def test_pcm_to_wav_roundtrips():
    import io
    import soundfile as sf
    pcm = (b"\x00\x10" * 120)  # 120 samples, 5 ms at 24 kHz
    wav = pcm_to_wav(pcm)
    data, rate = sf.read(io.BytesIO(wav))
    assert rate == 24000 and len(data) == 120