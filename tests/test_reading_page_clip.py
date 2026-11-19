"""The page must actually HEAR the narration (live bug, 2026-11-19).

Owner: "she says she is reading the file, but she isn't" — a 46-byte txt
was announced and marked finished in ~2 s while only her CHAT reply was
spoken. The narrator handed the page `audio/<file>` for a wav that lived
outside the page's static root (client/audio/), so the clip 404'd, the
page's onerror fired, the viewer's /done (body-less in the old page)
looked like a clean finish, and the doc was 'finished' unheard — before
the reply had even been spoken.

The integration test drives the REAL Session worker + REAL narrator +
REAL viewer HTTP surface with a fake page that behaves like the real
one: it polls /next only when its single voice is idle, fetches the
clip, holds it audibly for its duration, then reports /done.
"""
from __future__ import annotations

import threading
import time

import pytest
import requests

from riko import hub_client, viewer
from riko.reading import sources
from riko.reading.bookmarks import BookmarkStore
from riko.reading.config import DEFAULTS
from riko.reading.narrator import ReadingManager

DOC = "The quick brown fox jumped over the lazy dog.\n"  # the owner's 46-byte file


class FakePage:
    """The desktop viewer page, minus the browser: one <audio> element.
    Polls /next only while idle (voicePending), fetches the clip URL,
    holds it audibly for its duration when it downloads, and reports
    /done with {reason, clip} — reason 'error' when the clip URL 404s
    (the page's voice.onerror path)."""

    def __init__(self, base: str, hold: float = 0.35):
        self.base = base
        self.hold = hold
        self.entries: list[dict] = []   # {clip, audible, start, end}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=3)

    def _loop(self):
        last = 0
        while not self._stop.is_set():
            try:
                r = requests.get(f"{self.base}/next", params={"r": last},
                                 timeout=2)
                if r.status_code != 200:
                    time.sleep(0.02)
                    continue
                data = r.json()
            except Exception:
                time.sleep(0.05)
                continue
            last = data.get("last", last)
            audio = data.get("audio")
            if not audio:
                time.sleep(0.01)
                continue
            clip_url = audio if audio.startswith("http") else f"{self.base}/{audio}"
            try:
                probe = requests.get(clip_url, timeout=2)
                audible = probe.status_code == 200 and len(probe.content) > 44
            except Exception:
                audible = False
            start = time.monotonic()
            reason = "ended" if audible else "error"
            if audible:
                time.sleep(self.hold)      # the clip occupies the one voice
            end = time.monotonic()
            try:
                requests.post(f"{self.base}/done",
                              json={"reason": reason, "clip": audio},
                              timeout=2)
            except Exception:
                pass
            with self._lock:
                self.entries.append({"clip": audio, "audible": audible,
                                     "start": start, "end": end})
            time.sleep(0.01)

    def snapshot(self):
        with self._lock:
            return list(self.entries)


@pytest.fixture()
def real_page_env(fake_hub, monkeypatch, tmp_path):
    """Real viewer HTTP server + connected hub client against the fake hub
    (fake TTS), on its own port; conftest pins all state dirs to tmp."""
    from tests.conftest import free_port, make_cfg
    monkeypatch.setenv("RIKO_PORT", str(free_port()))
    monkeypatch.setenv("FAKE_HUB_KEY", "test-hub-key")
    cfg = make_cfg(fake_hub.url)
    cfg["tts"] = "hub"
    client = hub_client.connect(cfg)
    server = viewer.start(cfg)
    try:
        yield cfg, server
    finally:
        server.shutdown()
        server.server_close()


