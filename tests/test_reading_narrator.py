"""Narrator (docs/READ_ALOUD.md) against a fake viewer + fake HubClient:
prefetch ordering, barge-in pause, resume two sentences back, one-voice
lock, duck pairing, bookmark cadence + pending flush + re-key, fast-path
phrases, "where are we" via /api/tts, hub events, persona switch, shutdown.

No audio devices, no Qt, no real hub. conftest + fixtures pin all state to
tmp dirs (RIKO_APP_STATE_DIR, RIKO_READING_CACHE).
"""
import threading
import time
from pathlib import Path

import pytest

from riko import appstate
from riko.hub_client import HubError, HubUnreachable
from riko.reading.bookmarks import BookmarkStore
from riko.reading.extractors._base import Chapter
from riko.reading.narrator import ReadingManager
from riko.reading.sources import Prepared

CFG = {"enabled": True, "speed": 1.15, "prefetch": 1, "max_chunk_chars": 38,
       "listen_gap_ms": 0, "resume_back_sentences": 2,
       "save_every_chunks": 2, "doc_converter": "off"}

WAV = b"RIFF\x10\x00\x00\x00WAVEfmt " + b"\x00" * 32


def make_prepared(title="Dune", n_chapters=2, per_chapter=3, path=None):
    """Fake extractor: each chapter has `per_chapter` two-sentence
    paragraphs; max_chunk_chars=70 keeps one paragraph per chunk."""
    class Ext:
        format = "txt"

        def title(self):
            return title

        def chapters(self):
            out = []
            for ci in range(n_chapters):
                def loader(ci=ci):
                    for i in range(per_chapter):
                        yield {"text": f"Alpha {ci}-{i} sentence. "
                                       f"Beta {ci}-{i} sentence.",
                               "kind": "para"}
                out.append(Chapter(ci, f"Ch {ci + 1}", loader))
            return out

    return Prepared(path=Path(path or f"/tmp/{title.lower()}.txt"),
                    format="txt", title=title, doc_key="dk-" + title,
                    size_bytes=100,
                    source={"kind": "file",
                            "path": str(path or f"/tmp/{title.lower()}.txt")},
                    extractor=Ext())


class FakeViewer:
    """play() blocks until released (manual mode) — clips are stepped by
    the test, exactly like the page waiting for /done."""

    def __init__(self, manual=True):
        self.play_lock = threading.RLock()
        self.manual = manual
        self.played = []
        self.stops = 0
        self._events = []
        self._lock = threading.Lock()

    def play(self, wav_path, text=None, emotion="neutral", actions=None):
        ev = threading.Event()
        with self._lock:
            self.played.append((str(wav_path), text))
            self._events.append(ev)
        if self.manual:
            ev.wait(10)
        with self._lock:
            if ev in self._events:
                self._events.remove(ev)

    def release(self):
        with self._lock:
            evs = list(self._events)
            self._events.clear()
        for ev in evs:
            ev.set()

    def stop_page_clip(self):
        self.stops += 1
        self.release()


class FakeSession:
    def __init__(self):
        self.ducks = []
        self._vad = None       # no VAD plumbing in tests

    def on_speak(self, on):
        self.ducks.append(bool(on))


class FakeHub:
    """HubClient-shaped fake with the contract route shapes inside."""

    def __init__(self):
        self.tts = []
        self.speeds = []
        self.puts = []
        self.deletes = []
        self.bookmarks = {}
        self.offline = False
        self.upload = b""

    def tts_audio(self, text, persona=None, speed=None):
        if self.offline:
            raise HubUnreachable("down")
        self.tts.append({"text": text, "persona": persona, "speed": speed})
        return WAV

    def reading_list(self, status=None):
        items = list(self.bookmarks.values())
        if status:
            items = [b for b in items if b.get("status") == status]
        return {"bookmarks": items}

    def reading_get(self, doc_key):
        if doc_key not in self.bookmarks:
            raise HubError("gone", status=404)
        return dict(self.bookmarks[doc_key])

    def reading_put(self, doc_key, body):
        if self.offline:
            raise HubUnreachable("down")
        self.puts.append((doc_key, dict(body)))
        self.bookmarks[doc_key] = dict(body)

    def reading_delete(self, doc_key):
        self.deletes.append(doc_key)
        self.bookmarks.pop(doc_key, None)

    def upload_stream(self, upload_id, dest):
        Path(dest).write_bytes(self.upload)


