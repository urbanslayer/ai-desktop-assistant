"""Spotify hub tools (music phase 1, docs/SPOTIFY_NOTES.md + docs/TOOLS.md D).

Seven tools, all routed through the hub's SpotifyHub (hub/spotify.py): the hub
holds the token, enforces the dev-mode quota back-off and keeps the answers
human-readable (docs/ROUNDS.md: a tool result verifies the effect and says it
in one plain line). Nothing here streams audio — the Web API only controls
Spotify Connect devices; the desktop player is spotifyd under the device name
from settings (default "Riko"). Owner playlists/liked songs come from
GET /me/playlists and /me/tracks — catalogue /search does not reliably
surface the owner's own (private) playlists.
"""
from __future__ import annotations

try:                                   # package mode (uv run python -m hub.server)
    from ..spotify import normalise_name
except ImportError:                    # standalone mode (`python server.py` in hub/)
    from spotify import normalise_name  # type: ignore[no-redef]
from .registry import ToolSpec
from .tidal_tools import _device_words

DESCRIPTIONS = {
    "spotify_play": (
        "Play music on Spotify: query is a song, artist, album or playlist "
        "name (or 'some <mood>'-style search words); a spotify:<type>:<id> "
        "URI or open.spotify.com link plays DIRECTLY (no search). For the "
        "owner's own playlists (\\\"my X playlist\\\") use kind=playlist — "
        "the owner's library is searched first (catalogue search misses "
        "private playlists). 'my liked songs'/'saved tracks' plays the "
        "saved songs. Requires Spotify Premium. When your reply will be "
        "spoken aloud, the result may instead say the track is QUEUED and "
        "starts right after you finish speaking — announce it; do not claim "
        "it is playing yet."),
    "spotify_control": (
        "Control Spotify playback: pause | resume | next | prev | seek | "
        "volume | shuffle. value: seconds from track start (seek), 0-100 "
        "(volume), true/false (shuffle). device: only when the owner names "
        "where ('pause the music on the Show'), pass those words."),
    "spotify_now_playing": (
        "What Spotify is playing right now (track, artists, device, "
        "position) — the only honest answer to 'what is this song'."),
    "spotify_devices": (
        "List the online Spotify Connect devices [{name, id, type, active}] "
        "— check before naming a device the owner's Echo or phone happens to "
        "be called."),
    "spotify_transfer": (
        "Move Spotify playback to another online Connect device by name "
        "(e.g. 'Echo Kitchen'); playback keeps going there."),
    "spotify_like_current": (
        "Like (save to the library) the track Spotify is playing right now."),
    "spotify_playlists": (
        "List the owner's own Spotify playlists by name with track counts — "
        "the answer to 'what playlists do I have?'. To play one use "
        "spotify_play with kind=playlist."),
}

SPECS = (
    # name, risk, parameters, label(args)
    ("spotify_play", "act", {
        "type": "object",
        "properties": {
            "query": {"type": "string",
                      "description": "song / artist / album / playlist to play "
                                     "('my liked songs' plays the saved tracks)"},
            "kind": {"type": "string", "enum": ["track", "album", "playlist", "artist"]},
            "device": {"type": "string",
                       "description": "Connect device name (default: the "
                                      "device named in Settings, 'Riko')"},
            "shuffle": {"type": "boolean",
                        "description": "shuffle the queue (for 'play my "
                                       "liked songs shuffled')"},
        },
        "required": ["query"],
    }, lambda a: f"playing “{str((a or {}).get('query', ''))[:60]}” on Spotify"),
    ("spotify_control", "act", {
        "type": "object",
        "properties": {
            "action": {"type": "string",
                       "enum": ["pause", "resume", "next", "prev", "seek",
                                "volume", "shuffle"]},
            "value": {"description": "seconds (seek), 0-100 (volume), "
                                     "true/false (shuffle)"},
            "device": {"type": "string",
                       "description": "the device the owner named, e.g. "
                                      "'the Show'; empty = automatic"},
        },
        "required": ["action"],
    }, lambda a: f"Spotify: {str((a or {}).get('action', ''))[:16]}"),
    ("spotify_now_playing", "read", {"type": "object", "properties": {}},
     lambda a: "checking what's playing on Spotify"),
    ("spotify_devices", "read", {"type": "object", "properties": {}},
     lambda a: "listing Spotify devices"),
    ("spotify_transfer", "act", {
        "type": "object",
        "properties": {"device": {"type": "string",
                                  "description": "target device name"}},
        "required": ["device"],
    }, lambda a: f"moving Spotify to “{str((a or {}).get('device', ''))[:40]}”"),
    ("spotify_like_current", "act", {"type": "object", "properties": {}},
     lambda a: "liking the current track"),
    ("spotify_playlists", "read", {
        "type": "object",
        # CB1: `query` name-filter dropped (listing all is the intent);
        # the executor still forwards it when sent
        "properties": {},
    }, lambda a: (f"listing Spotify playlists matching "
                  f"“{str((a or {}).get('query', ''))[:40]}”"
                  if (a or {}).get("query") else "listing Spotify playlists")),
)