def _wait_until(fn, timeout=20.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fn():
            return True
        time.sleep(0.05)
    return False


def _finish(doc_key, fake_hub):
    return (fake_hub.bookmarks.get(doc_key) or {}).get("status") == "finished"


def test_page_hears_the_reply_then_the_narration(real_page_env, fake_hub, tmp_path,
                                                 monkeypatch):
    """Tool call mid-turn → reply speech → narration, in that order, and
    every clip the bookmark counts as read must have been AUDIBLE."""
    monkeypatch.setenv("RIKO_READING_CACHE", str(tmp_path / "cache"))
    cfg, server = real_page_env
    base = f"http://127.0.0.1:{server.server_address[1]}"

    page = FakePage(base)
    page.start()
    assert _wait_until(viewer.page_open, 10), "viewer never saw the page poll"

    from riko.session import Session
    s = Session(cfg, source="terminal")

    doc = tmp_path / "speaking_test.txt"
    doc.write_text(DOC, encoding="utf-8")
    assert len(DOC.encode("utf-8")) == 46
    prepared = sources._prepare(doc, {"kind": "file", "path": str(doc)})

    manager = ReadingManager(hub=hub_client.get(), session=s,
                             persona_fn=lambda: {"id": "riko"})
    fake_hub.chat_hook = lambda: manager.start(prepared)  # the LLM's tool call

    try:
        s.submit_text("please read speaking_test.txt")
        assert _wait_until(lambda: _finish(prepared.doc_key, fake_hub)), \
            f"never finished: {fake_hub.bookmarks}"
        assert _wait_until(lambda: len(page.snapshot()) >= 2), \
            f"page never got both clips: {page.snapshot()}"
    finally:
        fake_hub.chat_hook = None
        manager.stop()
        page.stop()

    entries = sorted(page.snapshot(), key=lambda e: e["start"])
    print("\n=== event order (page side) ===")
    for e in entries:
        print(f'  {"HEARD" if e["audible"] else "silent"}  {e["clip"]}'
              f'  start={e["start"]:.3f} end={e["end"]:.3f}')

    reply = [e for e in entries if "chunk" not in e["clip"]]
    narr = [e for e in entries if "chunk" in e["clip"]]
    assert reply, f"the reply was never played: {entries}"
    assert narr, f"no narration clip ever reached the page: {entries}"

    # 1. the file's sentence was ACTUALLY audible
    assert any(n["audible"] for n in narr), \
        f"nothing of the file was ever spoken: {entries}"
    # 2. the reply finished before the narration started (contract)
    assert reply[0]["start"] < narr[0]["start"], \
        "narration started before the reply's speech"
    assert reply[0]["end"] <= narr[0]["start"] + 1e-9, \
        "narration overlapped the reply on the single page voice"
    # 3. only one clip was ever on the voice at a time
    audible = [e for e in entries if e["audible"]]
    for prev, nxt in zip(audible, audible[1:]):
        assert prev["end"] <= nxt["start"] + 1e-9, f"overlapping clips: {entries}"
    # 4. finished means EVERY chunk really played: progress 1.0
    b = fake_hub.bookmarks[prepared.doc_key]
    assert b["status"] == "finished"
    assert b.get("progress") == 1.0, f"finished with progress {b.get('progress')}"
    # 5. the announce history row exists
    with fake_hub.lock:
        assert any(m.get("source") == "reading" for m in fake_hub.messages)


class ReportViewer:
    """Viewer stand-in returning the play() report the fixed viewer gives;
    `report` chooses the outcome the page 'reported'."""

    def __init__(self, report="ended"):
        self.played = []
        self._report = report
        self.play_lock = threading.RLock()

    def play(self, wav_path, text=None, emotion="neutral", actions=None):
        self.played.append(text)
        return self._report

    def stop_page_clip(self):
        pass


class MiniHub:
    def __init__(self):
        self.bookmarks = {}

    def reading_list(self, status=None):
        return {"bookmarks": list(self.bookmarks.values())}

    def reading_get(self, key):
        return self.bookmarks.get(key)

    def reading_put(self, key, body):
        self.bookmarks[key] = body
        return body

    def reading_delete(self, key):
        self.bookmarks.pop(key, None)
        return True

    def tts_audio(self, text, persona=None, speed=None):
        return b"RIFF\x10\x00\x00\x00WAVEfmt " + b"\x00" * 32


def _mini_manager(report="ended", session=None):
    hub = MiniHub()
    vf = ReportViewer(report)
    m = ReadingManager(cfg=dict(DEFAULTS, listen_gap_ms=0, prefetch=0),
                       hub=hub, session=session, bookmarks=BookmarkStore(hub),
                       viewer_module=vf, persona_fn=lambda: {"id": "riko"})
    return hub, vf, m


def _doc(tmp_path, text=DOC, name="speaking_test.txt"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return sources._prepare(p, {"kind": "file", "path": str(p)})


def test_failed_play_leaves_bookmark_at_the_sentence(tmp_path):
    """A clip the page never played must NOT finish the doc — the bookmark
    stays paused at that sentence, not 'finished'."""
    hub, vf, m = _mini_manager(report="failed")
    prepared = _doc(tmp_path)
    m.start(prepared)
    assert _wait_until(lambda: m.state == "paused", 10), \
        f"failed play was treated as success: state={m.state}"
    b = hub.bookmarks[prepared.doc_key]
    assert b["status"] != "finished"
    assert (b["chapter_index"], b["paragraph_index"], b["sentence_index"]) == (0, 0, 0)
    m.stop()


def test_finished_reports_progress_one(tmp_path):
    hub, vf, m = _mini_manager(report="ended")
    prepared = _doc(tmp_path)
    m.start(prepared)
    assert _wait_until(lambda: m.state == "idle", 10), "single-chunk doc never finished"
    b = hub.bookmarks[prepared.doc_key]
    assert b["status"] == "finished"
    assert b["progress"] == 1.0, b


def test_narration_waits_for_the_turn_speech_gate(tmp_path):
    """docs/READ_ALOUD.md: narration starts after the current turn's speech
    has finished — with an unset gate the narrator must not touch the voice."""

    class GateSession:
        def __init__(self):
            self.turn_speech_gate = threading.Event()
        def is_listening(self):
            return False

    sess = GateSession()
    hub, vf, m = _mini_manager(report="ended", session=sess)
    prepared = _doc(tmp_path)
    m.start(prepared)
    time.sleep(0.6)
    assert vf.played == [], "narration played while the turn was still speaking"
    sess.turn_speech_gate.set()
    assert _wait_until(lambda: m.state == "idle", 10), \
        "narration never played after the gate opened"
    assert vf.played
    assert hub.bookmarks[prepared.doc_key]["status"] == "finished"
