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

import re

try:                                   # package mode (uv run python -m hub.server)
    from ..spotify import SpotifyNoDevice, normalise_name, parse_spotify_ref
    from ..music_assistant import named_client, strict_words_match, \
        device_tokens, is_pc, names_pc
except ImportError:                    # standalone mode (`python server.py` in hub/)
    from spotify import (SpotifyNoDevice, normalise_name,  # type: ignore[no-redef]
                         parse_spotify_ref)
    from music_assistant import (named_client,  # type: ignore[no-redef]
                                 strict_words_match, device_tokens, is_pc,
                                 names_pc)
from .registry import ToolSpec
from .tidal_tools import _device_words, _play_payload, _row_line

# round MA1c (docs/API.md "Wrong-tool redirect"): the Show is not a Spotify Connect
# device — it plays TIDAL through Music Assistant. A spotify_* call that
# names it (or comes FROM it while its default is TIDAL) is redirected
# hub-side instead of failing on Spotify's device lookup.
MA_NOTE = " (TIDAL via Music Assistant)"
_SPOTIFY_WORD = re.compile(r"\bspotify\b", re.I)


class TidalNotConfigured(Exception):
    """Same class NAME as hub/tidal.py's: play_tidal then falls back to
    Music Assistant's own search (no TIDAL hub wired into these specs)."""


class _NoTidal:
    def resolve_play(self, query, kind=""):
        raise TidalNotConfigured("TIDAL is not configured")

