"""The narrator: a reading session on its own thread (docs/READ_ALOUD.md).

Rules implemented here:
- chunks play through the SAME viewer path as chat replies (bubble = the
  paragraph); viewer.play blocks until the clip ends;
- one voice at a time: a new chat turn (PTT press, accepted VAD segment,
  typed text, fired timer) pauses reading FIRST (the page clip is stopped
  with the `voice:stop` page command); a reply never auto-resumes;
- gapless: chunk n+1 (and n+2 when prefetch=2) is synthesised from
  POST /api/tts (active persona + reading.speed) while chunk n plays —
  the documented exception to the one-Breeze-request-per-reply rule;
- chapters advance silently (no chat between chapters) to the end;
- always-listen: VAD held while a clip plays, re-armed for
  listen_gap_ms between chunks;
- music ducks via the session's on_speak hook around each clip;
- bookmarks: start/resume announce, every save_every_chunks, on
  pause/stop/finish/persona-switch/app-exit; offline pending file;
  re-key on path/title match; resume two sentences back;
- persona switch mid-book: pause.
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from riko import viewer
from riko.client_tools import ToolError
from riko.hub_client import HubError, HubUnreachable

from . import phrases
from .bookmarks import BookmarkStore, match_bookmark
from .chunker import plan_chunks, sentences_before
from .config import DEFAULTS
from .extractors import ConverterMissing

_SPEECH = None  # riko.speech.speech_text, imported lazily


def _spoken(text: str) -> str:
    global _SPEECH
    if _SPEECH is None:
        from riko.speech import speech_text
        _SPEECH = speech_text
    return _SPEECH(text)


class _Doc:
    """Everything one narrated document needs."""

    def __init__(self, prepared, chapters):
        self.prepared = prepared
        self.chapters = chapters
        self.total_chars = 0
        self.chapter_chars: list[int] = []

    def measure(self):
        if not self.chapter_chars:
            self.chapter_chars = [c.char_count() for c in self.chapters]
            self.total_chars = sum(self.chapter_chars) or 1
        return self.total_chars


class ReadingManager:
    """State machine + narrator thread. `hub` is a HubClient (or a fake
    with the same reading/tts methods); `session` may be None (tray/ctl
    runs without VAD or ducking); tests inject both."""

    def __init__(self, cfg=None, *, hub=None, session=None, bookmarks=None,
                 viewer_module=None, persona_fn=None, sleep=time.sleep):
        self.cfg = dict(DEFAULTS, **(cfg or {}))
        self.hub = hub
        self.session = session
        self.viewer = viewer_module or viewer
        self.persona_fn = persona_fn or (lambda: {})
        self._sleep = sleep
        self.bookmarks = bookmarks or (BookmarkStore(hub) if hub else None)
        self.state = "idle"            # idle | reading | paused
        self.doc: _Doc | None = None
        self.chapter_index = 0
        self.position = (0, 0)         # last fully-read (para, sent)
        self.paused_by = ""
        self.on_state_change = None    # desktop.py: tray refresh (never Qt)
        # thread plumbing
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._pause_flag = threading.Event()
        self._thread = None
        # run generation: every spawn bumps it, so an old thread that was
        # released by pause() but not yet rescheduled when resume() clears
        # the flags cannot slip past the interrupt checks and keep playing
        # (R1 race: resume played the NEXT chunk instead of the rewind).
        self._epoch = 0
        self._chunks = None            # generator for the current chapter
        self._lookahead: list = []     # chunks buffered ahead (this chapter)
        self._exhausted = False
        self._prefetch: dict[int, object] = {}
        self._submitted: set[int] = set()
        self._pool: ThreadPoolExecutor | None = None
        self._jump_para: int | None = None
        self._current_chunk = None
        self._wav_dir = None
        self._turn_gate = None         # session.turn_speech_gate snapshot (see _await_turn_gate)
        self._spoke_any = False

    # ── tiny helpers ─────────────────────────────────────────
    @property
    def speed(self) -> float:
        return float(self.cfg.get("speed", 1.0))

    def _persona_id(self) -> str:
        try:
            return str((self.persona_fn() or {}).get("id") or "")
        except Exception:  # noqa: BLE001
            return ""

    def _changed(self):
        fn = self.on_state_change
        if fn is not None:
            try:
                fn(self.state)
            except Exception:  # noqa: BLE001 — the tray must not kill narration
                pass

    def _duck(self, on: bool):
        hook = getattr(self.session, "on_speak", None) if self.session else None
        if hook is None:
            return
        try:
            hook(bool(on))
        except Exception:  # noqa: BLE001
            pass

    def _hold(self, on: bool):
        if (self.session is not None
                and getattr(self.session, "_vad", None) is not None):
            try:
                self.session._vad_hold(bool(on))
            except Exception:  # noqa: BLE001
                pass

    def _stop_clip(self):
        try:
            self.viewer.stop_page_clip()
        except Exception:  # noqa: BLE001 — no page: the speakers path
            pass

    # ── public state ─────────────────────────────────────────
    def status(self) -> dict:
        with self._lock:
            if self.doc is None or self.state == "idle":
                return {"state": "idle",
                        "message": "Nothing is reading right now."}
            p = self.doc.prepared
            ch = self.doc.chapters[self.chapter_index]
            progress = self._progress()
            out = {
                "state": self.state,
                "title": p.title, "doc_key": p.doc_key,
                "chapter_index": self.chapter_index,
                "chapters_total": len(self.doc.chapters),
                "chapter_title": ch.title,
                "paragraph_index": self.position[0],
                "sentence_index": self.position[1],
                "progress": progress, "speed": self.speed,
            }
            pct = round(progress * 100)
            verb = "Reading" if self.state == "reading" else "Paused"
            out["message"] = (f"{verb} {p.title}, chapter "
                              f"{self.chapter_index + 1} of "
                              f"{out['chapters_total']} — {pct}% through.")
            return out

    def _progress(self) -> float:
        doc = self.doc
        if doc is None:
            return 0.0
        total = doc.measure()
        before = sum(doc.chapter_chars[:self.chapter_index])
        try:
            n = 0
            for pi, para in enumerate(doc.chapters[self.chapter_index].paragraphs()):
                if pi >= self.position[0]:
                    break
                text = para.get("text") if isinstance(para, dict) else str(para)
                n += len(text or "") + 1
            before += n
        except Exception:  # noqa: BLE001
            pass
        return max(0.0, min(1.0, before / total))

    # ── start ────────────────────────────────────────────────
    def start(self, prepared, *, chapter=None, from_start=False,
              resume=None) -> dict:
        """Begin narrating a resolved document. Returns the read_aloud
        result fields (message/title/chapter_index/.../resumed)."""
        with self._lock:
            if self.state in ("reading", "paused") and self.doc is not None:
                self._teardown_locked()
                self._save("paused")
            try:
                chapters = prepared.extractor.chapters()
            except (ConverterMissing, ValueError) as exc:
                raise ToolError(str(exc)) from None
            if not chapters:
                raise ToolError(f"{prepared.path.name}: no text I could read")
            self.doc = _Doc(prepared, chapters)
            self.doc.measure()  # progress needs chapter sizes (streamed)

            existing = None
            if self.bookmarks is not None:
                try:
                    listed = self.bookmarks.list()
                except Exception:  # noqa: BLE001 — an offline start is allowed
                    listed = []
                existing, needs_rekey = match_bookmark(
                    listed, prepared.doc_key, prepared.source,
                    prepared.title, prepared.format)
                if needs_rekey and existing is not None:
                    body = self._bookmark_body(existing.get("status")
                                               or "paused")
                    body["chapter_index"] = int(existing.get("chapter_index") or 0)
                    body["paragraph_index"] = int(existing.get("paragraph_index") or 0)
                    body["sentence_index"] = int(existing.get("sentence_index") or 0)
                    body["progress"] = float(existing.get("progress") or 0.0)
                    self.bookmarks.rekey(existing["doc_key"], prepared.doc_key,
                                         body)

            saved = resume if isinstance(resume, dict) else (
                existing if (existing and not from_start and chapter is None
                             and existing.get("status") != "finished")
                else None)
            resumed = False
            start_from = None
            chapter_index = 0
            if saved is not None:
                chapter_index = int(saved.get("chapter_index") or 0)
                start_from = sentences_before(
                    None, int(saved.get("paragraph_index") or 0),
                    int(saved.get("sentence_index") or 0),
                    int(self.cfg["resume_back_sentences"]))
                resumed = True
            elif chapter is not None:
                chapter_index = self._chapter_target(chapter)
            self.chapter_index = max(0, min(chapter_index, len(chapters) - 1))
            self.position = (0, 0)
            self._open_chapter(start_from)
            self.paused_by = ""
            self.state = "reading"
            self._stop.clear()
            self._pause_flag.clear()
            self._spoke_any = False
            self._start_thread()
            ch = chapters[self.chapter_index]
            title = prepared.title
            ch_no = self.chapter_index + 1
        announce = "resume" if resumed else "start"
        self._save("reading", announce=announce)
        self._changed()
        msg = (f"Carrying on with {title}, chapter {ch_no}."
               if resumed else
               f"Okay, reading {title}, chapter {ch_no}"
               + (f" ({ch.title})." if ch.title else "."))
        if prepared.warn:
            msg += prepared.warn
        return {"message": msg, "title": title,
                "chapter_index": self.chapter_index,
                "chapters_total": len(chapters),
                "chapter_title": ch.title, "resumed": resumed}

    def _chapter_target(self, chapter) -> int:
        chapters = self.doc.chapters
        try:
            idx = int(chapter)
        except (TypeError, ValueError):
            needle = str(chapter).strip().lower()
            exact = [i for i, c in enumerate(chapters)
                     if c.title.strip().lower() == needle]
            if exact:
                return exact[0]
            loose = [i for i, c in enumerate(chapters)
                     if needle and needle in c.title.lower()]
            if not loose:
                raise ToolError(f"no chapter matching “{chapter}” in "
                                f"{self.doc.prepared.title} "
                                f"({len(chapters)} chapters)")
            return loose[0]
        if idx < 1 or idx > len(chapters):
            raise ToolError(f"chapter {idx} is out of range — "
                            f"{self.doc.prepared.title} has {len(chapters)}")
        return idx - 1  # humans say "chapter 3" for index 2

    def _open_chapter(self, start_from=None):
        chapter = self.doc.chapters[self.chapter_index]
        self._chunks = plan_chunks(chapter.paragraphs(),
                                   int(self.cfg["max_chunk_chars"]),
                                   chapter=self.chapter_index,
                                   start_from=start_from)
        self._lookahead = []
        self._exhausted = False
        self._prefetch = {}
        self._submitted = set()
        self._jump_para = None
        self._current_chunk = None

    def _start_thread(self):
        # bump under the lock: every caller holds it, and the epoch bump is
        # what retires any still-unwinding old thread (see __init__)
        self._epoch += 1
        # snapshot the CURRENT turn's speech gate: a read_aloud tool call
        # arrives while the turn is still talking, and narration may not
        # touch the voice until that reply has finished speaking
        session = self.session
        self._turn_gate = (getattr(session, "turn_speech_gate", None)
                           if session is not None else None)
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="riko-reading")
        self._thread.start()

    def _await_turn_gate(self, stale) -> bool:
        """Once per narration run, before the first clip: wait until the
        current turn's speech has finished (docs/READ_ALOUD.md). False =
        interrupted (stop/pause/newer run) while waiting. Returns True for
        runs with no session or an already-finished turn."""
        gate, self._turn_gate = self._turn_gate, None
        if gate is None:
            return True
        deadline = time.monotonic() + 300.0
        while not gate.is_set():
            if self._stop.is_set() or self._pause_flag.is_set() or stale():
                return False
            if time.monotonic() > deadline:
                print("[reading] still waiting for the current turn to "
                      "finish talking", flush=True)
                break
            self._sleep(0.05)
        return not (self._stop.is_set() or self._pause_flag.is_set()
                    or stale())

    # ── pause / stop / resume ────────────────────────────────
    def pause(self, by: str = "tray") -> dict:
        with self._lock:
            if self.state != "reading":
                return {"message": ("The book is already paused."
                                    if self.state == "paused" else
                                    "Nothing is reading right now."),
                        "state": self.state}
            self.state = "paused"
            self.paused_by = by
            self._pause_flag.set()
            title = self.doc.prepared.title if self.doc else "the book"
        self._stop_clip()  # NOW: stop the sentence she is on
        self._save("paused")
        self._changed()
        return {"message": f"Pausing {title} here.", "state": "paused"}

    def stop(self) -> dict:
        with self._lock:
            if self.doc is None or self.state == "idle":
                return {"message": "Nothing is reading right now.",
                        "state": "idle"}
            title = self.doc.prepared.title
            self._teardown_locked()
        self._save("stopped")
        self._changed()
        return {"message": f"Stopped reading {title}.", "state": "idle"}

    def _teardown_locked(self):
        """Kill the narrator thread; caller holds the lock and saves."""
        self.state = "idle"
        self._stop.set()
        self._stop_clip()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._thread = None

    def resume(self) -> dict:
        with self._lock:
            if self.state == "reading":
                return {"message": "She's already reading.", "state": "reading"}
            if self.state == "paused" and self.doc is not None:
                # contract: resume starts two sentences before the saved
                # sentence (or the paragraph start)
                start = sentences_before(
                    None, self.position[0], self.position[1],
                    int(self.cfg["resume_back_sentences"]))
                self._resume_locked(start)
                title = self.doc.prepared.title
                announce = True
            elif self.doc is None and self.bookmarks is not None:
                try:
                    b = self.bookmarks.latest_unfinished()
                except Exception:  # noqa: BLE001 — offline
                    b = None
                if b is None:
                    return {"message": "Nothing to resume — no open book "
                                       "and no unfinished bookmark.",
                            "state": "idle"}
                announce = False
            else:
                return {"message": "Nothing to resume.", "state": self.state}
        if not announce:
            from . import sources as sources_mod
            try:
                prepared = sources_mod._resolve_bookmark(
                    b, self.hub,
                    doc_converter=self.cfg.get("doc_converter", "auto"))
            except ToolError as exc:
                return {"message": str(exc), "state": self.state}
            out = self.start(prepared)
            out["message"] = f"Carrying on with {prepared.title}."
            return out
        self._save("reading", announce="resume")
        self._changed()
        return {"message": f"Carrying on with {title}, "
                           f"chapter {self.chapter_index + 1}.",
                "state": "reading"}

    def _resume_locked(self, start_from):
        self.state = "reading"
        self.paused_by = ""
        self._pause_flag.clear()
        self._stop.clear()
        self._open_chapter(start_from)
        self._start_thread()

    # ── navigation ───────────────────────────────────────────
    def _restart_on(self, *, chapter_index=None, start_from=None):
        """Stop the current narration and restart it at a position
        (chapter switch / previous paragraph)."""
        with self._lock:
            if self.doc is None or self.state == "idle":
                return {"message": "Nothing is reading right now.",
                        "state": self.state}
            self._teardown_locked()
            if chapter_index is not None:
                self.chapter_index = chapter_index
            self.position = (start_from or (0, 0))
            self._open_chapter(start_from)
            self.state = "reading"
            self._pause_flag.clear()
            self._stop.clear()
            self._start_thread()
            ch = self.doc.chapters[self.chapter_index]
            title = self.doc.prepared.title
        self._save("reading")
        self._changed()
        return ch, title

    def next_chapter(self) -> dict:
        with self._lock:
            if self.doc is None or self.state == "idle":
                return {"message": "Nothing is reading right now.",
                        "state": self.state}
            if self.chapter_index + 1 >= len(self.doc.chapters):
                return {"message": f"That's the end of "
                                   f"{self.doc.prepared.title}.",
                        "state": self.state}
            idx = self.chapter_index + 1
        ch, title = self._restart_on(chapter_index=idx)
        return {"message": f"Chapter {idx + 1} of {title}: {ch.title}.",
                "state": "reading"}

    def previous_chapter(self) -> dict:
        with self._lock:
            if self.doc is None or self.state == "idle":
                return {"message": "Nothing is reading right now.",
                        "state": self.state}
            if self.chapter_index == 0:
                return {"message": "We're already in the first chapter.",
                        "state": self.state}
            idx = self.chapter_index - 1
        ch, title = self._restart_on(chapter_index=idx)
        return {"message": f"Back to chapter {idx + 1} of {title}: "
                           f"{ch.title}.", "state": "reading"}

    def goto_chapter(self, chapter) -> dict:
        with self._lock:
            if self.doc is None or self.state == "idle":
                return {"message": "Nothing is reading right now.",
                        "state": self.state}
            target = self._chapter_target(chapter)
        ch, title = self._restart_on(chapter_index=target)
        return {"message": f"Chapter {target + 1} of {title}: {ch.title}.",
                "state": "reading"}

    def _current_para(self) -> int:
        if self._current_chunk is not None:
            return self._current_chunk.sentences[0].para
        return self.position[0]

    def next_paragraph(self) -> dict:
        """Skip the rest of this chunk and carry on at the next paragraph
        (chapter end rides the normal chapter advance)."""
        with self._lock:
            if self.doc is None or self.state == "idle":
                return {"message": "Nothing is reading right now.",
                        "state": self.state}
            target = self._current_para() + 1
            self._jump_para = target
            was_reading = self.state == "reading"
        if was_reading:
            self._stop_clip()  # the loop picks the jump up after the clip
            return {"message": "Skipping ahead.", "state": self.state}
        # paused: restart from the target paragraph right away
        self._restart_on(start_from=(target, 0))
        self._save("reading")
        return {"message": "Skipping ahead.", "state": "reading"}

    def previous_paragraph(self) -> dict:
        with self._lock:
            if self.doc is None or self.state == "idle":
                return {"message": "Nothing is reading right now.",
                        "state": self.state}
            cur = self._current_para()
            target = max(0, cur - 1)
            if cur == 0 and self.position[0] == 0:
                return {"message": "We're at the start of this chapter "
                                   "already.", "state": self.state}
        self._restart_on(start_from=(target, 0))
        self._save("reading")
        return {"message": "Going back a paragraph.", "state": "reading"}

    # ── the control surface (tools + ctl + tray + phrases) ───
    def control(self, action: str, chapter=None) -> dict:
        action = str(action or "").strip().lower()
        if action == "pause":
            return self.pause("tray")
        if action == "resume":
            return self.resume()
        if action == "stop":
            return self.stop()
        if action == "next_paragraph":
            return self.next_paragraph()
        if action == "previous_paragraph":
            return self.previous_paragraph()
        if action == "next_chapter":
            return self.next_chapter()
        if action == "previous_chapter":
            return self.previous_chapter()
        if action == "goto_chapter":
            if chapter in (None, ""):
                raise ToolError("reading_control: goto_chapter needs "
                                "chapter (a number or title)")
            return self.goto_chapter(chapter)
        if action == "where":
            st = self.status()
            if st["state"] == "idle":
                return {"message": st["message"], "state": "idle"}
            return {"message": phrases.where_are_we(st), "state": st["state"]}
        raise ToolError(f"reading_control: unknown action {action!r}")

    # ── session hooks ────────────────────────────────────────
    def on_new_turn(self):
        """A new turn (PTT press, accepted VAD segment, typed text, fired
        timer) pauses reading at the current sentence first."""
        if self.state == "reading":
            self.pause("turn")

    def on_persona_switch(self):
        """Persona switch mid-book: pause; the next carry-on uses the new
        persona's voice (the bookmark records the switcher)."""
        if self.state == "reading":
            self.pause("persona")
        elif self.state == "paused":
            self._save("paused")

    def route(self, text: str) -> tuple:
        """session.reading_filter: fast-path control phrases while a
        session is active/paused. Returns (handled, replacement)."""
        if self.state not in ("reading", "paused"):
            return (False, None)
        action = phrases.match(text)
        if action is None:
            return (False, None)
        if action == "where":
            self._speak_local(phrases.where_are_we(self.status()))
            return (True, None)
        self.control(action)
        return (True, None)

    def _speak_local(self, sentence: str):
        """"Where are we" is answered locally in her voice via /api/tts."""
        from .wavcache import write_wav
        if self.hub is None:
            viewer.emit("say", text=sentence)
            return
        try:
            data = self.hub.tts_audio(_spoken(sentence),
                                      persona=self._persona_id() or None,
                                      speed=self.speed)
            wav = write_wav(self._cache_dir(), "where", data)
        except Exception:  # noqa: BLE001 — answer in the bubble at least
            viewer.emit("say", text=sentence)
            return
        self._duck(True)
        try:
            with self.viewer.play_lock:
                self.viewer.play(wav, sentence, emotion="neutral")
        finally:
            self._duck(False)

    def _cache_dir(self) -> Path:
        if self._wav_dir is None:
            from .sources import cache_dir
            self._wav_dir = cache_dir() / "wav"
        return self._wav_dir

    # ── the narrator thread ──────────────────────────────────
    def _run(self):
        finished = False
        epoch = self._epoch  # this thread's generation (see _start_thread)

        def stale() -> bool:
            return self._epoch != epoch
        self._hold(True)  # she must not hear herself while clips play
        try:
            idx = 0
            while (not self._stop.is_set() and not self._pause_flag.is_set()
                   and not stale()):
                jump = self._jump_para
                if jump is not None:
                    # skip forward to the first chunk starting at/after the
                    # target paragraph (lazy scan; chunks stay un-synthesised)
                    while True:
                        c = self._chunk_at(idx)
                        if c is None or c.sentences[0].para >= jump:
                            break
                        idx += 1
                    with self._lock:
                        self._jump_para = None
                    if c is None:
                        idx = len(self._lookahead)  # let advance handle it
                chunk = self._chunk_at(idx)
                if chunk is None:
                    if not self._advance_chapter():
                        finished = True
                        break
                    idx = 0
                    continue
                try:
                    wav = self._await_wav(idx, chunk)
                except HubError as exc:
                    self._fail(f"voice synthesis failed: {exc}")
                    break
                if (self._stop.is_set() or self._pause_flag.is_set()
                        or stale()):
                    break
                if not self._await_turn_gate(stale):
                    break  # interrupted while the turn was still talking
                self._current_chunk = chunk
                self._prefetch_more(idx)
                self._duck(True)
                report = None
                try:
                    with self.viewer.play_lock:
                        if not (self._stop.is_set()
                                or self._pause_flag.is_set()
                                or stale()):
                            report = self.viewer.play(wav, chunk.bubble,
                                                      emotion="neutral")
                finally:
                    self._duck(False)
                if (self._stop.is_set() or self._pause_flag.is_set()
                        or stale()):
                    break  # interrupted: position stays at the last full chunk
                if report not in (None, "ended"):
                    # the page did NOT actually speak this sentence (404'd
                    # clip, dropped load, silent page): the bookmark must
                    # not count it — an unheard doc is not 'finished'
                    if report == "stopped" and self._jump_para is not None:
                        continue  # deliberate skip-ahead handles the jump
                    self._fail(f"the page did not play this sentence "
                               f"(report: {report})")
                    break
                self._spoke_any = True
                self.position = chunk.end_pos()
                idx += 1
                if idx % max(1, int(self.cfg["save_every_chunks"])) == 0:
                    self._save("reading")
                # listen gap: re-arm the VAD so "pause"/"next chapter" can
                # be spoken BETWEEN chunks (barge-in, README note)
                self._hold(False)
                self._sleep(max(0, int(self.cfg["listen_gap_ms"])) / 1000.0)
                if self._pause_flag.is_set() or self._stop.is_set() \
                        or self._jump_para is not None:
                    continue
                self._hold(True)
        except Exception as exc:  # noqa: BLE001 — one bad chapter, not the app
            self._fail(f"reading stopped: {type(exc).__name__}: {exc}")
        finally:
            self._hold(False)  # undo the run-level hold NOW
            tail = self._spoke_any
            self._spoke_any = False
        if tail:
            # her voice just ended: mark the echo era and let it settle
            # (same guard as the worker's turn finally)
            if (self.session is not None
                    and getattr(self.session, "_vad", None) is not None):
                try:
                    self.session._vad.tail()
                    self._sleep(self.session._echo_tail_seconds())
                except Exception:  # noqa: BLE001
                    pass
        with self._lock:
            if (self._stop.is_set() or self._pause_flag.is_set()
                    or self._epoch != epoch):
                return  # stop()/pause()/chapter-switch/restart already saved
            if finished and self.doc is not None:
                self.state = "idle"
                self._save("finished")
                viewer.emit("say",
                            text=f"That's the end of {self.doc.prepared.title}.")
                self._changed()

    def _chunk_at(self, idx: int):
        while len(self._lookahead) <= idx and not self._exhausted:
            nxt = next(self._chunks, None)
            if nxt is None:
                self._exhausted = True
                return None
            self._lookahead.append(nxt)
        return self._lookahead[idx] if idx < len(self._lookahead) else None

    def _advance_chapter(self) -> bool:
        """Chapter ended: move to the next one silently (no chat between
        chapters). False = the book is finished."""
        with self._lock:
            if self.chapter_index + 1 >= len(self.doc.chapters):
                return False
            self.chapter_index += 1
            self.position = (0, 0)
            self._open_chapter()
        self._save("reading")
        return True

    def _fail(self, message: str):
        print(f"[reading] {message}", flush=True)
        viewer.emit("error", text=message)
        with self._lock:
            self.state = "paused"
            self.paused_by = "error"
            self._pause_flag.set()
        self._save("paused")
        self._changed()

    # ── synthesis + prefetch ─────────────────────────────────
    def _synth(self, seq: int, chunk) -> Path:
        from .wavcache import write_wav
        text = _spoken(chunk.text)
        persona = self._persona_id() or None
        speed = self.speed
        try:
            data = self.hub.tts_audio(text, persona=persona, speed=speed)
        except HubUnreachable:
            raise
        except HubError as exc:
            if exc.status == 422 and abs(speed - 1.0) > 1e-6:
                # a hub that predates `speed`: plain voice is honest
                data = self.hub.tts_audio(text, persona=persona)
            else:
                raise
        return write_wav(self._cache_dir(), f"chunk-{seq}", data)

    def _prefetch_more(self, idx: int):
        """Queue synthesis for the next chunks. The executor has ONE
        worker, so requests leave in chunk order (gapless playback)."""
        ahead = max(0, min(2, int(self.cfg["prefetch"])))
        if ahead == 0 or self.hub is None:
            return
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=1,
                                            thread_name_prefix="riko-tts")
        for offset in range(1, ahead + 1):
            target = idx + offset
            if target in self._submitted:
                continue
            chunk = self._chunk_at(target)
            if chunk is None:
                break
            self._submitted.add(target)
            self._prefetch[target] = self._pool.submit(self._synth,
                                                       target, chunk)

    def _await_wav(self, idx: int, chunk) -> Path:
        fut = self._prefetch.pop(idx, None)
        if fut is not None:
            return fut.result(timeout=180)
        return self._synth(idx, chunk)

    # ── bookmarks ────────────────────────────────────────────
    def _bookmark_body(self, status: str) -> dict:
        p = self.doc.prepared
        chapter_index = self.chapter_index
        para, sent = self.position
        if status == "finished":
            chapter_index = len(self.doc.chapters) - 1
        chapter_title = (self.doc.chapters[chapter_index].title
                         if chapter_index < len(self.doc.chapters) else "")
        return {
            "title": p.title,
            "source": dict(p.source),
            "format": p.format,
            "size_bytes": p.size_bytes,
            "chapters_total": len(self.doc.chapters),
            "chapter_index": chapter_index,
            "chapter_title": chapter_title,
            "paragraph_index": para,
            "sentence_index": sent,
            # finished = every chunk was REALLY played (the caller only
            # marks finished on 'ended' reports): progress is complete too
            "progress": 1.0 if status == "finished" else round(self._progress(), 4),
            "status": status,
            "persona": self._persona_id() or "unknown",
        }

    def _save(self, status: str, announce: str | None = None):
        if self.doc is None or self.bookmarks is None:
            return
        try:
            self.bookmarks.save(self.doc.prepared.doc_key,
                                self._bookmark_body(status),
                                announce=announce)
        except Exception as exc:  # noqa: BLE001
            print(f"[reading] bookmark save failed: {exc}", flush=True)

    # ── hub events ───────────────────────────────────────────
    def on_hub_event(self, kind: str, ev: dict) -> bool:
        """Handle reading_* hub events; True = consumed."""
        if kind == "reading_changed":
            if self.bookmarks is not None:
                self.bookmarks.invalidate()
            return True
        if kind == "reading_resume":
            key = str((ev or {}).get("doc_key") or "")
            if not key or self.hub is None:
                return True
            bookmark = None
            try:
                bookmark = self.hub.reading_get(key)
            except HubError:
                bookmark = None
            with self._lock:
                cur_source = (self.doc.prepared.source or {} if self.doc
                              else {})
                ev_source = (bookmark or {}).get("source") or {}
                same = (self.doc is not None and self.state == "paused"
                        and (self.doc.prepared.doc_key == key
                             or (ev_source.get("path")
                                 and ev_source.get("path")
                                 == cur_source.get("path"))))
            if same:
                self.resume()
                return True
            if bookmark is None:
                viewer.emit("error", text=f"reading: no bookmark {key}")
                return True
            from . import sources as sources_mod
            try:
                prepared = sources_mod._resolve_bookmark(
                    bookmark, self.hub,
                    doc_converter=self.cfg.get("doc_converter", "auto"))
            except ToolError as exc:
                viewer.emit("error", text=f"reading: {exc}")
                return True
            try:
                self.start(prepared)
            except ToolError as exc:
                viewer.emit("error", text=str(exc))
            return True
        if kind == "reading_start":
            ev = ev or {}
            from . import sources as sources_mod
            try:
                prepared = sources_mod._from_upload(
                    ev.get("upload_id", ""), ev.get("filename", ""),
                    self.hub,
                    doc_converter=self.cfg.get("doc_converter", "auto"))
                chapter = ev.get("chapter")
                self.start(prepared, chapter=chapter,
                           from_start=chapter is not None)
            except (ToolError, HubError) as exc:
                viewer.emit("error", text=f"reading: {exc}")
            except Exception as exc:  # noqa: BLE001
                viewer.emit("error", text=f"reading: {exc}")
            return True
        return False

    # ── lifecycle ────────────────────────────────────────────
    def shutdown(self):
        """App exit: bounded, best-effort (contract: 2 s)."""
        with self._lock:
            if self.state in ("reading", "paused") and self.doc is not None:
                self._teardown_locked()
                self.state = "paused"
                self._save("paused")
                self.state = "idle"
