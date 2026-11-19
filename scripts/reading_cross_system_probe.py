#!/usr/bin/env python3
"""Cross-system read-aloud probe (review R1 finding 7).

Drives the REAL desktop reading code (riko/reading: sources, bookmarks,
narrator) against a REAL hub subprocess — no fakes between the desktop
classes and the hub's HTTP API. Only two things are fake, both at the
edge: the viewer (records play() calls, never plays audio) and TTS
(scratch hub runs with RIKO_TTS_BASE_URL empty, so the narrator's audio
synthesis is answered by a canned WAV inside this process). Bookmarks,
announce history rows, uploads and events all go through real HTTP.

Checks:
  1  read tests/data/reading/alice.epub -> chunks played in plan order
  2  hub holds a 'reading' bookmark; announce:start wrote ONE history row
  3  pause -> status paused saved to the hub
  4  a fresh narrator resumes from the hub bookmark: first bubble is the
     chunk starting sentences_before(paragraph, sentence, 2)
  5  alice.docx -> POST /api/reading/uploads -> POST .../read -> the
     reading_start event read from GET /api/events drives the desktop
     handler: downloads via the hub, caches under the reading cache,
     narrates, bookmarks the upload source
  6  a crafted event (upload_id '../escape') is refused, nothing written

Run:  uv run python scripts/reading_cross_system_probe.py
Exit: 0 all checks passed, 1 otherwise. Kills only the hub PID it started.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402

FAKE_WAV = b"RIFF\x10\x00\x00\x00WAVEfmt " + b"\x00" * 32

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(ok), detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}"
          + (f" — {detail}" if detail else ""))
    return bool(ok)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class RecordingViewer:
    """play() records and blocks until released — like the page waiting
    for /done, minus any audio. No Qt, no devices."""

    def __init__(self):
        self.play_lock = threading.RLock()
        self.played: list[str] = []
        self._events: list[threading.Event] = []
        self._lock = threading.Lock()

    def play(self, wav_path, text=None, emotion="neutral", actions=None):
        ev = threading.Event()
        with self._lock:
            self.played.append(text or "")
            self._events.append(ev)
        ev.wait(60)

    def release(self):
        with self._lock:
            evs, self._events = self._events, []
        for ev in evs:
            ev.set()

    def stop_page_clip(self):
        self.release()

    def emit(self, kind, **kw):  # module-level viewer.emit stand-in
        pass


class FakeTTSClient:
    """Real HubClient for everything except /api/tts (the scratch hub
    runs with TTS off, so voice synthesis is answered in-process)."""

    def __init__(self, real):
        self._real = real
        self.calls = 0

    def tts_audio(self, text, persona=None, speed=None):
        self.calls += 1
        return FAKE_WAV

    def __getattr__(self, name):
        return getattr(self._real, name)


def wait_for(pred, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if pred():
                return True
        except Exception:
            pass
        time.sleep(0.05)
    return False


CFG = {"enabled": True, "speed": 1.1, "prefetch": 1, "max_chunk_chars": 60,
       "listen_gap_ms": 0, "resume_back_sentences": 2,
       "save_every_chunks": 1, "doc_converter": "off"}

READ_TOOL_SPECS = [
    {"name": "read_aloud", "risk": "act",
     "description": "Start a read-aloud session on the desktop",
     "parameters": {"type": "object", "properties": {}}},
    {"name": "reading_control", "risk": "act",
     "description": "Command the running read-aloud session",
     "parameters": {"type": "object", "properties": {}}},
]


def main() -> int:
    import requests as _rq

    tmp = Path(os.environ.get("RIKO_PROBE_TMP") or tempfile.mkdtemp(
        prefix="riko-xsys-", dir="/tmp"))  # appedit rejects dot-dirs
    home = tmp / "home"
    (home / "Books").mkdir(parents=True, exist_ok=True)
    data_dir = tmp / "hubdata"
    cache = tmp / "cache"
    for name in ("alice.epub", "alice.docx"):
        shutil.copy(ROOT / "tests" / "data" / "reading" / name,
                    home / "Books" / name)

    # Scratch desktop environment first — riko modules cache HOME-ish paths
    # at import time, so it must be live before the imports below.
    os.environ.update({
        "HOME": str(home),
        "RIKO_APP_STATE_DIR": str(tmp / "appstate"),
        "RIKO_READING_CACHE": str(cache),
        "TZ": "Europe/London",
    })

    from riko import viewer as viewer_mod
    from riko.hub_client import HubClient
    from riko.reading import narrator as narrator_mod
    from riko.reading import sources
    from riko.reading.bookmarks import BookmarkStore
    from riko.reading.chunker import plan_chunks, sentences_before
    from riko.reading.narrator import ReadingManager

    viewer_mod.emit = lambda kind, **kw: None   # never touch a real bridge

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    env = dict(os.environ)
    env.update({
        "RIKO_HUB_PORT": str(port),
        "RIKO_HUB_HOST": "127.0.0.1",
        "RIKO_HUB_KEY": "test",
        "RIKO_HUB_DATA": str(data_dir),
        "RIKO_TTS_BASE_URL": "",          # TTS off on the scratch hub
    })
    log = open(tmp / "hub.log", "wb")
    hub = subprocess.Popen([sys.executable, "-m", "hub.server"],
                           cwd=str(ROOT), env=env, stdout=log, stderr=log)
    failures = 0
    try:
        ok = False
        deadline = time.time() + 60
        while time.time() < deadline:
            if hub.poll() is not None:
                break
            try:
                if _rq.get(f"{base}/api/health", timeout=2).status_code == 200:
                    ok = True
                    break
            except Exception:
                time.sleep(0.2)
        if not check("hub subprocess healthy on a scratch port", ok,
                     f"rc={hub.poll()}"):
            raise RuntimeError("hub did not start; see hub.log")

        real = HubClient(base, api_key="test")
        hubc = FakeTTSClient(real)
        pl = real.personas()
        personas = pl if isinstance(pl, list) else (pl or {}).get(
            "personas") or []
        persona_id = (personas[0].get("id") if personas else "riko")
        persona_fn = lambda: {"id": persona_id}  # noqa: E731

        # ── 1: read alice.epub (real extractor) through the real hub ──
        view1 = RecordingViewer()
        mgr1 = ReadingManager(dict(CFG), hub=hubc, session=None,
                              bookmarks=BookmarkStore(hubc),
                              viewer_module=view1, persona_fn=persona_fn)
        prep = sources.resolve(hub=hubc,
                               path=str(home / "Books" / "alice.epub"))
        out = mgr1.start(prep)
        check("read_aloud start message", out["message"].startswith(
            "Okay, reading Alice"), out["message"][:60])
        ok = wait_for(lambda: len(view1.played) >= 1)
        if not check("first chunk played", ok):
            raise RuntimeError("nothing played")
        view1.release()
        ok = wait_for(lambda: len(view1.played) >= 2)
        check("chunks play in order", ok and view1.played[0]
              .startswith("Down the Rabbit-Hole")
              and view1.played[1].startswith("Alice was beginning"),
              repr(view1.played[:2]))

        # ── 2: hub-side bookmark + announce history row ──
        doc_key = prep.doc_key
        bm = None
        try:
            bm = real.reading_get(doc_key)
        except Exception as exc:
            check("hub bookmark present", False, str(exc))
        check("hub bookmark status reading after start",
              bool(bm) and bm.get("status") == "reading",
              f"status={bm.get('status') if bm else None}")
        hist_raw = real.history(persona=persona_id, limit=100)
        hist = (hist_raw if isinstance(hist_raw, list)
                else (hist_raw or {}).get("messages") or [])
        notes = [m for m in hist if m.get("source") == "reading"]
        check("announce:start wrote ONE reading history row",
              len(notes) == 1 and "Alice" in notes[0]["content"],
              f"rows={len(notes)} "
              f"text={notes[0]['content'][:50]!r}" if notes else "rows=0")

        # ── 3: pause -> paused saved to the hub. Release chunks until the
        # hub bookmark shows a mid-paragraph sentence (so the rewind in
        # step 4 is observable), bounded by the document's own length. ──
        for _ in range(40):
            bm = real.reading_get(doc_key) or {}
            if (bm.get("sentence_index") or 0) >= 1 \
                    or mgr1.state != "reading":
                break
            view1.release()
            if not wait_for(lambda: len(view1.played) >= 1):
                break
            view1.played.clear()
            wait_for(lambda: (real.reading_get(doc_key) or {}).get(
                "sentence_index") is not None, 5)
        mgr1.pause("probe")
        ok = wait_for(lambda: (real.reading_get(doc_key) or {}).get(
            "status") == "paused")
        check("pause saved 'paused' to the hub", ok)
        bm = real.reading_get(doc_key)
        para, sent = bm.get("paragraph_index"), bm.get("sentence_index")
        view1.played.clear()

        # ── 4: a FRESH narrator resumes from the hub bookmark ──
        view2 = RecordingViewer()
        mgr2 = ReadingManager(dict(CFG), hub=hubc, session=None,
                              bookmarks=BookmarkStore(hubc),
                              viewer_module=view2, persona_fn=persona_fn)
        out2 = mgr2.resume()
        check("fresh narrator resumes from the hub bookmark",
              out2["message"].startswith("Carrying on"), out2["message"][:60])
        ok = wait_for(lambda: len(view2.played) >= 1)
        # expected start = sentences_before(saved position, 2) — clamped to
        # the paragraph start, computed independently here from the real
        # hub bookmark fields
        back = sentences_before(None, int(para), int(sent), 2)
        ch = mgr2.doc.chapters[int(bm.get("chapter_index") or 0)]
        expected = list(plan_chunks(ch.paragraphs(), CFG["max_chunk_chars"],
                                    chapter=0, start_from=back))
        want = expected[0].bubble if expected else ""
        check("resume starts two sentences back via the hub bookmark",
              ok and view2.played[0] == want,
              f"pause_at=({para},{sent}) start_from={back} "
              f"first={view2.played[:1]!r}")
        mgr2.stop()
        view1.release()
        view2.release()

        # ── 5: upload -> /read -> reading_start event -> desktop handler ──
        real.client_register("probe-desk", "probe-desktop", kind="desktop",
                             tools=READ_TOOL_SPECS)
        with open(home / "Books" / "alice.docx", "rb") as fh:
            up = _rq.post(f"{base}/api/reading/uploads",
                          files={"file": ("alice.docx", fh,
                                          "application/octet-stream")},
                          headers={"Authorization": "Bearer test"},
                          timeout=30)
        check("POST /api/reading/uploads accepted alice.docx",
              up.status_code == 201, f"{up.status_code} {up.text[:80]}")
        upload_id = (up.json() or {}).get("id", "")
        before = _rq.get(f"{base}/api/events", params={"after": 0, "wait": 0},
                         headers={"Authorization": "Bearer test"},
                         timeout=10).json()["last"]
        rd = real.reading_upload_read(upload_id)
        check("POST uploads/{id}/read delivered (client online)",
              rd.get("delivered") is True, str(rd))
        ev = None

        def find_event():
            nonlocal ev
            ev = next((e for e in real.events(after=before, wait=1)
                       .get("events", [])
                       if e.get("type") == "reading_start"), None)
            return ev is not None
        ok = wait_for(find_event, 15)
        check("reading_start event readable from GET /api/events",
              ok and ev and ev.get("upload_id") == upload_id,
              str(ev)[:120])
        view3 = RecordingViewer()
        mgr3 = ReadingManager(dict(CFG), hub=hubc, session=None,
                              bookmarks=BookmarkStore(hubc),
                              viewer_module=view3, persona_fn=persona_fn)
        consumed = mgr3.on_hub_event("reading_start", ev)
        ok = wait_for(lambda: len(view3.played) >= 1, 30)
        check("desktop reading_start handler narrates the upload",
              consumed and ok and "Down the Rabbit-Hole" in (
                  view3.played[0] if view3.played else ""),
              repr(view3.played[:1]))
        cached = cache / f"{upload_id}.docx"
        check("upload streamed through the hub into the reading cache",
              cached.is_file() and cached.stat().st_size > 0, str(cached))
        ups = {b.get("source", {}).get("kind")
               for b in real.reading_list().get("bookmarks", [])
               if b.get("source", {}).get("upload_id") == upload_id}
        check("upload bookmark recorded with source kind upload",
              ups == {"upload"}, str(ups))
        mgr3.stop()
        view3.release()

        # ── 6: crafted event cannot write outside the cache ──
        crafted = {"upload_id": "../escape", "filename": "alice.docx"}
        mgr3.on_hub_event("reading_start", crafted)
        check("crafted upload_id rejected (no write outside cache)",
              not (tmp / "escape.docx").exists()
              and not (home / "escape.docx").exists())
        check("narrator TTS calls answered by the in-process fake",
              hubc.calls >= 3, f"calls={hubc.calls}")
        mgr1.stop()
    except Exception:
        traceback.print_exc()
        RESULTS.append(("probe crashed", False, "see traceback"))
    finally:
        if hub.poll() is None:
            hub.terminate()
            try:
                hub.wait(timeout=10)
            except subprocess.TimeoutExpired:
                hub.kill()
                hub.wait(timeout=5)
        log.close()
        print(f"(hub log: {tmp / 'hub.log'})")

    failures = sum(1 for _, ok, _ in RESULTS if not ok)
    print("\nCROSS-SYSTEM PROBE: "
          + ("PASS" if failures == 0 else f"FAIL ({failures})")
          + f" — {len(RESULTS)} checks")
    return 0 if failures == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
