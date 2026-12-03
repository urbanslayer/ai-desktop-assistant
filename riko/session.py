"""One conversation, driven from anywhere: the terminal, the desktop app, or riko-ctl.

Turns (typed text, a recorded clip, or a persona switch) go into a queue and
a single worker thread handles them in order:

    clip -> asr.transcribe -> text -> hub.chat -> tts (this PC, or the
    hub's audio_url with tts: hub) -> viewer.play

Every step is reported to the avatar page as a UI event, so the desktop
window can show "listening...", "thinking...", her speech bubble, and swap
the VRM when the persona changes — by keyword, riko-ctl or another client.
"""
import collections
import json
import queue
import threading
import time
from typing import Callable, Optional

from riko import appstate, asr, client_tools, hub_client, name_gate, tts, viewer
from riko.music import dance as music_dance

ECHO_TAIL_MS_DEFAULT = 200  # VAD stays paused this long after her voice ends
                            # (echo guard); override: desktop.always_listen.echo_tail_ms
LISTEN_MODES = ("push_to_talk", "always")
MUSIC_RECONCILE_S = 5.0     # fast-path hub-confirm dedupe window (ticker)


class Session:
    def __init__(self, cfg, source="desktop"):
        self.cfg = cfg
        self.source = source  # stamped on every message the hub stores
        self.hub = hub_client.get()
        hub_client.note_active(self.hub.state())  # who is active right now?
        # riko/music/mpris.py subscribes here to receive every reconciled
        # now_playing snapshot (same dict as the music:state command);
        # desktop.py wires it. None = no MPRIS export (docs/SOLOIST.md).
        self.on_music_state: Optional[Callable[[dict], None]] = None
        self.recorder = asr.Recorder()
        self._turns = queue.Queue()
        self._hub_audio_down = False  # hub voice trouble: print once, not per turn
        self._start_greet_done = False  # the app-start hello happens exactly once
        # ── listening mode (push_to_talk | always) ───────────────────
        # The runtime choice is persisted (~/.config/riko/listen_mode.json);
        # desktop.listen_mode in the yaml only seeds the initial default.
        cfg_mode = str((cfg.get("desktop") or {}).get("listen_mode") or "push_to_talk")
        mode = appstate.load_mode() or cfg_mode
        self.listen_mode = mode if mode in LISTEN_MODES else "push_to_talk"
        self.on_listen_mode: Optional[Callable[[str], None]] = None  # desktop.py: refreshes the tray
        # ── name gate for always mode (riko/name_gate.py) ───────────────
        # On, VAD utterances only pass when they address the active persona
        # (hub name + keywords + listen.name_aliases) — or another persona,
        # which routes through the hub switch. Push-to-talk and typed text
        # are intent and never gated. The choice is persisted next to the
        # mode (~/.config/riko/listen_name_gate.json); $RIKO_NAME_GATE and
        # listen.name_gate in the yaml seed it.
        self.name_gate = name_gate.resolve_initial_gate(cfg)
        self.on_name_gate: Optional[Callable[[bool], None]] = None  # desktop.py: tray tick
        self._gate_window = name_gate.FollowWindow(name_gate.follow_up_seconds(cfg))
        self._gate_any = name_gate.any_persona_enabled(cfg)
        self._gate_cache = None  # (fresh_until, active_id, entries): personas + aliases
        self._gate_seen_active = None  # last active persona id seen at a gate check
        self._vad = None             # asr.AlwaysListener while always mode runs
        self._vad_holds = 0          # >0 = VAD paused (thinking/speaking/Space held)
        self._vad_lock = threading.Lock()
        self._spoke_last_turn = False  # worker-only: did the last turn make sound?
        # Music phase 1 (docs/SPOTIFY_NOTES.md): desktop.py wires a ducking
        # hook around speech — fn(True) when she starts talking, fn(False)
        # when she stops. None = no ducking (hub-only runs).
        self.on_speak: Optional[Callable[[bool], None]] = None
        # ── hub live events (docs/TIMERS.md D) ──────────────────────────
        self.on_timer_notice: Optional[Callable[[str, str], None]] = None  # desktop.py: tray
        # Dictation router (docs/TYPING.md §8), wired by desktop.py:
        # fn(text) -> (handled, replacement). handled=True consumes the
        # utterance client-side (typed into the pinned window / control
        # phrase): no hub turn, no reply. Otherwise `replacement` (when a
        # str) replaces the text for the normal chat turn (vocative strip).
        self.dictation_filter: Optional[Callable[[str], tuple]] = None
        # Read-aloud router + hooks (docs/READ_ALOUD.md), wired by desktop.py:
        # reading_filter(text) -> (handled, replacement) matches the local
        # control phrases while a book is open; on_new_turn fires the moment
        # any new turn starts (PTT press, accepted VAD segment, typed text,
        # fired timer) so narration pauses before she speaks; reading_event
        # receives reading_* hub events.
        self.reading_filter: Optional[Callable[[str], tuple]] = None
        self.on_new_turn: Optional[Callable[[], None]] = None
        self.reading_event: Optional[Callable[[str, dict], None]] = None
        # docs/READ_ALOUD.md: "narration starts after the current turn's
        # speech has finished". The worker swaps in a fresh UNSET event at
        # every turn start and sets it in the finally once the turn's speech
        # is over; ReadingManager waits on it before touching the voice
        # (a read_aloud tool call lands mid-turn, while the reply is still
        # on its way to the page — the unheard-narration bug of 2026-11-19).
        self.turn_speech_gate = threading.Event()
        self.turn_speech_gate.set()
        self._events_stop = None     # stop Event of the events follower thread
        # song ticker fast path (docs/SPOTIFY_NOTES.md): (uri, playing,
        # wall-clock) of the last snapshot forwarded from the desktop's
        # local Soloist listener; hub events matching it within the
        # reconcile window are confirmations, not new states (no flicker).
        self._music_fast = None
        # dance gate (docs/DANCE.md D1): last 'dance:state' page command, so
        # a re-broadcast of the same music snapshot never re-tells the page
        self._dance_cmd = None      # None = not emitted since boot
        # D3 verdict heartbeat: last verdict line + last console print
        self._verdict_line = None
        self._verdict_printed = float("-inf")
        self._music_state = None    # latest reconciled snapshot (the dance
                                    # seed answers questions about THIS song)
        # round MA4 (docs/MUSIC_ASSISTANT.md): the PC's OWN Music Assistant
        # player (desktop companion) as a second now-playing source, fed by
        # riko/music/ma_companion.PcPlayerState from the HUB's state only
        # (never the companion's MPRIS, which mirrors remote queues).
        self._spotify_snap = None   # latest Spotify-side snapshot
        self._ma_snap = None        # latest PC-MA snapshot (None = none)
        self.music_ma_player = ""   # the PC's registered MA player name
        # local Soloist active-device witness (docs/DANCE.md live bug
        # D1.1-desktop): the hub's now-playing snapshot carries no device
        # name (Spotify's currently-playing endpoint has no device object),
        # so an empty-device verdict is decided ONLY by the desktop's local
        # Soloist feed — the same is_active signal ducking reads. True /
        # False = the feed's latest report; None = no local feed (never
        # dance on a deviceless guess). Written from the feed thread.
        self._local_active: Optional[bool] = None
        self._local_active_lock = threading.Lock()
        self._timer_lock = threading.Lock()
        self._timer_played = collections.deque(maxlen=512)   # message_ids already queued to speak
        self._timer_noticed = collections.deque(maxlen=512)  # message_ids already sent to the tray
        self._action_lock = threading.Lock()
        self._action_played = collections.deque(maxlen=512)  # 'action' event seqs already forwarded
        if self.listen_mode == "always" and self.source == "desktop":
            if not self._vad_start():
                self.listen_mode = "push_to_talk"
            else:
                print("[listen] always on")
        threading.Thread(target=self._worker, daemon=True, name="riko-session").start()

    # ── Listening mode ───────────────────────────────────────
    def _vad_cfg(self):
        return dict((self.cfg.get("desktop") or {}).get("always_listen") or {})

    def _echo_tail_seconds(self):
        """Echo guard after her voice ends, from desktop.always_listen.echo_tail_ms."""
        try:
            ms = float(self._vad_cfg().get("echo_tail_ms", ECHO_TAIL_MS_DEFAULT))
        except (TypeError, ValueError):
            ms = float(ECHO_TAIL_MS_DEFAULT)
        return min(max(ms, 0.0), 2000.0) / 1000.0

    def _vad_start(self):
        """Open the continuous mic stream. False = broken mic (caller falls back)."""
        if self._vad is None:
            try:
                # VAD-originated clips carry the Silero stats the noise
                # filter weighs (no pill, evidence filter — see _turn).
                self._vad = asr.AlwaysListener(
                    lambda wav, stats=None: self.submit_audio(
                        wav, source="vad", vad_stats=stats),
                    cfg=self._vad_cfg())
            except Exception as e:  # even constructing can fail (no numpy/sounddevice)
                print(f"[listen] always-listen can't start: {e} — staying with push-to-talk")
                return False
            with self._vad_lock:
                self._vad_holds = 0  # a fresh listener is never paused (a toggle
                # mid-turn may have left a stale count from the closed one)
        try:
            self._vad.start()
        except Exception as e:
            print(f"[listen] always-listen can't open the mic: {e} — "
                  "staying with push-to-talk")
            self._vad = None
            return False
        return True

    def set_listen_mode(self, mode, persist=True):
        """Switch ears: hold Space (with the listening pill) or hands-free VAD."""
        if mode not in LISTEN_MODES:
            raise ValueError(f"unknown listen mode {mode!r} "
                             f"(use {LISTEN_MODES[0]} or {LISTEN_MODES[1]})")
        if mode == self.listen_mode:
            return
        if mode == "always":
            if not self._vad_start():
                # dead mic: printed once, stay with push-to-talk, don't persist
                if self.on_listen_mode:
                    self.on_listen_mode(self.listen_mode)
                return
            self.listen_mode = mode
            print("[listen] always on")
        else:
            vad_ref = self._vad
            self._vad = None
            self.listen_mode = mode
            print("[listen] push-to-talk")
            if vad_ref is not None:
                # Never close the mic on the caller: this is often the Qt
                # thread (L key / tray) or the riko-ctl HTTP thread, and the
                # reader thread must dismantle its own PortAudio stream
                # without a foreign close racing it. Hand the shutdown to a
                # short-lived thread and update the tray/UI right away.
                threading.Thread(target=vad_ref.close, daemon=True,
                                 name="riko-vad-close").start()
        if persist:
            appstate.save_mode(mode)  # remembered for the next start
        if self.on_listen_mode:
            self.on_listen_mode(self.listen_mode)

    def toggle_listen_mode(self):
        self.set_listen_mode("always" if self.listen_mode == "push_to_talk"
                             else "push_to_talk")

    # ── Name gate (always mode only) ─────────────────────────
    def set_name_gate(self, on, persist=True):
        """The tray's 'Only when I say her name' / riko-ctl name-gate. The
        gate only bites in always mode: push-to-talk is already intent."""
        on = bool(on)
        if on != self.name_gate:
            self.name_gate = on
            print(f"[listen] name gate {'on — only when you say her name' if on else 'off'}")
            if persist:
                appstate.save_name_gate(on)
        if self.on_name_gate:  # keep the tray honest even for no-op sets
            self.on_name_gate(self.name_gate)

    def _gate_entries(self):
        """The personas that can be addressed: hub name + keywords + the
        configured aliases, active one flagged. Refreshed on persona
        switches and whenever this cache goes stale (name_gate TTL)."""
        active = hub_client.active_persona() or {}
        active_id = active.get("id")
        now = time.monotonic()
        cache = self._gate_cache
        if cache and cache[1] == active_id and now < cache[0]:
            return cache[2]
        try:
            listed = self.hub.personas()
        except Exception:  # hub hiccup: the active persona can still answer
            listed = None
        if not listed:
            listed = [active] if active else []
        entries = name_gate.build_entries(self.cfg, listed, active_id)
        if active_id and not any(e["id"] == active_id for e in entries):
            entries.insert(0, {"id": active_id,
                               "name": active.get("name") or active_id,
                               "names": name_gate.persona_names(
                                   active, name_gate.alias_map(self.cfg).get(active_id)),
                               "active": True})
        self._gate_cache = (now + name_gate.PERSONA_CACHE_TTL, active_id, entries)
        return entries

    def _gate_refresh(self):
        self._gate_cache = None

    def _gate_switch(self, entry):
        """Addressed a DIFFERENT persona by name: switch through the hub's
        own path (POST /api/active — the same call the tray menu makes), then
        the utterance goes on to the newly active persona."""
        print(f"[asr] addressed {entry['name']}: switching")
        self._gate_window.close()  # a persona switch always resets the window
        try:
            state = self.hub.set_active(entry["id"])
        except Exception as e:
            print(f"[listen] switch to {entry['name']} failed: {e}")
            return
        hub_client.announce_persona(state)
        self._gate_refresh()

    def _gate_accept(self, text) -> bool:
        """Worker-thread gate decision for one VAD utterance (already
        corrected). True = send it; the follow-up window restarts."""
        active_id = (hub_client.active_persona() or {}).get("id")
        if (self._gate_seen_active is not None and active_id
                and active_id != self._gate_seen_active):
            # a switch made elsewhere (web page, another PC, the poller):
            # new persona, new name to say — the window is over
            self._gate_window.close()
        self._gate_seen_active = active_id
        active_hit, other = name_gate.find_mention(text, self._gate_entries())
        if other is not None and self._gate_any:
            self._gate_switch(other)
        elif active_hit is None and not self._gate_window.open():
            print(f"[asr] ignored (no name): {text[:40]}")
            return False
        self._gate_window.restart()
        return True

    def _vad_hold(self, on):
        """Pause (drop frames, reset state) or resume the VAD."""
        if self._vad is None:
            return
        with self._vad_lock:
            self._vad_holds += 1 if on else -1
            if self._vad_holds > 0:
                self._vad.pause()
            elif self._vad_holds == 0:
                self._vad.resume()

    def _new_turn(self):
        """A new turn started (PTT press / accepted segment / typed / timer):
        read-aloud pauses at the current sentence FIRST. Never fatal."""
        fn = self.on_new_turn
        if fn is None:
            return
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            print(f"[reading] new-turn hook failed: {type(e).__name__}: {e}")

    def close(self):
        """Release the mic and the events follower on shutdown."""
        if self._vad is not None:
            self._vad.close()
            self._vad = None
        if self._events_stop is not None:
            self._events_stop.set()

    # ── Ways in ──────────────────────────────────────────────
    def greet_on_start(self, page_timeout=120.0, ready_timeout=20.0):
        """Say hello once when the app starts (desktop.py / main.py call this
        at startup; desktop.greet_on_start in character_config.yaml, on by
        default).

        Runs on its own thread, so startup never blocks. It waits for the
        avatar page to open — its first /next poll lands when the VRM has
        loaded — and then for the page to report it is AUDIO-READY: polls
        marked /next?r=1 mean the VRM is attached, frames are being painted
        and the AudioContext's output clock is advancing (client/js/
        voice_gate.js). Starting the greeting earlier burned its head into
        silent dead air while the audio output stream was still opening: the
        bubble showed the whole line but only the tail was heard. If a page
        never raises the flag (old cached page, odd browser), greet anyway
        after ready_timeout rather than never saying hello.
        Then queue the SAME greeting turn a persona switch speaks: the active
        persona's greeting in a happy bubble, in her voice (the hub's greeting
        audio with tts: hub, this PC's TTS otherwise, bubble only with tts: none).
        Because it lands seconds after wake, it rides the startup wave instead
        of adding a second one, and it never touches the hub's chat history.
        A second call does nothing (reconnects and polls must not re-greet).
        """
        if self._start_greet_done:
            return
        self._start_greet_done = True
        if not (self.cfg.get("desktop") or {}).get("greet_on_start", True):
            return
        active = hub_client.active_persona()
        if not active:
            print("[greet] the hub has no active persona; skipping the hello")
            return

        def wait_and_greet():
            deadline = time.monotonic() + page_timeout
            while not viewer.page_open() and time.monotonic() < deadline:
                time.sleep(0.1)
            if not viewer.page_open():
                print("[greet] the avatar page never loaded; skipping the hello")
                return
            ready_by = min(time.monotonic() + ready_timeout, deadline)
            while not viewer.page_ready() and time.monotonic() < ready_by:
                time.sleep(0.1)
            if not viewer.page_ready():
                print("[greet] the page never said its audio was ready; greeting anyway")
            self._turns.put(("greet", dict(active)))

        threading.Thread(target=wait_and_greet, daemon=True, name="riko-greet").start()

    def submit_text(self, text):
        text = str(text).strip()
        if not text:
            return
        self._new_turn()  # typed text pauses read-aloud too
        viewer.emit("heard", text=text)
        self._turns.put(("text", text))

    def submit_audio(self, wav_bytes, source="ptt", vad_stats=None):
        """Queue a recorded clip. source='ptt' = a deliberate recording (Space,
        Enter in the terminal); source='vad' = an always-mode segment, with
        vad_stats = the Silero numbers the segmenter measured (seconds,
        voiced_seconds, mean_prob). The turn behaves differently: VAD segments
        show no 'hearing' pill and are judged on Whisper+Silero evidence
        (real short 'Thank you.'s pass); PTT clips show it and only drop on
        an empty transcript."""
        self._turns.put(("audio", (wav_bytes, source, vad_stats)))

    def switch_persona(self, name):
        """Switch by id, name or keyword — raises HubError (404) if nothing matches.
        The page reloads the avatar right away; the greeting is spoken on the worker."""
        state = self.hub.set_active(name)
        hub_client.announce_persona(state)
        active = state["active"]
        print(f"[persona] {active['name']} is in now")
        # New persona, new name to say: the follow-up window closes and the
        # gate's persona snapshot is rebuilt on the next utterance.
        self._gate_window.close()
        self._gate_refresh()
        self._turns.put(("greet", active))
        return active

    def persona_next(self):
        """Cycle to the next persona on the hub (wraps around to the first).
        Announced exactly like any other switch; returns the new active persona."""
        listed = self.hub.personas()
        if not listed:
            raise hub_client.HubError("persona-next: the hub has no personas")
        ids = [p["id"] for p in listed]
        active_id = (hub_client.active_persona() or {}).get("id")
        nxt = listed[(ids.index(active_id) + 1) % len(listed)] if active_id in ids else listed[0]
        return self.switch_persona(nxt["id"])

    # ── Hub live events (docs/TIMERS.md D) ───────────────────
    def follow_hub_events(self, wait=25.0):
        """Follow the hub's events long-poll so turns the HUB starts — fired
        timers — reach her like any other reply (docs/TIMERS.md D). The
        desktop app starts this in hub mode; idempotent. Timer replies queue
        into the worker, so they wait behind whatever she is doing now and
        ride the same VAD hold / echo tail as a normal turn."""
        if self._events_stop is None:
            self._events_stop = hub_client.start_events_follower(
                self._on_hub_event, client=self.hub, wait=wait)
            threading.Thread(target=self._seed_now_playing,
                             daemon=True).start()

    def _seed_now_playing(self):
        """Late-client seed for the song ticker (docs/SPOTIFY_NOTES.md): the
        page opens mid-song, so ask the hub once what is playing. Best
        effort: 409 (not connected) or any hub hiccup means no ticker."""
        try:
            snap = hub_client.get().spotify_now_playing()
        except Exception:
            return
        if isinstance(snap, dict) and (snap.get("uri") or snap.get("track")):
            self._spotify_in(snap)

    def _on_now_playing(self, ev):
        """now_playing event (follower thread) -> page ticker command.
        Forwarded even when empty: the idle snapshot (uri '') is exactly
        what tells the page to hide the ticker now. A hub event that
        CONFIRMS the fast path's last local Soloist snapshot (same uri +
        playing, inside MUSIC_RECONCILE_S) is skipped — the page already
        painted that state; re-sending it would double-paint, and the
        hub is by definition the slower witness of the same change."""
        fast = self._music_fast
        if fast is not None and \
                time.time() - fast[2] < MUSIC_RECONCILE_S and \
                str(ev.get("uri") or "") == fast[0] and \
                bool(ev.get("playing")) == fast[1]:
            return
        self._spotify_in(ev)

    def music_local(self, snap):
        """FAST PATH (docs/SPOTIFY_NOTES.md): the desktop's Soloist
        listener saw a local playback change. Forward it to the page at
        once (sub-second ticker, zero Spotify calls) and nudge the hub's
        fast poll so its authoritative now_playing event confirms or
        replaces this snapshot — newer state always wins. Called from the
        listener thread (never Qt); the nudge is best effort."""
        self._music_fast = (str(snap.get("uri") or ""),
                            bool(snap.get("playing")), time.time())
        self._spotify_in(snap)
        try:
            self.hub.spotify_wake()
        except Exception:
            pass  # old hub / offline: the idle watch still notices

    # ── round MA4: reconcile Spotify with the PC's own MA player ────────
    def _ma_wins(self):
        """The PC's own MA player is the ticker/dance source while it
        PLAYS, or while it is paused and Spotify isn't playing."""
        ma = getattr(self, "_ma_snap", None)
        if not isinstance(ma, dict):
            return False
        if ma.get("playing"):
            return True
        sp = getattr(self, "_spotify_snap", None)
        return not (isinstance(sp, dict) and sp.get("playing"))

    def _spotify_in(self, snap):
        """Every Spotify-side snapshot (hub event, Soloist fast path, seed)
        lands here: remembered always, painted unless the PC's own Music
        Assistant player is the current source."""
        if isinstance(snap, dict):
            self._spotify_snap = snap
        if self._ma_wins():
            return
        self._emit_music_state(snap)

    def set_music_ma(self, snap):
        """PcPlayerState.on_change: the PC's own MA player's snapshot
        (source 'music_assistant', from the hub's HA state) or None when
        it is not playing/paused. Re-paints the reconciled source."""
        self._ma_snap = dict(snap) if isinstance(snap, dict) else None
        if self._ma_wins():
            self._emit_music_state(self._ma_snap)
            return
        cur = getattr(self, "_music_state", None)
        if isinstance(cur, dict) and cur.get("source") == "music_assistant":
            # the MA song ended/stopped: back to Spotify's last state (an
            # empty snapshot hides the ticker and stops the groove)
            sp = getattr(self, "_spotify_snap", None)
            self._emit_music_state(sp if isinstance(sp, dict) else {})

    def music_ma_source(self):
        """The MA snapshot when it is the ticker's source (the desktop's
        ticker button then controls that player), else None."""
        cur = getattr(self, "_music_state", None)
        if isinstance(cur, dict) and cur.get("source") == "music_assistant":
            return dict(cur)
        return None

    # keys the ticker understands; the event envelope keys stay behind
    _MUSIC_KEYS = ("playing", "uri", "track", "artists", "album",
                   "duration_ms", "position_ms", "device", "context_uri")

    def _emit_music_state(self, snap):
        # remember the verdict's source: a later dance_seed (page ready,
        # tray toggle) must answer about the CURRENT song, not nothing
        if isinstance(snap, dict):
            self._music_state = snap
        payload = {k: snap.get(k) for k in self._MUSIC_KEYS if k in snap}
        viewer.emit("command", cmd="music:state " + json.dumps(
            payload, ensure_ascii=False))
        # the groove follows the SAME reconciled snapshot the ticker paints
        # (docs/DANCE.md D1) — ticker and dance can never disagree about
        # what is playing. Every music:state path lands here: hub events,
        # the Soloist fast path and the late-client seed.
        try:
            self._emit_dance_state(snap)
        except Exception as e:  # noqa: BLE001
            print(f"[dance] state emit failed: {e}", flush=True)

    def _dance_settings(self):
        """(enabled, bpm) from desktop.music. YAML parses on/off/yes/no as
        booleans, but a hand-edited file can also hold strings — both spell
        the same verdict here. dance_bpm is CLAMPED here: it is the groove's
        only tempo source, and the page may use the number as-is
        (docs/DANCE.md D1)."""
        m = (self.cfg.get("desktop") or {}).get("music") or {}
        raw = m.get("dance", True)
        if isinstance(raw, str):
            enabled = raw.strip().lower() in ("1", "true", "yes", "on")
        else:
            enabled = bool(raw)
        try:
            bpm = int(float(m.get("dance_bpm", 112)))
        except (TypeError, ValueError):
            bpm = 112
        return enabled, min(160, max(70, bpm))

    def _music_dance(self, snap):
        """(on, bpm) for a dance:state command. The player rule (music is
        actually playing on HER OWN player, never a phone speaker or
        another app) lives once in riko/music/dance.py; this adds only the
        owner's toggle and the fixed tempo. The local Soloist feed's
        active-state rides along as the witness for snapshots whose device
        the hub could not name (docs/DANCE.md live bug D1.1-desktop)."""
        m = (self.cfg.get("desktop") or {}).get("music") or {}
        enabled, bpm = self._dance_settings()
        return music_dance.should_dance(
            snap, enabled, str(m.get("device_name") or "Riko"),
            local_active=self._local_active,
            ma_player=getattr(self, "music_ma_player", "")), bpm

    @property
    def music_local_active(self):
        """Latest is_active from the desktop's local Soloist feed
        (None = no local witness). Thread-safe read."""
        with self._local_active_lock:
            return self._local_active

    def set_music_local_active(self, active):
        """The local Soloist feed's answer to 'is Soloist the active
        Connect device?' (device_changed / playback_state, docs/DANCE.md
        live bug D1.1-desktop). Called from the feed thread. Every change
        re-evaluates the dance verdict for the CURRENT song, so moving
        playback to or from the PC starts/stops the groove without waiting
        for a hub event (the dedupe in _emit_dance_state keeps this quiet
        when nothing about the verdict flips)."""
        active = None if active is None else bool(active)
        with self._local_active_lock:
            if active == self._local_active:
                return
            self._local_active = active
        try:
            if isinstance(self._music_state, dict):
                self._emit_dance_state(self._music_state)
        except Exception as e:  # noqa: BLE001
            print(f"[dance] local-active re-eval failed: {e}", flush=True)

    def _dance_log(self, on, snap):
        """Console trail for the owner: WHY the groove started/stopped
        (docs/DANCE.md D1.1). Device names and a flag only — never keys."""
        dev = str((snap or {}).get("device") or "")
        print(f"[dance] {'on' if on else 'off'} (device={dev}, "
              f"local_active={self.music_local_active})", flush=True)

    def _emit_dance_state(self, snap):
        """'dance:state {"on":bool,"bpm":int}' whenever the verdict for
        this snapshot differs from the last one the page was told
        (docs/DANCE.md D1: every change re-evaluates)."""
        on, bpm = self._music_dance(snap)
        cmd = "dance:state " + json.dumps({"on": on, "bpm": bpm})
        if cmd != self._dance_cmd:
            self._dance_cmd = cmd
            self._dance_log(on, snap)
            viewer.emit("command", cmd=cmd)
        # D3 diagnostic: the verdict side of GET /dance-state + the console
        # heartbeat (startup and every music:state, rate-limited on change)
        viewer.record_dance_state(verdict={
            "on": bool(on), "bpm": int(bpm),
            "device": str((snap or {}).get("device") or ""),
            "local_active": self.music_local_active})
        self._verdict_beat()

    def _verdict_beat(self, force=False):
        """One '[dance] verdict ...' console line (D3): always on startup
        (force) and on every music:state — instantly when the verdict
        changes, otherwise at most once per 30 s, so the owner's console
        can always show what the DESKTOP believes about the music even
        when the page side goes quiet."""
        snap = self._music_state if isinstance(self._music_state, dict) else {}
        on, bpm = self._music_dance(snap)
        # the CHANGE that bypasses the 30 s window is the VERDICT itself
        # (on/bpm); device and local_active are context printed alongside —
        # a witness flag flipping under an unchanged verdict stays quiet,
        # exactly like the page-command dedupe above.
        key = (bool(on), int(bpm))
        line = (f"on={1 if on else 0} bpm={bpm} "
                f"device={snap.get('device') or '-'} "
                f"local_active={self.music_local_active}")
        now = time.monotonic()
        if key != self._verdict_line:
            self._verdict_line = key
        elif not force and now - self._verdict_printed < 30.0:
            return
        self._verdict_printed = now
        print(f"[dance] verdict {line}", flush=True)

    def log_dance_verdict(self):
        """Force one verdict line (desktop startup, D3)."""
        self._verdict_beat(force=True)

    def dance_seed(self, snap=None):
        """Push the verdict once, dedup-free: the page just reported
        ready by asking for its music seed, or the tray dance checkbox
        flipped (docs/DANCE.md D1). Uses the latest reconciled snapshot
        when the caller has none fresher."""
        if not isinstance(snap, dict):
            snap = getattr(self, "_music_state", None)
        on, bpm = self._music_dance(snap)
        cmd = "dance:state " + json.dumps({"on": on, "bpm": bpm})
        self._dance_cmd = cmd
        self._dance_log(on, snap)
        viewer.emit("command", cmd=cmd)
        viewer.record_dance_state(verdict={
            "on": bool(on), "bpm": int(bpm),
            "device": str((snap or {}).get("device") or ""),
            "local_active": self.music_local_active})
        self._verdict_beat(force=True)   # the page just asked: fresh line
        # MPRIS export (riko/music/mpris.py): the SAME reconciled state goes
        # to the session-bus player. Best-effort like viewer.emit — a broken
        # hook must never break the ticker path.
        cb = getattr(self, "on_music_state", None)
        if isinstance(snap, dict) and snap.get("source") == "music_assistant":
            # Riko's own MPRIS mirrors Spotify only (round MA4): the
            # companion publishes its own MPRIS for the MA player
            snap = getattr(self, "_spotify_snap", None)
        if cb is not None and isinstance(snap, dict):
            try:
                cb(dict(snap))
            except Exception as e:
                print(f"[music] state hook failed: {e}", flush=True)

    def _on_action_preview(self, ev):
        """'action' event = the web Animations tab's Preview button
        (hub/server.py preview route): forward its actions to the avatar
        page as an 'actions' page event. The page registers the actions'
        inline `animation` copies BEFORE the director validates the names
        (docs/SELF_ANIMATION.md, the live curtsey_twirl bug), then schedules
        them through director.say exactly like a reply's actions — only
        without the bubble or the voice. viewer.emit is a queue put, so this
        stays cheap on the follower thread (never Qt)."""
        if str(ev.get("persona_id") or ev.get("persona") or "") != self._active_id():
            return  # another persona's preview: her avatar is not the one on screen
        actions = ev.get("actions")
        if not isinstance(actions, list) or not actions:
            return
        # Only Preview-button actions. /api/touch ALSO publishes 'action'
        # (with a `touch` payload) but its reply already carried those
        # actions to this desktop (play_touch_reply) — forwarding them again
        # would play every touch gesture twice.
        if ev.get("touch") or not any(
                isinstance(a, dict) and a.get("preview") for a in actions):
            return
        key = (ev.get("seq"), ev.get("time"))
        with self._action_lock:
            if key in self._action_played:  # ring replay / double delivery
                return
            self._action_played.append(key)
        self._hold_for_vrma(actions)  # vrma previews wait for file + page (M2)
        viewer.emit("actions", actions=actions)

    def _on_hub_event(self, kind, ev):
        """One hub event (follower thread). Only timer traffic matters here:
        every other turn was already played by the call that started it."""
        if kind.startswith("reading_"):
            # read-aloud events (docs/READ_ALOUD.md): resume/start/changed
            if self.reading_event is not None:
                try:
                    self.reading_event(kind, ev)
                except Exception as e:  # noqa: BLE001
                    print(f"[reading] event {kind} failed: "
                          f"{type(e).__name__}: {e}")
            return
        if kind == "timer_fired":
            self._timer_notice(ev)
            return
        if kind == "animations_changed":
            self._on_animations_changed(ev)  # custom animations list refreshed
            return
        if kind == "now_playing":
            self._on_now_playing(ev)  # song ticker (docs/SPOTIFY_NOTES.md)
            return
        if kind == "action":
            self._on_action_preview(ev)  # web Animations tab Preview (SELF_ANIMATION.md)
            return
        if kind != "turn_finished" or ev.get("origin") != "timer":
            return  # a normal turn (no origin) was spoken by its own /api/chat
        if str(ev.get("persona_id") or ev.get("persona") or "") != self._active_id():
            return  # another persona's timer: the tray line came from timer_fired
        message_id = ev.get("message_id")
        with self._timer_lock:
            if message_id in self._timer_played:  # ring replay / double delivery
                return
            self._timer_played.append(message_id)
        self._turns.put(("timer", dict(ev)))

    def _timer_notice(self, ev):
        """A timer fired for a NON-active persona: one tray line, no switch
        ('⏰ <persona>: <label>'). Active-persona timers are spoken, not shown."""
        persona_id = str(ev.get("persona_id") or "")
        if not persona_id or persona_id == self._active_id():
            return
        message_id = ev.get("message_id")
        with self._timer_lock:
            if message_id in self._timer_noticed:
                return
            self._timer_noticed.append(message_id)
        label = str(ev.get("label") or "").strip()
        if self.on_timer_notice:
            try:
                self.on_timer_notice(self._persona_name(persona_id), label)
            except Exception as e:
                print(f"[timer] notice failed: {type(e).__name__}: {e}")

    def _on_animations_changed(self, ev):
        active = hub_client.active_persona() or {}
        pid = str(ev.get("persona_id") or ev.get("persona") or "")
        if pid and pid != str(active.get("id") or ""):
            return  # another persona's upload: the active list did not change
        hub_client.refresh_custom_animations()  # follower thread, never Qt

    def _persona_name(self, persona_id):
        active = hub_client.active_persona() or {}
        if active.get("id") == persona_id:
            return active.get("name") or persona_id
        try:
            for p in self.hub.personas():
                if p.get("id") == persona_id:
                    return p.get("name") or persona_id
        except Exception:  # hub hiccup: the id still identifies her
            pass
        return persona_id

    def talk_start(self):
        if self.recorder.recording:
            return
        self._new_turn()  # PTT press pauses read-aloud at once (any mode)
        if self._vad is not None:
            self._vad.suspend()  # Space held in always mode: the recorder takes the mic
        try:
            self.recorder.start()
        except Exception as e:  # no mic, device busy...
            print(f"[asr] can't open the mic: {e}")
            viewer.emit("error", text=f"Mic error: {e}")
            if self._vad is not None:
                self._vad.release()
            return
        print("[asr] listening...")
        viewer.emit("status", state="listening")

    def talk_stop(self):
        if not self.recorder.recording:
            return
        try:
            clip = self.recorder.stop()
        except Exception as e:  # a mic hiccup must not kill the caller (usually the HTTP handler)
            print(f"[asr] can't stop the mic: {e}")
            viewer.emit("error", text=f"Mic error: {e}")
            viewer.emit("status", state="idle")
            if self._vad is not None:
                self._vad.release()
            return
        if self._vad is not None:
            self._vad.release()  # always mode: the VAD takes the mic back
        if clip is None:
            viewer.emit("status", state="idle")
            return
        self.submit_audio(clip, source="ptt")

    def talk_toggle(self):
        (self.talk_stop if self.recorder.recording else self.talk_start)()

    def forget(self):
        self.hub.clear_history()  # the active persona's chat, on the hub
        viewer.emit("say", text="...Who are you again, senpai?")
        print("[hub] chat history cleared")

    # ── The worker ───────────────────────────────────────────
    def _worker(self):
        while True:
            kind, payload = self._turns.get()
            # narration waits on this until the turn has said its piece
            gate = threading.Event()
            self.turn_speech_gate = gate
            # She must not hear herself: the VAD ignores frames and forgets
            # any half-built segment for the whole turn — thinking AND
            # speaking (viewer.play returns when the page says the clip
            # ended) — plus a short echo tail after her voice stops.
            self._vad_hold(True)
            self._spoke_last_turn = False
            try:
                self._turn(kind, payload)
            except Exception as e:  # one bad turn should not end the chat
                print(f"[error] {type(e).__name__}: {e}")
                viewer.emit("error", text=f"{type(e).__name__}: {e}")
            finally:
                # the turn's speech is done: narration may start now
                gate.set()
                # The ears come back the moment the echo settles — and only
                # for the echo: a turn that made no sound (ignored noise,
                # tts: none) resumes instantly. Everything else (idle status,
                # bookkeeping) waits behind the resume: every ms here is time
                # she cannot hear you.
                if self._vad is not None:
                    if self._spoke_last_turn:
                        time.sleep(self._echo_tail_seconds())
                    self._vad_hold(False)
                if self._turns.empty() and not self.recorder.recording:
                    viewer.emit("status", state="idle")

    def _turn(self, kind, payload):
        if kind == "greet":
            viewer.emit("status", state="thinking")
            greeting = payload.get("greeting") or f"{payload['name']} here."
            # switch greetings earn a wave when this body can wave (docs/BODY.md §3)
            greet_actions = ([{"name": "wave", "at": 0}]
                             if "wave" in client_tools.current_body_actions() else [])
            self._speak(greeting, audio_url=self._greeting_audio_url(payload),
                        emotion="happy", actions=greet_actions)
            return
        if kind == "timer":
            # docs/TIMERS.md D: a fired timer's reply, started by the HUB. It
            # plays exactly like a normal reply — bubble, hub voice from
            # audio_url, emotion, actions — and because it lands on this
            # worker it waits behind whatever she is doing now and rides the
            # same VAD hold / echo tail as any other turn.
            self._new_turn()  # a fired timer pauses read-aloud like any turn
            reply = str(payload.get("reply") or "").strip()
            if not reply:
                deferred = self._arm_deferred_music(payload.get("music_after_speech"))
                if deferred is not None:
                    deferred()          # nothing to say: the music need not wait
                return
            # same contract as the chat path: the reply arrived in this event
            deferred = self._arm_deferred_music(payload.get("music_after_speech"))
            self._speak(reply, audio_url=payload.get("audio_url"),
                        emotion=payload.get("emotion") or "neutral",
                        actions=payload.get("actions") or [],
                        speech=payload.get("speech"),
                        after_speech=deferred)
            return
        if kind == "audio":
            wav, source, vad_stats = payload
            if source == "ptt":
                # deliberate recording: the pill is honest feedback. VAD
                # segments show nothing until the evidence filter has
                # spoken — TV noise must not flash 'hmm?'.
                viewer.emit("status", state="hearing")
                text = asr.transcribe(wav, self.cfg)
                reason = asr.hallucination_reason(text)
            else:
                # VAD segment: ask for Whisper's own confidence metrics too;
                # the clip is only dropped when the evidence says nobody
                # spoke — a real "Thank you." passes.
                text, evidence = asr.transcribe_verbose(wav, self.cfg)
                reason = asr.vad_noise_reason(text, evidence, vad_stats)
            if reason:  # nobody actually spoke: drop the turn
                print(f"[asr] ignored: {text.strip()!r} ({reason})")
                if not text.strip() and source == "ptt":
                    print("(heard nothing, try again)")
                    viewer.emit("error", text="(heard nothing, try again)")
                return
            # this segment passed the noise filter: it IS a new turn —
            # read-aloud pauses at the current sentence before anything else
            self._new_turn()
            # fix words Whisper misheard (Farina -> Furina): the corrected
            # text is what the bubble shows and what the hub ever sees
            text = asr.apply_corrections(text, self.cfg).strip()
            # Dictation runs FIRST (docs/TYPING.md §8): it types everything
            # into the pinned window and must never see the name gate. The
            # 'heard' bubble lands after the router so a dictated line shows
            # in the order the owner experiences it.
            if self.dictation_filter is not None:
                try:
                    handled, replacement = self.dictation_filter(text)
                except Exception as e:  # noqa: BLE001 — never eat her turn
                    print(f"[dictation] router failed: {type(e).__name__}: {e}")
                else:
                    if handled:
                        viewer.emit("heard", text=text)
                        viewer.emit("status", state="idle")
                        return
                    if isinstance(replacement, str):
                        text = replacement.strip()
                        if not text:
                            viewer.emit("status", state="idle")
                            return
            # Read-aloud local fast path (docs/READ_ALOUD.md): while a book
            # is open, the short exact control phrases are matched HERE —
            # instant and offline, before the hub AND before the name gate
            # ("pause" should not need to say her name mid-chapter).
            if self.reading_filter is not None:
                try:
                    handled, _repl = self.reading_filter(text)
                except Exception as e:  # noqa: BLE001 — never eat her turn
                    print(f"[reading] router failed: {type(e).__name__}: {e}")
                else:
                    if handled:
                        viewer.emit("heard", text=text)
                        viewer.emit("status", state="idle")
                        return
            # The name gate (after the corrections and the dictation router):
            # VAD segments only; push-to-talk and typed text are intent.
            # An ignored utterance never reaches the hub, the bubble or the
            # pill — one terminal line is all the owner sees.
            if (source == "vad" and self.name_gate
                    and self.listen_mode == "always"
                    and not self._gate_accept(text)):
                return
            viewer.emit("heard", text=text)
        else:
            text = payload
            # typed control phrases ride the same local fast path
            if self.reading_filter is not None:
                try:
                    handled, _repl = self.reading_filter(text)
                except Exception as e:  # noqa: BLE001
                    print(f"[reading] router failed: {type(e).__name__}: {e}")
                else:
                    if handled:
                        viewer.emit("status", state="idle")
                        return
        print(f"You:  {text}")
        viewer.emit("status", state="thinking")
        # voice=True (docs/API.md): this text came off a mic — the hub tells
        # her never to comment on misheard names, and marks the 🎤 flag
        # speak_client=True: THIS client will speak the reply out loud
        # (docs/SOLOIST.md "Music starts after her announcement") — with any
        # real voice configured we always do; the hub may defer a music start.
        result = self.hub.chat(text, source=self.source, voice=kind == "audio",
                               speak_client=self.cfg["tts"] != "none")
        # 'switch to asuka' and bare keywords come back as switched, with the
        # greeting as the reply; a persona change also reloads the avatar page.
        switched = bool(result.get("switched")) or result.get("persona") != self._active_id()
        if switched:
            hub_client.announce_persona(self.hub.state())
        # tts: hub — the hub already made (or will make) the audio; audio_url
        # is null when TTS is off or this persona's voice is, so: bubble only.
        # emotion may be absent from older hubs: the viewer treats that as neutral.
        # actions (docs/BODY.md §3) may be absent from older hubs too: [] then.
        # music_after_speech (docs/SOLOIST.md "Music starts after her
        # announcement"): the hub deferred a spotify_play for this turn because
        # we said we speak (speak_client: true). The hard fallback countdown
        # starts when the reply ARRIVES, not when she starts talking.
        deferred = self._arm_deferred_music(result.get("music_after_speech"))
        self._speak(result["reply"], audio_url=result.get("audio_url"),
                    emotion=result.get("emotion") or "neutral",
                    actions=result.get("actions") or [],
                    speech=result.get("speech"),
                    after_speech=deferred)
        # Follow-up window: she just answered, so for a moment she keeps
        # hearing you without the name (0 s disables it). A mid-turn persona
        # switch closes the window instead — new persona, new name to say.
        if switched:
            self._gate_window.close()
            self._gate_refresh()
        else:
            self._gate_window.restart()

    def _hold_for_vrma(self, actions):
        """Round M2 (docs/SELF_ANIMATION.md): a reply/preview action that
        carries `vrma_url` is held until that file is desktop-cached AND the
        page has fetched, parsed and registered it — so the same-turn preview
        gesture plays the clip instead of losing the race. The page confirms
        registration through POST /control/animation-ready (desktop.py →
        hub_client.mark_animation_ready). Bounded: a page that never confirms
        still gets the reply after the timeout."""
        names = [str(a.get("name")) for a in actions
                 if isinstance(a, dict) and a.get("vrma_url") and a.get("name")]
        if not names:
            return
        hub_client.refresh_custom_animations()  # the fetch: list + vrma files
        for name in names:
            if not hub_client.wait_animation_ready(name, timeout=4.0):
                print(f"[animations] page did not confirm '{name}' in time")

    def _speak(self, answer, audio_url=None, emotion="neutral", actions=None,
               speech=None, after_speech=None):
        """Bubble + voice for one reply. The bubble always shows the full
        `answer`; the voice gets the hub's cleaned `speech` (ChatResult.speech)
        or, on an older hub, our own cleaned copy (riko/tts.py → riko/speech.py).
        `after_speech` (if not None) is a once-callable that runs when this
        speech run is OVER — clip ended, speech skipped, TTS failed, viewer
        error or page timeout (docs/SOLOIST.md deferred music start)."""
        if actions:
            self._hold_for_vrma(actions)
        persona = hub_client.active_persona() or {}
        print(f"{persona.get('name', 'Riko')}: {answer}")
        try:
            if self.cfg["tts"] == "hub":
                wav = self._hub_audio(audio_url)
            else:
                wav = tts.speak(answer, self.cfg, voice=persona.get("tts_voice") or None,
                                speech=speech)
        except Exception:
            # a TTS blow-up is an end of this speech run too (contract:
            # "TTS failed" starts the deferred music); the worker still
            # surfaces the error itself
            if after_speech is not None:
                try:
                    after_speech()
                except Exception:
                    pass
            raise
        viewer.emit("status", state="speaking")
        self._spoke_last_turn = wav is not None
        # duck the desktop music player while she talks (best-effort; the
        # hook itself never raises, but a dumb desktop hook shouldn't kill
        # the reply either)
        if self.on_speak is not None:
            try:
                self.on_speak(True)
            except Exception:
                pass
        try:
            viewer.play(wav, answer, emotion=emotion, actions=actions or [])
        finally:
            # EVERY way out of a speech run restores the duck (clip ended,
            # error, page timeout / carry-on, viewer raise): a stuck page
            # must never hold the music quiet past viewer.play's bound.
            if self.on_speak is not None:
                try:
                    self.on_speak(False)
                except Exception:
                    pass
            if after_speech is not None:
                try:
                    after_speech()
                except Exception:
                    pass
        if self._vad is not None and wav is not None:
            # Her voice is really over NOW (the page reported it): audio from
            # here on is echo-era and may pre-roll the next VAD segment.
            self._vad.tail()

    # docs/SOLOIST.md "Music starts after her announcement": fallback when
    # the hub's block carries no usable fallback_s.
    DEFERRED_FALLBACK_S = 20.0

    def _arm_deferred_music(self, spec):
        """Arm the deferred music start a reply carries in `music_after_speech`
        = {token, label, fallback_s} (docs/SOLOIST.md). Returns a once-callable
        that POSTs /api/spotify/deferred/<token>/start — NOW (speech run over)
        or on the hard fallback timer `fallback_s` s after the reply arrived,
        whichever comes first. Exactly one call per token (the hub's route is
        one-shot too); failures are printed, never fatal — the hub expires the
        token if we can't reach it. None when the reply carries no deferral."""
        if not isinstance(spec, dict):
            return None
        token = str(spec.get("token") or "").strip()
        if not token:
            return None
        try:
            fallback = float(spec.get("fallback_s") or 0)
        except (TypeError, ValueError):
            fallback = 0.0
        if not (fallback > 0):
            fallback = self.DEFERRED_FALLBACK_S
        label = str(spec.get("label") or "").strip() or token
        state = {"done": False}
        lock = threading.Lock()

        def fire(reason):
            with lock:
                if state["done"]:
                    return
                state["done"] = True
            try:
                self.hub.deferred_start(token)
                print(f"[music] deferred start fired ({reason}): {label}")
            except Exception as e:  # hub down / token expired: say so and move on
                print(f"[music] deferred start failed ({reason}): "
                      f"{type(e).__name__}: {e}")

        timer = threading.Timer(fallback, lambda: fire("fallback timer"))
        timer.daemon = True
        timer.start()

        def finish():
            timer.cancel()
            fire("speech done")
        return finish

    def _hub_audio(self, audio_url):
        """Fetch reply/greeting audio the hub made. None = speech bubble only;
        a hub voice failure is printed once (not every turn) and never fatal."""
        if not audio_url:
            return None
        try:
            wav = tts.from_hub_audio(self.hub.get_audio(audio_url))
            self._hub_audio_down = False  # back to normal, next failure gets one line again
            return wav
        except Exception as e:  # hub 502/503/409, torn-down connection, bad bytes...
            if not self._hub_audio_down:
                print(f"[tts] hub audio failed ({type(e).__name__}: {e}); "
                      "her reply shows in the bubble only")
                self._hub_audio_down = True
            return None

    def play_touch(self, reply):
        """Play a POST /api/touch reaction exactly like a chat reply:
        bubble + TTS + actions (docs/TOUCH.md). Runs on the touch-forward
        worker thread — viewer.play waits for the clip. reacted=false
        (off / cooldown / limit / busy / silent kind) returns at once."""
        if not reply or not (reply.get("reacted") or reply.get("spoke")):
            return
        text = str(reply.get("text") or "").strip()
        if not text:
            return
        try:
            self._speak(text, audio_url=reply.get("audio_url"),
                        emotion=reply.get("emotion") or "neutral",
                        actions=reply.get("actions") or [])
        except Exception as e:  # a torn-down hub must not kill the touch path
            print(f"[touch] could not play her reaction: {type(e).__name__}: {e}")

    def _greeting_audio_url(self, persona):
        """Where the hub keeps a persona's greeting audio (only with tts: hub);
        None on an old hub without voice fields or when her voice is off."""
        if self.cfg["tts"] != "hub":
            return None
        if ((persona or {}).get("voice") or {}).get("mode") == "off":
            return None
        url = f"/api/personas/{persona['id']}/greeting/audio"
        version = (persona or {}).get("voice_version")
        return f"{url}?v={version}" if version is not None else url

    def _active_id(self):
        active = hub_client.active_persona() or {}
        return active.get("id")
