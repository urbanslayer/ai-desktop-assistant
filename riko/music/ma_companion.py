"""The PC as a Music Assistant player (docs/MUSIC_ASSISTANT.md round MA4).

The owner runs the official Music Assistant desktop companion
(github music-assistant/desktop-app). It carries its own Sendspin player,
so the PC is one more MA player in Home Assistant, exactly like the Show's
in-app player. This module is the desktop's half of MA4:

* **Detection + registration** — `companion_player()` reads the companion's
  OWN settings file (READ-ONLY, never written: `sendspin_enabled`,
  `sendspin_player_name`) and checks that the companion is running (its
  process or its MPRIS name `org.mpris.MediaPlayer2.io_music_assistant_
  companion.instance<pid>`). `CompanionWatcher` re-checks every 30 s and
  hands `music_player {kind: "sendspin", name}` (the same field the Show
  registers since MA2) to the client runtime, which re-registers with the
  hub on every change (started / stopped / renamed).
* **Hub state** — `PcPlayerState` asks the hub (GET /api/music-assistant/
  client-player) whether the PC's OWN MA player is playing. The companion's
  MPRIS mirrors whatever MA queue the companion CONTROLS (it may be the
  Show's), so MPRIS "Playing" never means the PC plays. Unknown = not
  playing, always.
* **Ducking** — `MaCompanionDuck` lowers the companion's MPRIS Volume while
  she speaks, ONLY when the hub says the PC's own player is playing, and
  restores the exact previous level in a `finally`.
* **Dance + ticker** — `PcPlayerState.on_change` feeds the session a
  now-playing snapshot (`source: "music_assistant"`) only while the PC's
  own player plays (riko/session.py reconciles it with Spotify's).

Config: `desktop.music.music_assistant` (default true) turns all of it
off; `desktop.music.ma_companion_config` or env RIKO_MA_COMPANION_CONFIG
overrides the settings path (tests point it at a temp file).

Test seams: `proc_root`, `list_names` (bus names), `bus` (MPRIS props
factory), `fetch` (hub call), `clock`. Nothing here talks to the owner's
session bus or hub in tests.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

CONFIG_ENV = "RIKO_MA_COMPANION_CONFIG"
CONFIG_REL = Path("music-assistant-companion") / "settings.json"
MPRIS_PREFIX = "org.mpris.MediaPlayer2.io_music_assistant_companion"
MPRIS_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"
# /proc/<pid>/comm is cut at 15 chars: 'music-assistant-companion' reads
# 'music-assistant'; the cmdline check below is the precise one
PROC_COMM = "music-assistant"
PROC_CMD = "music-assistant-companion"
PLAYER_KIND = "sendspin"
NAME_MAX = 64
RECHECK_S = 30.0               # contract: re-check the companion every 30 s
STATE_MAX_AGE_S = 2.0          # contract: hub state used for a duck ≤ 2 s old
POLL_PLAYING_S = 2.0           # hub-state poll while the PC player plays
POLL_IDLE_S = 5.0              # … and while it doesn't
FETCH_TIMEOUT_S = 1.0          # a duck decision never waits longer
DEFAULT_DUCK_FRACTION = 0.15


def enabled(music_cfg: dict | None) -> bool:
    """desktop.music.music_assistant (default true; YAML bool or string)."""
    raw = (music_cfg or {}).get("music_assistant", True)
    if isinstance(raw, str):
        return raw.strip().lower() not in ("0", "false", "no", "off")
    return bool(raw)


def config_path(music_cfg: dict | None = None) -> Path:
    """The companion's settings.json: env override, then the config key,
    then $XDG_CONFIG_HOME (or ~/.config)/music-assistant-companion/."""
    env = os.environ.get(CONFIG_ENV, "").strip()
    if env:
        return Path(env).expanduser()
    cfg = str((music_cfg or {}).get("ma_companion_config") or "").strip()
    if cfg:
        return Path(cfg).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME", "").strip() \
        or str(Path.home() / ".config")
    return Path(base) / CONFIG_REL


def read_config(path) -> dict | None:
    """{enabled, name} from the companion's settings (read-only), or None
    when the file is missing/unreadable/not an object."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("sendspin_player_name")
    name = name.strip()[:NAME_MAX] if isinstance(name, str) else ""
    return {"enabled": data.get("sendspin_enabled") is True, "name": name}