def wait_for(pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("RIKO_APP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("RIKO_READING_CACHE", str(tmp_path / "cache"))
    hub, view, sess = FakeHub(), FakeViewer(), FakeSession()
    store = BookmarkStore(hub)
    mgr = ReadingManager(dict(CFG), hub=hub, session=sess, bookmarks=store,
                         viewer_module=view, persona_fn=lambda: {"id": "aria"})
    yield mgr, view, sess, hub, tmp_path
    mgr.shutdown()


# ── playback ─────────────────────────────────────────────────
def test_start_streams_in_order_prefetches_and_shows_bubbles(env):
    mgr, view, sess, hub, _ = env
    out = mgr.start(make_prepared())
    assert out["resumed"] is False
    assert out["message"].startswith("Okay, reading Dune, chapter 1")
    assert out["chapters_total"] == 2
    assert wait_for(lambda: len(view.played) == 1)
    # bubble = the paragraph (its sentences, line per sentence)
    assert view.played[0][1].splitlines() == ["Alpha 0-0 sentence.",
                                              "Beta 0-0 sentence."]
    view.release()
    assert wait_for(lambda: len(view.played) == 2)
    # chunk 2 was synthesised already (prefetch=1): gapless by construction
    texts = [c["text"] for c in hub.tts]
    assert texts[0].startswith("Alpha 0-0") and texts[1].startswith("Alpha 0-1")
    assert all(c["speed"] == 1.15 for c in hub.tts)   # persona speed rides
    assert all(c["persona"] == "aria" for c in hub.tts)


def test_chapters_advance_silently_and_book_finishes(env):
    mgr, view, sess, hub, _ = env
    mgr.start(make_prepared())
    for _ in range(30):
        if mgr.state == "idle":
            break
        view.release()
        time.sleep(0.02)
    assert mgr.state == "idle"
    assert len(view.played) == 6                     # 2 chapters x 3 chunks
    # no duplicate paragraph was spoken
    bubbles = [t for _, t in view.played]
    assert len(set(bubbles)) == 6
    assert hub.puts[-1][1]["status"] == "finished"
    assert hub.puts[-1][1]["chapter_index"] == 1


def test_one_voice_lock_chat_reply_wins_the_mouth(env):
    mgr, view, sess, hub, _ = env
    held = view.play_lock
    held.acquire()
    try:
        mgr.start(make_prepared())
        time.sleep(0.25)
        assert view.played == []                     # narrator waits
    finally:
        held.release()
    assert wait_for(lambda: len(view.played) == 1)


def test_new_turn_barge_in_pauses_and_stops_the_clip(env):
    mgr, view, sess, hub, _ = env
    mgr.start(make_prepared())
    assert wait_for(lambda: len(view.played) == 1)
    mgr.on_new_turn()                                # PTT / VAD / typed
    assert mgr.state == "paused" and mgr.paused_by == "turn"
    assert view.stops >= 1                           # page clip stopped NOW
    assert hub.puts[-1][1]["status"] == "paused"
    # nothing was marked read that never finished
    assert mgr.status()["paragraph_index"] == 0


def test_resume_rewinds_two_sentences(env):
    mgr, view, sess, hub, _ = env
    mgr.start(make_prepared())
    assert wait_for(lambda: len(view.played) == 1)
    view.release()                                   # chunk 0 fully read
    assert wait_for(lambda: len(view.played) == 2)
    assert mgr.position == (0, 1)                    # para 0, last sentence
    mgr.pause("tray")
    out = mgr.resume()
    assert out["message"].startswith("Carrying on with Dune")
    assert wait_for(lambda: len(view.played) == 3)
    # rewound to paragraph 0's start (2 sentences back from (0,1) clamps)
    assert view.played[-1][1].startswith("Alpha 0-0")


def test_resume_zombie_thread_cannot_play_on(env):
    """R1 race: pause() releases the live clip, but the old narrator thread
    can still be in its post-play window when resume() clears the flags.
    The epoch guard must retire it — no extra clip, no position clobber."""
    mgr, view, sess, hub, _ = env
    gate, opened = threading.Event(), threading.Event()
    orig = sess.on_speak

    def on_speak(on):
        orig(on)
        if not on and mgr.state == "paused" and not opened.is_set():
            opened.set()
            gate.wait(5.0)            # park the old thread right there

    sess.on_speak = on_speak
    mgr.start(make_prepared())
    assert wait_for(lambda: len(view.played) == 1)
    view.release()
    assert wait_for(lambda: len(view.played) == 2)
    mgr.pause("tray")
    assert opened.wait(5.0)           # old thread parked after the release
    mgr.resume()
    assert wait_for(lambda: len(view.played) == 3)
    assert view.played[-1][1].startswith("Alpha 0-0")   # the rewind chunk
    gate.set()                                          # zombie resumes now
    time.sleep(0.3)
    assert len(view.played) == 3      # it retired instead of playing on
    assert mgr.position == (0, 1)     # not clobbered by the zombie either


# ── ducking ──────────────────────────────────────────────────
def test_music_ducks_are_paired_per_clip(env):
    mgr, view, sess, hub, _ = env
    mgr.start(make_prepared())
    for _ in range(8):
        if mgr.state != "reading" or len(view.played) >= 3:
            break
        view.release()
        time.sleep(0.02)
    mgr.pause("tray")
    assert wait_for(lambda: len(sess.ducks) >= 4
                    and len(sess.ducks) % 2 == 0)
    d = sess.ducks
    assert d == [True, False] * (len(d) // 2)


# ── bookmarks ────────────────────────────────────────────────
def test_save_cadence_and_announce(env):
    mgr, view, sess, hub, _ = env
    mgr.start(make_prepared(per_chapter=4))
    assert hub.puts[-1][1]["announce"] == "start"
    for _ in range(10):
        if mgr.state == "idle":
            break
        view.release()
        time.sleep(0.02)
    mid = [p for _, p in hub.puts if p.get("announce") != "start"]
    # save_every_chunks=2: positional saves after chunks 2 and 4 of ch.1
    reading_saves = [p for _, p in hub.puts
                     if p["status"] == "reading" and "announce" not in p]
    assert len(reading_saves) >= 2
    assert all(p["persona"] == "aria" for _, p in hub.puts)


def test_offline_save_lands_pending_then_flushes(env, tmp_path, monkeypatch):
    mgr, view, sess, hub, _ = env
    mgr.start(make_prepared())
    mgr.pause("tray")
    hub.offline = True
    mgr._save("paused")
    pending = appstate.state_path("reading-pending")
    assert pending.exists()
    hub.offline = False
    view.manual = False
    view.release()
    mgr.resume()
    assert not mgr.bookmarks._load_pending()
    assert hub.puts[-1][0] == "dk-Dune"


def test_rekey_on_same_path_title(env):
    mgr, view, sess, hub, _ = env
    prep = make_prepared(title="Moved", path="/tmp/moved.txt")
    hub.bookmarks["OLDKEY"] = {
        "doc_key": "OLDKEY", "title": "Moved", "format": "txt",
        "source": {"kind": "file", "path": "/tmp/moved.txt"},
        "status": "paused", "chapter_index": 1, "paragraph_index": 2,
        "sentence_index": 0}
    out = mgr.start(prep)
    assert out["resumed"] is True and out["chapter_index"] == 1
    assert "dk-Moved" in hub.bookmarks
    assert "OLDKEY" in hub.deletes


def test_from_start_ignores_the_bookmark(env):
    mgr, view, sess, hub, _ = env
    prep = make_prepared(title="Fresh")
    hub.bookmarks[prep.doc_key] = {
        "doc_key": prep.doc_key, "title": "Fresh", "format": "txt",
        "source": dict(prep.source), "status": "paused",
        "chapter_index": 1, "paragraph_index": 2, "sentence_index": 0}
    out = mgr.start(prep, from_start=True)
    assert out["resumed"] is False and out["chapter_index"] == 0


# ── phrases (local fast path) ────────────────────────────────
def test_fast_path_phrases_only_while_open(env):
    mgr, view, sess, hub, _ = env
    assert mgr.route("pause reading") == (False, None)   # nothing open
    mgr.start(make_prepared())
    assert mgr.route("pause reading!") == (True, None)
    assert mgr.state == "paused"
    assert mgr.route("carry on") == (True, None)
    assert mgr.state == "reading"
    assert mgr.route("tell me a joke") == (False, None)  # chat untouched
    assert mgr.route("I read a book") == (False, None)
    mgr.stop()
    assert mgr.route("resume reading") == (False, None)


def test_where_are_we_is_spoken_via_tts(env):
    mgr, view, sess, hub, _ = env
    mgr.start(make_prepared())
    assert wait_for(lambda: len(view.played) == 1)
    before = len(hub.tts)
    threading.Timer(0.15, view.release).start()   # unstick the queued clips
    handled, _ = mgr.route("where are we")
    assert handled is True
    assert any("Chapter one of two" in c["text"] and "percent" in c["text"]
               for c in hub.tts[before:])         # answered in her voice


def test_control_bad_action_raises(env):
    from riko.client_tools import ToolError
    mgr, view, sess, hub, _ = env
    with pytest.raises(ToolError):
        mgr.control("nope")
    with pytest.raises(ToolError):
        mgr.control("goto_chapter")           # needs the chapter


def test_navigation_control(env):
    mgr, view, sess, hub, _ = env
    assert mgr.next_chapter()["state"] == "idle"   # nothing open
    mgr.start(make_prepared())
    out = mgr.next_chapter()
    assert "Chapter 2" in out["message"] and mgr.chapter_index == 1
    assert "end of Dune" in mgr.next_chapter()["message"]
    assert "first chapter" in mgr.previous_chapter()["message"] or \
        mgr.chapter_index == 0
    out = mgr.goto_chapter(1)
    assert mgr.chapter_index == 0 and "Chapter 1" in out["message"]
    out = mgr.goto_chapter("Ch 2")
    assert mgr.chapter_index == 1


# ── hub events ───────────────────────────────────────────────
def test_reading_changed_invalidates(env):
    mgr, view, sess, hub, _ = env
    mgr.bookmarks.list()
    assert mgr.bookmarks._list_cache is not None
    assert mgr.on_hub_event("reading_changed", {}) is True
    assert mgr.bookmarks._list_cache is None
    assert mgr.on_hub_event("something_else", {}) is False


def test_reading_start_downloads_upload_to_cache(env):
    mgr, view, sess, hub, tmp_path = env
    hub.upload = (b"Chapter One\n\nAlice was beginning to get very tired.\n"
                  b"\nShe was not sleepy.\n")
    assert mgr.on_hub_event("reading_start",
                            {"upload_id": "up1", "filename": "book.txt"})
    assert mgr.state == "reading"
    cached = Path(tmp_path / "cache" / "up1.txt")
    assert cached.is_file() and b"Alice" in cached.read_bytes()
    assert mgr.doc.prepared.source["kind"] == "upload"
    view.release()


def test_reading_start_crafted_upload_id_rejected(env, monkeypatch):
    # review R1 finding 5: a crafted event must not write outside the cache
    mgr, view, sess, hub, tmp_path = env
    from riko.reading import narrator as N
    errs = []
    monkeypatch.setattr(N.viewer, "emit",
                        lambda kind, **kw: errs.append((kind, kw)))
    assert mgr.on_hub_event("reading_start",
                            {"upload_id": "../escape", "filename": "a.txt"})
    assert mgr.state == "idle"
    assert errs and errs[0][0] == "error" and "upload id" in errs[0][1]["text"]
    assert not (tmp_path / "escape.txt").exists()
    # unknown type is refused too (no .bin fallback write)
    assert mgr.on_hub_event("reading_start",
                            {"upload_id": "up1", "filename": "tool.exe"})
    assert not (tmp_path / "cache" / "up1.exe").exists()
    assert len(errs) == 2 and "document type" in errs[1][1]["text"]


def test_reading_resume_same_doc_and_other_doc(env, tmp_path, monkeypatch):
    # appedit file-safety: readable files must live under $HOME
    monkeypatch.setenv("HOME", str(tmp_path))
    mgr, view, sess, hub, _ = env
    doc = tmp_path / "real.txt"
    doc.write_bytes(b"Chapter One\n\nReal words here.\n")
    hub.bookmarks["K2"] = {
        "doc_key": "K2", "title": "real", "format": "txt",
        "source": {"kind": "file", "path": str(doc)}, "status": "paused",
        "chapter_index": 0, "paragraph_index": 0, "sentence_index": 0}
    # different doc, none open: fetch + start
    assert mgr.on_hub_event("reading_resume", {"doc_key": "K2"})
    assert mgr.state == "reading"
    assert mgr.doc.prepared.title == "real"
    # same doc paused: plain resume (hub now knows the re-keyed doc_key)
    mgr.pause("tray")
    view.release()
    key_now = mgr.doc.prepared.doc_key
    assert mgr.on_hub_event("reading_resume", {"doc_key": key_now})
    assert mgr.state == "reading"


# ── persona switch / shutdown ────────────────────────────────
def test_persona_switch_mid_book_pauses(env):
    mgr, view, sess, hub, _ = env
    mgr.start(make_prepared())
    mgr.on_persona_switch()
    assert mgr.state == "paused" and mgr.paused_by == "persona"
    assert hub.puts[-1][1]["status"] == "paused"


def test_shutdown_saves_paused(env):
    mgr, view, sess, hub, _ = env
    mgr.start(make_prepared())
    assert wait_for(lambda: len(view.played) == 1)
    mgr.shutdown()
    assert mgr.state == "idle"
    assert hub.puts[-1][1]["status"] == "paused"


def test_tts_failure_pauses_not_crashes(env):
    mgr, view, sess, hub, _ = env
    mgr.start(make_prepared())
    assert wait_for(lambda: len(view.played) == 1)
    hub.offline = True
    for _ in range(8):
        if mgr.state == "paused":
            break
        view.release()
        time.sleep(0.05)
    assert wait_for(lambda: mgr.state == "paused")
    assert mgr.paused_by == "error"
    # the hub is down: the paused bookmark waits in the pending file
    pending = mgr.bookmarks._load_pending()
    assert pending
    payload = list(pending.values())[0]["payload"]
    assert payload["status"] == "paused"
