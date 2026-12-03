"""Best-effort MPRIS ducking of LOCAL players while she speaks.

Moved out of the retired spotifyd manager in round MA6a
(docs/MUSIC_ASSISTANT.md "MA6"): the desktop's own Spotify player (Soloist /
spotifyd, the "Riko" Connect device) is gone, but this generic duck stays —
it lowers TIDAL Hi-Fi (whose MPRIS Volume is read-write) and the official
Spotify desktop client when either is PLAYING on this PC, and restores the
exact level when she stops. The Music Assistant companion is never in the
list (its MPRIS mirrors remote queues; MaCompanionDuck owns it, round MA4),
and neither is Riko's own MPRIS export.

Purely best-effort: no dbus, no MPRIS player, or a grumpy bus means a
silent no-op (detect, never install). Test seam: `SESSION_BUS` (a factory
returning {player_name: props}) or the `bus=` constructor argument.
"""
from __future__ import annotations

DEFAULT_DUCK_FRACTION = 0.15            # player volume while she speaks
MPRIS_PLAYERS = ("spotify", "tidal-hifi")
#     ^ duck-worthy bus names, in order. Names are the players' OWN MPRIS
#     service names (fixed in their source — Spotify's desktop client,
#     tidal-hifi's mpris-service `name:`), never user-visible
#     application.name strings. tidal-hifi (docs/ANDROID.md round T3): its
#     MPRIS Volume is read-write and bridged to the web player in both
#     directions (9.0.1 mprisService.ts), so duck + exact-restore work; the
#     local-PLAYING check below keeps a TIDAL Connect session played from a
#     phone on a remote speaker unducked.
MPRIS_SELF = "riko"                       # org.mpris.MediaPlayer2.riko = OUR
#     own export (riko/music/mpris.py): never a duck target — ducking the
#     advertised one would fight the bar's own volume slider.
MPRIS_PATH = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER_IFACE = "org.mpris.MediaPlayer2.Player"


# ── best-effort MPRIS ducking over D-Bus ────────────────────────────────────

def _dbus_props_bus():
    """Real seam: dbus-python's session bus mapped to our narrow protocol
    {player_name: props-object} (props: Get(iface, prop)/Set(iface, prop,
    value)). Missing dbus or missing players simply come back empty — we
    detect, we never install."""
    try:
        import dbus                                   # type: ignore
    except Exception:
        return {}
    try:
        session = dbus.SessionBus()
    except Exception:
        return {}
    out = {}
    for name in MPRIS_PLAYERS:
        try:
            obj = session.get_object(f"org.mpris.MediaPlayer2.{name}", MPRIS_PATH)
            out[name] = dbus.Interface(
                obj, "org.freedesktop.DBus.Properties")
        except Exception:
            continue
    return out


# test seam (see module docstring); None = build the real dbus-python bus
SESSION_BUS = None


class MprisDuck:
    """Lower the player's MPRIS volume while she speaks, restore after.
    Every path is silent-no-op safe: no bus, no player, no saved state —
    duck()/restore()/on_speak() NEVER raise."""

    def __init__(self, fraction: float = DEFAULT_DUCK_FRACTION, *, bus=None):
        try:
            self.fraction = min(1.0, max(0.0, float(fraction)))
        except (TypeError, ValueError):
            self.fraction = DEFAULT_DUCK_FRACTION
        self._bus = bus
        self._saved: dict[str, float] = {}

    def _players(self) -> dict:
        if self._bus is not None:
            players = self._bus or {}
        else:
            factory = SESSION_BUS or _dbus_props_bus
            try:
                players = factory() or {}
            except Exception:
                return {}
        # Riko's own MPRIS export is never a duck target (see MPRIS_SELF)
        return {n: p for n, p in players.items() if n != MPRIS_SELF}

    def duck(self) -> None:
        if self._saved:                 # already ducked
            return
        for name, props in self._players().items():
            try:
                # Only players that are actually PLAYING locally get ducked.
                # A Spotify-family player mirroring a REMOTE Connect session
                # (phone holds playback) answers Get Volume with the session
                # volume, and Set Volume rides the session to that remote
                # device — late, out of order, racing the restore (live bug
                # 2026-11-12, the stuck-low volume on the owner's phone).
                # Nothing playing here means nothing for us to duck.
                if str(props.Get(MPRIS_PLAYER_IFACE,
                                 "PlaybackStatus") or "") != "Playing":
                    continue
                vol = float(props.Get(MPRIS_PLAYER_IFACE, "Volume"))
                props.Set(MPRIS_PLAYER_IFACE, "Volume",
                          max(0.0, min(1.0, vol * self.fraction)))
                self._saved[name] = vol
            except Exception:
                continue                # this player isn't duckable; next

    def restore(self) -> None:
        players = self._players()
        for name, vol in list(self._saved.items()):
            try:
                players[name].Set(MPRIS_PLAYER_IFACE, "Volume",
                                  max(0.0, min(1.0, vol)))
            except Exception:
                pass
        self._saved.clear()

    def restore_now(self) -> None:
        """Shutdown hook (DuckChain/desktop): restore any active duck."""
        self.restore()

    def on_speak(self, speaking: bool) -> None:
        """Session.on_speak hook: True = she started, False = she stopped."""
        (self.duck if speaking else self.restore)()