def process_running(proc_root="/proc") -> bool:
    """Is a music-assistant-companion process alive? (/proc scan, no
    subprocess — conftest blocks those and it must stay cheap.)"""
    root = Path(proc_root)
    try:
        entries = list(root.iterdir())
    except OSError:
        return False
    for d in entries:
        if not d.name.isdigit():
            continue
        try:
            comm = (d / "comm").read_text(errors="replace").strip()
        except OSError:
            continue
        if not comm.startswith(PROC_COMM):
            continue
        try:
            cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ")
        except OSError:
            cmd = b""
        if PROC_CMD.encode() in cmd:
            return True
    return False


def _jeepney_names() -> list:
    """Real seam: the session bus's names (empty on any failure)."""
    try:
        from jeepney import DBus
        from jeepney.io.blocking import open_dbus_connection
    except Exception:
        return []
    try:
        conn = open_dbus_connection(bus="SESSION")
    except Exception:
        return []
    try:
        reply = conn.send_and_get_reply(DBus().ListNames(), timeout=2.0)
        return [str(n) for n in (reply.body[0] if reply.body else [])]
    except Exception:
        return []
    finally:
        try:
            conn.close()
        except Exception:
            pass


def mpris_names(list_names=None) -> list:
    fn = list_names or _jeepney_names
    try:
        return [n for n in (fn() or []) if str(n).startswith(MPRIS_PREFIX)]
    except Exception:
        return []


def companion_player(music_cfg: dict | None = None, *, path=None,
                     proc_root="/proc", list_names=None) -> dict | None:
    """The registration field `{"kind": "sendspin", "name": <player>}`
    while the companion runs with its Sendspin player on, else None."""
    if not enabled(music_cfg):
        return None
    conf = read_config(path if path is not None else config_path(music_cfg))
    if not conf or not conf["enabled"] or not conf["name"]:
        return None
    if not (process_running(proc_root) or mpris_names(list_names)):
        return None
    return {"kind": PLAYER_KIND, "name": conf["name"]}


class CompanionWatcher:
    """Re-checks the companion every RECHECK_S and pushes the registration
    field to `apply(music_player_or_None)` on every change (the client
    runtime re-registers with the hub). `check()` is the unit-testable
    step; `start()` runs it on a daemon thread."""

    def __init__(self, apply, music_cfg: dict | None = None, *,
                 detect=None, interval: float = RECHECK_S, log=print):
        self.apply = apply
        self.music_cfg = music_cfg or {}
        self.detect = detect or (lambda: companion_player(self.music_cfg))
        self.interval = float(interval)
        self.log = log
        self.current = None
        self._checked = False
        self._stop = threading.Event()
        self._thread = None
        self.listeners = []          # fn(music_player_or_None) on change

    def check(self) -> bool:
        """One detection; True when the field changed and was applied."""
        try:
            mp = self.detect()
        except Exception as e:  # noqa: BLE001 — detection must never crash
            self.log(f"[music] MA companion check failed: {e}")
            mp = None
        if self._checked and mp == self.current:
            return False
        self._checked = True
        self.current = mp
        try:
            self.apply(mp)
        except Exception as e:  # noqa: BLE001
            self.log(f"[music] MA player registration failed: {e}")
        for fn in list(self.listeners):
            try:
                fn(mp)
            except Exception:  # noqa: BLE001
                pass
        self.log("[music] Music Assistant player: "
                 + (f"“{mp['name']}” (desktop companion)" if mp
                    else "none (companion not running or its player off)"))
        return True

    def _loop(self):
        while not self._stop.is_set():
            self.check()
            self._stop.wait(self.interval)

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True,
                                            name="ma-companion-watch")
            self._thread.start()
        return self

    def stop(self):
        self._stop.set()