DESCRIPTIONS = {
    "spotify_play": (
        "Play music on Spotify (NOT the Echo Show: it plays TIDAL through "
        "Music Assistant — use tidal_play for the Show): query is a song, artist, album or playlist "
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
        "Control playback: pause, resume, next, prev, shuffle, repeat, "
        "volume, seek — on Spotify or the Show's Music Assistant player. "
        "value: seconds from track start (seek), 0-100 (volume), "
        "true/false (shuffle), off/all/one (repeat). device: only when the "
        "owner names where ('shuffle on the Show'), pass those words."),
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
                                "volume", "shuffle", "repeat"]},
            "value": {"description": "seconds (seek), 0-100 (volume), "
                                     "true/false (shuffle), off/all/one "
                                     "(repeat)"},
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
                        music_assistant=None, tidal=None) -> list[ToolSpec]:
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

    ma = music_assistant
    tidal_hub = tidal if tidal is not None else _NoTidal()

    def _ma_ready() -> bool:
        try:
            return bool(ma is not None and ma.configured and ma.remembered())
        except Exception:
            return False

    def _named_ma(device: str, loose: bool = False):
        """named_client, except the Spotify desktop player's own name
        ('Riko' — Settings device_name) is never the Show, even though
        the Show's MA player is called 'Riko Show'."""
        try:
            own = str(hub.settings().get("device_name") or "Riko")
        except Exception:  # noqa: BLE001
            own = "Riko"
        if device_tokens(device) == device_tokens(own):
            return None
        return named_client(ma.remembered(), device, loose=loose)

    def _player_for(cid: str) -> str:
        return str((ma.remembered().get(cid) or {}).get("player") or "")

    def _pc_cid(cid) -> bool:
        try:
            return bool(cid) and is_pc(ma.remembered().get(cid) or {})
        except Exception:  # noqa: BLE001
            return False

    def _pc_usable(cid, a: dict, turn_ctx: dict) -> bool:
        """Round MA4: a redirect to the PC's Music Assistant companion
        player happens only while its HA entity is usable and the owner
        did not ask for Spotify; otherwise Spotify keeps the call (the
        PC's Spotify player is 'Riko')."""
        if _said_spotify(a, turn_ctx):
            return False
        try:
            return ma.player_ready(_player_for(cid)) is not None
        except Exception:  # noqa: BLE001
            return False

    def _pc_has_music(cid, a: dict, turn_ctx) -> bool:
        """The PC's MA player is playing or paused (and Spotify wasn't
        named) — only then does a control named at the PC go to MA."""
        if _said_spotify(a, turn_ctx if isinstance(turn_ctx, dict) else {}):
            return False
        try:
            player = ma.player_ready(_player_for(cid))
        except Exception:  # noqa: BLE001
            return False
        return bool(player) and player["state"] in ("playing", "paused")

    def _redirect_cid(device: str, a: dict, turn_ctx: dict):
        """The remembered MA client a NAMED device redirects to, or None.
        The Show keeps its MA1c rule; the PC (round MA4) only while
        usable and Spotify wasn't asked for."""
        cid = _named_ma(device)
        if cid and _pc_cid(cid) and not _pc_usable(cid, a, turn_ctx):
            return None
        return cid

    def _spotify_device(device: str) -> str:
        """'my PC' on the Spotify path = the desktop's own Spotify player
        (Settings device_name, '' = that default) — round MA4: 'play X on
        Spotify on my PC' must not fail on a device literally called
        'my PC'."""
        return "" if names_pc(device) else device

    def _ma_player_named(device: str, a: dict | None = None,
                         turn_ctx: dict | None = None) -> str:
        """Loose fallback after Spotify said no device has that name: a
        remembered client (any word, show<->echo), else ANY Music
        Assistant player whose name carries every word. The PC's player
        (round MA4) only while usable and Spotify wasn't asked for."""
        cid = _named_ma(device, loose=True)
        if cid:
            if _pc_cid(cid) and not _pc_usable(cid, a or {}, turn_ctx or {}):
                return ""
            return _player_for(cid)
        try:
            if not ma.available():
                return ""
            toks = device_tokens(device)
            for p in ma.players():
                if strict_words_match(p["name"], toks):
                    return p["name"]
        except Exception:  # noqa: BLE001 — Spotify's own error stands
            return ""
        return ""

    def _said_spotify(a: dict, turn_ctx: dict) -> bool:
        """Did the owner name Spotify? The turn's user text (ctx
        'user_text', set by the chat turn) or — when a caller has none —
        the tool's own query (a Spotify link/URI counts)."""
        q = str(a.get("query") or "")
        if parse_spotify_ref(q) is not None:
            return True
        text = str(turn_ctx.get("user_text") or "") + " " + q
        return bool(_SPOTIFY_WORD.search(text))

    def _implicit_cid(turn_ctx: dict) -> str | None:
        """No device named: the ASKING client, when its prefs say
        music_default 'tidal' and it registered an MA player (owner: the
        Show's default is TIDAL via Music Assistant)."""
        source = str(turn_ctx.get("source") or "").strip().lower()
        channel = turn_ctx.get("clients")
        if not source or channel is None:
            return None
        fn = getattr(channel, "client_prefs", None)
        try:
            prefs = fn(source) if fn is not None else {}
        except Exception:  # noqa: BLE001
            prefs = {}
        if str((prefs or {}).get("music_default") or "").lower() != "tidal":
            return None
        mem = ma.remembered()
        cid = next((c for c in mem if c.lower() == source), None)
        if cid is None:
            online = {}
            ofn = getattr(channel, "online_clients", None)
            try:
                online = {str(c.get("client_id") or ""): c
                          for c in (ofn() or [])} if ofn else {}
            except Exception:  # noqa: BLE001
                online = {}
            cid = next((c for c in mem if c in online and str(
                online[c].get("kind") or "").lower() == source), None)
        if cid is None or not ma.available():
            return None
        return cid

    def _ma_play(a: dict, player: str, user_text: str = "") -> dict:
        out = ma.play_tidal(
            tidal_hub, {"query_or_id": str(a.get("query") or ""),
                        "kind": str(a.get("kind") or ""),
                        "shuffle": bool(a.get("shuffle"))},
            {"player": player}, _row_line, _play_payload, note=MA_NOTE,
            user_text=user_text)
        out["redirected_from"] = "spotify"
        return out

    def play(args: dict, ctx: dict | None = None):
        a = args or {}
        turn_ctx = ctx if isinstance(ctx, dict) else {}
        device = str(a.get("device") or "").strip()
        if _ma_ready():
            # MA1c: the named device is a Music Assistant client (the
            # Show) → TIDAL through MA, before any Spotify device lookup
            cid = _redirect_cid(device, a, turn_ctx) if device else (
                None if _said_spotify(a, turn_ctx)
                else _implicit_cid(turn_ctx))
            if cid:
                return _ma_play(a, _player_for(cid),
                                str(turn_ctx.get("user_text") or ""))
        if device and names_pc(device):
            a = dict(a, device=_spotify_device(device))
        try:
            return _spotify_play(a, turn_ctx)
        except SpotifyNoDevice:
            player = _ma_player_named(device, a, turn_ctx) \
                if (device and _ma_ready()) else ""
            if not player:
                raise
            return _ma_play(a, player, str(turn_ctx.get("user_text") or ""))

    def _spotify_play(args: dict, ctx: dict | None = None):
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
        # Spotify, exactly as before. MA1c: a named device resolves like
        # spotify_play's (every word = the Show; a looser match only when
        # no online Spotify device has that name), and a named MA player
        # never falls through to Spotify.
        device = str(a.get("device") or "").strip()
        if music_assistant is not None and ctx is not None:
            named = None
            skip_ma = False
            if device and _ma_ready():
                named = _named_ma(device)
                if named is None and not _is_spotify_device(device):
                    named = _named_ma(device, loose=True)
                if named and _pc_cid(named) and not _pc_has_music(
                        named, a, ctx):
                    # round MA4: 'pause the music on my PC' while the PC's
                    # MA player has nothing loaded = the PC's Spotify
                    # player ('Riko'), exactly as before MA4
                    named = None
                    device = ""
                    skip_ma = True
            if not skip_ma and (named or not device):
                ma_line = music_assistant.control_for_source(
                    str(a.get("action") or ""), a.get("value"), ctx,
                    device="", device_words=_device_words,
                    named_cid=named)
                if ma_line:
                    return ma_line
        if str(a.get("action") or "").strip().lower() == "repeat":
            # round MA1d: repeat is a Music Assistant (Show) action; the
            # Spotify path has no repeat control
            return ("Repeat works on the Show's Music Assistant player; "
                    "Spotify repeat isn't available here.")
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

    def _is_spotify_device(device: str) -> bool:
        try:
            needle = device.lower()
            return any(needle == d["name"].lower() or needle in
                       d["name"].lower() for d in hub.devices())
        except Exception:  # noqa: BLE001
            return False

    def _move_to_ma(player: str):
        """spotify_transfer to the Show (MA1c): a Spotify stream can't move
        to a Music Assistant player, so the hub plays the same track from
        TIDAL there and pauses Spotify once the Show confirms it."""
        snap = hub.now_playing(force=True)
        if not snap.get("uri"):
            return (f"Nothing is playing on Spotify to move. {player} plays "
                    "TIDAL through Music Assistant — ask for a song there.")
        query = " ".join(x for x in (snap.get("track"), snap.get("artists"))
                         if x)
        out = _ma_play({"query": query, "kind": "track"}, player)
        if out.get("playing"):
            try:
                hub.control("pause")
                out["line"] += " Spotify paused."
            except Exception:  # noqa: BLE001 — the Show plays; say so only
                pass
        return out

    def transfer(args: dict, ctx: dict | None = None):
        device = str((args or {}).get("device") or "")
        turn_ctx = ctx if isinstance(ctx, dict) else {}
        if _ma_ready():
            cid = _redirect_cid(device, {}, turn_ctx)
            if cid:
                return _move_to_ma(_player_for(cid))
        try:
            r = hub.transfer(_spotify_device(device) or (
                str(hub.settings().get("device_name") or "Riko")
                if names_pc(device) else device))
        except SpotifyNoDevice:
            player = _ma_player_named(device, {}, turn_ctx) \
                if _ma_ready() else ""
            if not player:
                raise
            return _move_to_ma(player)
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
                name in ("spotify_control", "spotify_transfer")
                and music_assistant is not None)),
            run=runs[name], label=label))
    del cfg
    return specs