def _fmt_pos(ms: int) -> str:
    secs = max(0, int(ms) // 1000)
    return f"{secs // 60}:{secs % 60:02d}"


def _fmt_track(snap: dict) -> str:
    who = f" by {snap['artists']}" if snap.get("artists") else ""
    return f"'{snap.get('track') or '?'}'{who}"


def _label_for_result(r: dict) -> str:
    """The reply field's log/bubble label for a resolved play:
    '<track> - <artists>' ('Liked Songs' for the liked-songs context)."""
    name = str(r.get("name") or "")
    artists = str(r.get("artists") or "")
    return f"{name} - {artists}" if artists else name


def _queued_line(r: dict) -> str:
    """The truthful tool result for a DEFERRED start (docs/SOLOIST.md
    'Music starts after her announcement'): nothing is playing yet — say
    what is queued and that it starts right after her reply, so she can
    announce it honestly."""
    if r["kind"] == "liked":
        how = " shuffled" if r.get("shuffle") else ""
        where = f"{r['count']} of your Liked Songs{how}"
    elif r.get("source") == "library":
        where = f"your playlist “{r['name']}”"
    elif r["kind"] != "track":
        where = f"{r['kind']} “{r['name']}”"
    else:
        who = f" by {r['artists']}" if r.get("artists") else ""
        where = r["name"] + who
    line = (f"Queued {where} on Spotify device “{r['device']}” — it starts "
            "right after you finish speaking. Tell the user what's coming up.")
    alts = [x for x in (r.get("alternatives") or []) if x]
    if alts:
        line += (" You also have " + ", ".join(f"“{x}”" for x in alts)
                 + " — say which one you meant if it wasn't this.")
    return line


def build_spotify_specs(hub, tools_cfg: dict | None = None,
                        music_assistant=None) -> list[ToolSpec]:
    """The seven spotify_* specs bound to a SpotifyHub (hub/spotify.py).
    They are ALWAYS listed (permissions must stay editable while Spotify is
    off); `available` reflects enabled+configured, and every run answers in
    one plain human line or raises SpotifyError with one."""
    cfg = dict(tools_cfg or {})

    def _available() -> bool:
        try:
            return bool(hub.configured())
        except Exception:
            return False

    def _ma_offerable() -> bool:
        try:
            return bool(music_assistant is not None
                        and music_assistant.offerable())
        except Exception:
            return False

    def play(args: dict, ctx: dict | None = None):
        """resolve → start NOW, or DEFER when this turn's reply will be
        spoken by an embodied client (ctx['speak_client'], docs/SOLOIST.md
        'Music starts after her announcement'): the token rides the reply's
        music_after_speech field (server collects it from
        ctx['deferred']) and the desktop starts it after her speech, with
        the hub safety net as backstop. Failures (bad query, offline
        device…) happen at resolve time and fail exactly as today — a
        deferred start is only queued once everything checks out."""
        a = args or {}
        result, start = hub.resolve_play(str(a.get("query") or ""),
                                         str(a.get("kind") or "track"),
                                         str(a.get("device") or ""),
                                         shuffle=bool(a.get("shuffle")))
        turn_ctx = ctx if isinstance(ctx, dict) else {}
        if turn_ctx.get("speak_client"):
            info = hub.defer_play(start, _label_for_result(result))
            turn_ctx.setdefault("deferred", []).append(info["token"])
            return _queued_line(result)
        hub.start_resolved(start)
        if result["kind"] == "liked":
            how = " shuffled" if result.get("shuffle") else ""
            return (f"Playing {result['count']} of your Liked Songs{how} on "
                    f"Spotify device “{result['device']}”.")
        who = f" by {result['artists']}" if result.get("artists") else ""
        if result.get("source") == "library":
            where = f"your playlist “{result['name']}”"
        elif result["kind"] != "track":
            where = f"{result['kind']} “{result['name']}”"
        else:
            where = result["name"] + who
        line = f"Playing {where} on Spotify device “{result['device']}”."
        alts = [x for x in (result.get("alternatives") or []) if x]
        if alts:
            line += (" You also have " + ", ".join(f"“{x}”" for x in alts)
                     + " — say which one you meant if it wasn't this.")
        return line

    def control(args: dict, ctx: dict | None = None):
        a = args or {}
        # round MA1 hook (docs/MUSIC_ASSISTANT.md): the NAMED device's
        # (MA1b), else the asking client's Music Assistant player, when
        # playing/paused, takes the action through Home Assistant; None =
        # Spotify, exactly as before
        if music_assistant is not None and ctx is not None:
            ma_line = music_assistant.control_for_source(
                str(a.get("action") or ""), a.get("value"), ctx,
                device=str(a.get("device") or ""),
                device_words=_device_words)
            if ma_line:
                return ma_line
        r = hub.control(str(a.get("action") or ""), a.get("value"))
        act = r.get("action")
        if act == "pause":
            return "Spotify paused."
        if act == "resume":
            return "Spotify is playing again."
        if act == "next":
            return "Skipped to the next Spotify track."
        if act == "prev":
            return "Went back to the previous Spotify track."
        if act == "seek":
            return f"Jumped to {_fmt_pos(r['position_ms'])} of the track."
        if act == "volume":
            return f"Spotify volume set to {r['volume_percent']}%."
        return f"Spotify shuffle {'on' if r['shuffle'] else 'off'}."

    def now_playing(args: dict):
        snap = hub.now_playing(force=True)
        if not snap.get("uri"):
            return "Nothing is playing on Spotify right now."
        state = "Playing" if snap.get("playing") else "Paused"
        pos = ""
        if snap.get("duration_ms"):
            pos = f" — {_fmt_pos(snap.get('position_ms', 0))} of "\
                  f"{_fmt_pos(snap['duration_ms'])}"
        return (f"{state} {_fmt_track(snap)} on “{snap.get('device') or '?'}”"
                f"{pos}.")

    def devices(args: dict):
        rows = hub.devices()
        if not rows:
            return ("No Spotify Connect device is online — start the desktop "
                    "player (tray: Music > Start player) or open Spotify "
                    "somewhere.")
        return ("Spotify devices: " + "; ".join(
            f"{d['name']} ({d['type']}{', NOW PLAYING' if d['active'] else ''})"
            for d in rows))

    def transfer(args: dict):
        r = hub.transfer(str((args or {}).get("device") or ""))
        return f"Spotify playback moved to “{r['device']}”."

    def like_current(args: dict):
        r = hub.like_current()
        return (f"Liked {_fmt_track(r)} — it is saved to the Spotify "
                "library.")

    def playlists(args: dict):
        rows = hub.playlists()
        q = normalise_name(str((args or {}).get("query") or ""))
        if q:
            rows = [r for r in rows if q in normalise_name(r["name"])]
        if not rows:
            base = "You have no Spotify playlists yet."
            return base if not q else (f"No Spotify playlist name matches "
                                       f"“{(args or {}).get('query')}”. " +
                                       base)
        return ("Your Spotify playlists: " + "; ".join(
            f"{r['name']}" + (f" ({r['tracks']} tracks)"
                              if r.get("tracks") is not None else "")
            for r in rows))

    runs = {"spotify_play": play, "spotify_control": control,
            "spotify_now_playing": now_playing, "spotify_devices": devices,
            "spotify_transfer": transfer, "spotify_like_current": like_current,
            "spotify_playlists": playlists}
    specs = []
    for name, risk, params, label in SPECS:
        specs.append(ToolSpec(
            name=name, display=name, description=DESCRIPTIONS[name],
            parameters=params, source="hub", risk=risk,
            available=(_available() or (
                name == "spotify_control" and _ma_offerable())),
            needs_ctx=(name == "spotify_play" or (
                name == "spotify_control" and music_assistant is not None)),
            run=runs[name], label=label))
    del cfg
    return specs