# ── the PC's own MA player, as the HUB sees it ──────────────────────────
def ticker_snapshot(state: dict | None) -> dict | None:
    """Hub client-player answer → the session's music snapshot (the same
    keys as Spotify's now_playing, plus `source`), or None when the PC's
    own player is not known to be playing or paused with a track."""
    if not isinstance(state, dict) or state.get("known") is not True:
        return None
    st = str(state.get("state") or "")
    title = str(state.get("title") or "")
    if st not in ("playing", "paused") or not title:
        return None
    eid = str(state.get("entity_id") or "")
    return {"playing": st == "playing", "uri": f"ma:{eid}:{title}",
            "track": title, "artists": str(state.get("artist") or ""),
            "album": str(state.get("album") or ""),
            "device": str(state.get("player") or ""),
            "source": "music_assistant", "entity_id": eid}


class PcPlayerState:
    """Polls the hub for the PC's OWN MA player state (never MPRIS).

    `fetch()` returns the hub's client-player dict (raises on failure).
    `fresh()` is the duck's question: the latest answer when it is at most
    STATE_MAX_AGE_S old, else one synchronous fetch (FETCH_TIMEOUT_S on the
    real seam); any failure = None = unknown = no duck. `on_change(snap)`
    receives `ticker_snapshot()` whenever it changes (None = stopped)."""

    def __init__(self, fetch, *, on_change=None, clock=time.monotonic,
                 max_age: float = STATE_MAX_AGE_S, log=print):
        self.fetch = fetch
        self.on_change = on_change
        self.clock = clock
        self.max_age = float(max_age)
        self.log = log
        self.active = False          # a companion player is registered
        self._latest = None          # (t, state)
        self._snap = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread = None

    def set_active(self, music_player) -> None:
        """CompanionWatcher listener: poll only while a player is
        registered; going inactive clears the state (dance/ticker stop)."""
        self.active = bool(music_player)
        if not self.active:
            with self._lock:
                self._latest = None
            self._publish(None)
        self._wake.set()

    def poll(self):
        """One hub fetch → cached state (+ on_change). None on failure."""
        if not self.active:
            return None
        try:
            state = self.fetch()
        except Exception:  # noqa: BLE001 — unknown, never 'playing'
            state = None
        if not isinstance(state, dict):
            state = None
        with self._lock:
            self._latest = (self.clock(), state) if state is not None \
                else None
        self._publish(ticker_snapshot(state))
        return state

    def fresh(self):
        """The PC player's hub state no older than max_age, else None."""
        if not self.active:
            return None
        with self._lock:
            hit = self._latest
        if hit is not None and self.clock() - hit[0] <= self.max_age:
            return hit[1]
        return self.poll()

    def playing(self) -> bool:
        """True only when the hub KNOWS the PC's own player is playing."""
        st = self.fresh()
        return bool(isinstance(st, dict) and st.get("known") is True
                    and st.get("registered", True) is not False
                    and st.get("playing") is True)

    def snapshot(self):
        return dict(self._snap) if isinstance(self._snap, dict) else None

    def _publish(self, snap):
        if snap == self._snap:
            return
        self._snap = snap
        if self.on_change is not None:
            try:
                self.on_change(dict(snap) if snap else None)
            except Exception as e:  # noqa: BLE001
                self.log(f"[music] MA state hook failed: {e}")

    def _loop(self):
        while not self._stop.is_set():
            if self.active:
                self.poll()
            snap = self._snap
            wait = POLL_PLAYING_S if (snap and snap.get("playing")) \
                else POLL_IDLE_S
            self._wake.wait(wait if self.active else RECHECK_S)
            self._wake.clear()

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, daemon=True,
                                            name="ma-pc-state")
            self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._wake.set()


# ── ducking the companion through its MPRIS Volume ──────────────────────
class _JeepneyProps:
    """Get/Set on one MPRIS name over a fresh jeepney connection."""

    def __init__(self, conn, bus_name):
        self.conn = conn
        self.bus_name = bus_name

    def _addr(self):
        from jeepney import DBusAddress
        return DBusAddress(MPRIS_PATH, bus_name=self.bus_name,
                           interface=MPRIS_PLAYER_IFACE)

    def Get(self, iface, prop):
        from jeepney import Properties
        reply = self.conn.send_and_get_reply(
            Properties(self._addr()).get(prop), timeout=1.0)
        body = reply.body[0] if reply.body else None
        # jeepney returns a variant as (signature, value)
        return body[1] if isinstance(body, tuple) else body

    def Set(self, iface, prop, value):
        from jeepney import Properties
        self.conn.send_and_get_reply(
            Properties(self._addr()).set(prop, "d", float(value)),
            timeout=1.0)

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


def _jeepney_companion_bus() -> dict:
    """Real seam: {bus_name: props} for the companion's MPRIS name(s)."""
    names = mpris_names()
    if not names:
        return {}
    try:
        from jeepney.io.blocking import open_dbus_connection
        conn = open_dbus_connection(bus="SESSION")
    except Exception:
        return {}
    return {n: _JeepneyProps(conn, n) for n in names}


def _close(props):
    fn = getattr(props, "close", None)
    if callable(fn):
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass


class MaCompanionDuck:
    """Lower the companion's MPRIS Volume while she speaks — ONLY while the
    hub says the PC's own MA player is playing (`state.playing()`), never
    because the companion's MPRIS shows 'Playing' (it mirrors remote queues
    too). Restores the exact previous volume in a `finally`. Idempotent;
    a failed Volume read means no duck. Never raises."""

    def __init__(self, state: PcPlayerState,
                 fraction: float = DEFAULT_DUCK_FRACTION, *, bus=None):
        try:
            self.fraction = min(1.0, max(0.0, float(fraction)))
        except (TypeError, ValueError):
            self.fraction = DEFAULT_DUCK_FRACTION
        self.state = state
        self._bus = bus              # callable -> {name: props}
        self._saved = None           # (name, props, volume)
        self._lock = threading.Lock()

    def _players(self) -> dict:
        try:
            out = (self._bus or _jeepney_companion_bus)() or {}
        except Exception:  # noqa: BLE001
            return {}
        return {n: p for n, p in out.items() if str(n).startswith(
            MPRIS_PREFIX)}

    def duck(self) -> None:
        with self._lock:
            if self._saved is not None:
                return                       # already ducked (nested lines)
            try:
                if not self.state.playing():
                    return                   # unknown / not the PC: no duck
            except Exception:  # noqa: BLE001
                return
            players = sorted(self._players().items())
            for name, props in players:
                try:
                    vol = float(props.Get(MPRIS_PLAYER_IFACE, "Volume"))
                except Exception:  # noqa: BLE001 — unreadable: never duck
                    continue
                if not 0.0 <= vol <= 1.0:
                    continue
                try:
                    props.Set(MPRIS_PLAYER_IFACE, "Volume",
                              max(0.0, min(1.0, vol * self.fraction)))
                except Exception:  # noqa: BLE001
                    continue
                self._saved = (name, props, vol)
                break
            for _name, props in players:     # real seam: close spare conns
                if self._saved is None or props is not self._saved[1]:
                    _close(props)

    def restore(self) -> None:
        with self._lock:
            saved = self._saved
            if saved is None:
                return
            try:
                saved[1].Set(MPRIS_PLAYER_IFACE, "Volume", saved[2])
            except Exception:  # noqa: BLE001 — the player may be gone
                pass
            finally:
                self._saved = None
                _close(saved[1])

    def restore_now(self) -> None:
        self.restore()

    def on_speak(self, speaking: bool) -> None:
        try:
            (self.duck if speaking else self.restore)()
        except Exception:  # noqa: BLE001
            pass
