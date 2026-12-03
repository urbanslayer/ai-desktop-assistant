"""Spotify hub tools (music phase 1, docs/SPOTIFY_NOTES.md + docs/TOOLS.md D).

Seven tools, all routed through the hub's SpotifyHub (hub/spotify.py): the hub
holds the token, enforces the dev-mode quota back-off and keeps the answers
human-readable (docs/ROUNDS.md: a tool result verifies the effect and says it
in one plain line). Nothing here streams audio — the Web API only controls
real Spotify Connect devices (the Amazon Echos, a phone). Round MA6a
(docs/MUSIC_ASSISTANT.md "MA6"): the desktop has no Spotify player of its
own any more; a spotify_* call aimed at ANY Music Assistant player (the
Show, the PC's MA companion, other MA players) plays through Music
Assistant, with Spotify items preferred when the owner said Spotify.
Owner playlists/liked songs come from GET /me/playlists and /me/tracks —
catalogue /search does not reliably surface the owner's own (private)
playlists.
"""
from __future__ import annotations

try:                                   # package mode (uv run python -m hub.server)
    from ..spotify import SpotifyNoDevice, normalise_name
    from ..music_assistant import named_client, strict_words_match, \
        device_tokens, is_pc, names_pc, preferred_provider, line_offline
except ImportError:                    # standalone mode (`python server.py` in hub/)
    from spotify import (SpotifyNoDevice,  # type: ignore[no-redef]
                         normalise_name)
    from music_assistant import (named_client,  # type: ignore[no-redef]
                                 strict_words_match, device_tokens, is_pc,
                                 names_pc, preferred_provider, line_offline)
from .registry import ToolSpec
from .tidal_tools import _device_words, _play_payload, _row_line

# round MA1c (docs/API.md "Wrong-tool redirect"): the Show is not a Spotify Connect
# device — it plays through Music Assistant. A spotify_* call that names it
# (or comes FROM it) is redirected hub-side instead of failing on Spotify's
# device lookup. Round MA6a: the note names the provider that actually
# played (MA has TIDAL and Spotify) — " (TIDAL via Music Assistant)" or
# " (Spotify via Music Assistant)".
MA_NOTE = " (TIDAL via Music Assistant)"
LINE_PC_NO_SPOTIFY = (
    "The PC's Music Assistant player isn't usable right now, so nothing was "
    "sent — the PC has no Spotify Connect player of its own any more.")


class TidalNotConfigured(Exception):
    """Same class NAME as hub/tidal.py's: play_tidal then falls back to
    Music Assistant's own search (no TIDAL hub wired into these specs)."""


class _NoTidal:
    def resolve_play(self, query, kind=""):
        raise TidalNotConfigured("TIDAL is not configured")

DESCRIPTIONS = {
    "spotify_play": (
        "Play music on Spotify. The Echo Show and the PC are Music Assistant "
        "players: it plays there through Music Assistant (use tidal_play "
        "unless the owner says Spotify); Echos/phone are Spotify Connect. "
        "query: a song, artist, album or playlist name (or 'some <mood>' "
        "words); a spotify:<type>:<id> URI or open.spotify.com link plays "
        "DIRECTLY. For the owner's own playlists (\\\"my X playlist\\\") use "
        "kind=playlist (library first). 'my liked songs' plays the saved "
        "songs. Requires Spotify Premium. When your reply will be spoken "
        "aloud, the result may instead say the track is QUEUED and starts "
        "right after you finish speaking — announce it; do not claim it is "
        "playing yet."),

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
                       "description": "the device the owner named (a "
                                      "Connect device or a Music Assistant "
                                      "player); empty = the device you're "
                                      "talking through, else the active "
                                      "Spotify device"},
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

    def _own_tokens() -> list:
        try:
            own = str(hub.settings().get("device_name") or "Riko")
        except Exception:  # noqa: BLE001
            own = "Riko"
        return device_tokens(own)

    def _named_ma(device: str, loose: bool = False):
        """named_client, except the Spotify settings device name ('Riko' —
        Settings device_name; a Connect device of that name, if the owner
        still runs one, stays on Spotify) is never the Show, even though
        the Show's MA player is called 'Riko Show'."""
        if device_tokens(device) == _own_tokens():
            return None
        return named_client(ma.remembered(), device, loose=loose)

    def _player_for(cid: str) -> str:
        return str((ma.remembered().get(cid) or {}).get("player") or "")

    def _pc_cid(cid) -> bool:
        try:
            return bool(cid) and is_pc(ma.remembered().get(cid) or {})
        except Exception:  # noqa: BLE001
            return False

    def _usable(cid) -> bool:
        """The client's remembered MA player is usable right now (MA
        available, HA reports the entity in any state but unavailable)."""
        try:
            return ma.player_ready(_player_for(cid)) is not None
        except Exception:  # noqa: BLE001
            return False

    def _prefer(a: dict, turn_ctx: dict) -> str:
        """Round MA6a: which provider wins ties in MA's mixed results for
        a spotify_* call. 'spotify' when the owner named Spotify (or sent a
        Spotify link) — and when there are no owner words at all (an API
        caller: the Spotify tool is the only signal). A chat turn whose
        words don't say Spotify keeps the owner's preferred TIDAL: the
        model often reaches for spotify_play on a plain 'play X'."""
        user_text = str(turn_ctx.get("user_text") or "")
        if not user_text.strip():
            return "spotify"
        return preferred_provider(user_text, str(a.get("query") or ""))

    def _redirect_cid(device: str):
        """The remembered MA client a NAMED device means (strict words),
        or None. Round MA6a: the PC's player is no longer skipped when the
        owner says Spotify (the PC has no Spotify player of its own)."""
        return _named_ma(device)

    def _ma_player_strict(device: str) -> str:
        """Round MA6a: ANY Music Assistant player whose name carries every
        word of `device` (the TV stick, a speaker nobody registered) — so a
        spotify_* call aimed at it goes through MA before Spotify's device
        lookup. '' when MA is down or no player matches."""
        toks = device_tokens(device)
        if not toks or toks == _own_tokens():
            return ""
        try:
            if not ma.available():
                return ""
            for p in ma.players():
                if strict_words_match(p["name"], toks):
                    return p["name"]
        except Exception:  # noqa: BLE001
            return ""
        return ""

    def _ma_player_named(device: str) -> str:
        """Loose fallback after Spotify said no device has that name: a
        remembered client (any word, show<->echo), else ANY Music
        Assistant player whose name carries every word."""
        cid = _named_ma(device, loose=True)
        if cid:
            return _player_for(cid)
        return _ma_player_strict(device)

    def _implicit_cid(turn_ctx: dict) -> str | None:
        """No device named: the ASKING client, when it registered an MA
        player that is usable right now (round MA6a: whatever its
        music_default says — 'spotify' collapses to Music Assistant too)."""
        source = str(turn_ctx.get("source") or "").strip().lower()
        channel = turn_ctx.get("clients")
        if not source:
            return None
        mem = ma.remembered()
        cid = next((c for c in mem if c.lower() == source), None)
        if cid is None and channel is not None:
            online = {}
            ofn = getattr(channel, "online_clients", None)
            try:
                online = {str(c.get("client_id") or ""): c
                          for c in (ofn() or [])} if ofn else {}
            except Exception:  # noqa: BLE001
                online = {}
            cid = next((c for c in mem if c in online and str(
                online[c].get("kind") or "").lower() == source), None)
        if cid is None or not _usable(cid):
            return None
        return cid

    def _ma_play(a: dict, player: str, turn_ctx: dict | None = None,
                 prefer: str | None = None) -> dict:
        turn_ctx = turn_ctx if isinstance(turn_ctx, dict) else {}
        out = ma.play_tidal(
            tidal_hub, {"query_or_id": str(a.get("query") or ""),
                        "kind": str(a.get("kind") or ""),
                        "shuffle": bool(a.get("shuffle"))},
            {"player": player}, _row_line, _play_payload, note=None,
            user_text=str(turn_ctx.get("user_text") or ""),
            prefer=prefer or _prefer(a, turn_ctx))
        out["redirected_from"] = "spotify"
        return out

    def _pc_unusable(cid) -> dict:
        name = _player_for(cid)
        try:
            player = ma.find_player(name) if ma.available() else None
        except Exception:  # noqa: BLE001
            player = None
        line = (line_offline(player["name"], pc=True)
                if player is not None else LINE_PC_NO_SPOTIFY)
        return {"playing": False, "player_online": False,
                "via": "music_assistant", "line": line}

    def _pc_cid_any() -> str | None:
        try:
            return next((c for c, m in ma.remembered().items()
                         if is_pc(m)), None)
        except Exception:  # noqa: BLE001
            return None

    def play(args: dict, ctx: dict | None = None):
        a = args or {}
        turn_ctx = ctx if isinstance(ctx, dict) else {}
        device = str(a.get("device") or "").strip()
        if _ma_ready() or (device and ma is not None and ma.configured):
            # MA1c/MA6a: a named Music Assistant player (a registered
            # client, or any MA player by its name) — or, with no device,
            # the asking client's own usable MA player — plays through
            # MA, before any Spotify device lookup
            if device:
                cid = _redirect_cid(device) if _ma_ready() else None
                if cid:
                    if _pc_cid(cid) and not _usable(cid):
                        return _pc_unusable(cid)
                    return _ma_play(a, _player_for(cid), turn_ctx)
                if names_pc(device):
                    pc = _pc_cid_any()
                    if pc and _usable(pc):
                        return _ma_play(a, _player_for(pc), turn_ctx)
                    return (_pc_unusable(pc) if pc else
                            {"playing": False, "player_online": False,
                             "line": LINE_PC_NO_SPOTIFY})
                name = _ma_player_strict(device)
                if name:
                    return _ma_play(a, name, turn_ctx)
            elif _ma_ready():
                cid = _implicit_cid(turn_ctx)
                if cid:
                    return _ma_play(a, _player_for(cid), turn_ctx)
        if device and names_pc(device):
            return {"playing": False, "player_online": False,
                    "line": LINE_PC_NO_SPOTIFY}
        try:
            return _spotify_play(a, turn_ctx)
        except SpotifyNoDevice:
            player = _ma_player_named(device) \
                if (device and _ma_ready()) else ""
            if not player:
                raise
            return _ma_play(a, player, turn_ctx)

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
        # never falls through to Spotify. Round MA6a: the PC named while
        # its MA player is idle gets the plain MA line (the PC has no
        # Spotify player any more), and ANY MA player named by its own
        # name is controlled through MA.
        device = str(a.get("device") or "").strip()
        action = str(a.get("action") or "")
        if music_assistant is not None and ctx is not None:
            named = None
            if device and _ma_ready():
                named = _named_ma(device)
                if named is None and names_pc(device):
                    named = _pc_cid_any()
                if named is None and not _is_spotify_device(device):
                    named = _named_ma(device, loose=True)
            if named or not device:
                ma_line = music_assistant.control_for_source(
                    action, a.get("value"), ctx,
                    device="", device_words=_device_words,
                    named_cid=named)
                if ma_line:
                    return ma_line
            elif device and not _is_spotify_device(device):
                name = _ma_player_strict(device)
                if name:
                    ma_line = music_assistant.control_player(
                        name, action, a.get("value"))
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
            return ("No Spotify Connect device is online — open Spotify on "
                    "a phone or wake an Echo. The Show and the PC play "
                    "through Music Assistant (name them as the device).")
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

    def _move_to_ma(player: str, turn_ctx: dict | None = None):
        """spotify_transfer to a Music Assistant player (MA1c): a Spotify
        Connect stream can't move to an MA player, so the hub plays the
        same track there through MA — round MA6a: from Spotify (MA's
        Spotify provider) first, since it IS the Spotify track — and pauses
        Spotify once the player confirms it."""
        snap = hub.now_playing(force=True)
        if not snap.get("uri"):
            return (f"Nothing is playing on Spotify to move. {player} plays "
                    "through Music Assistant — ask for a song there.")
        query = " ".join(x for x in (snap.get("track"), snap.get("artists"))
                         if x)
        out = _ma_play({"query": query, "kind": "track"}, player, turn_ctx,
                       prefer="spotify")
        if out.get("playing"):
            try:
                hub.control("pause")
                out["line"] += " Spotify paused."
            except Exception:  # noqa: BLE001 — the player plays; say so only
                pass
        return out

    def transfer(args: dict, ctx: dict | None = None):
        device = str((args or {}).get("device") or "")
        turn_ctx = ctx if isinstance(ctx, dict) else {}
        if _ma_ready():
            cid = _redirect_cid(device)
            if cid is None and names_pc(device):
                cid = _pc_cid_any()
            if cid:
                if _pc_cid(cid) and not _usable(cid):
                    return _pc_unusable(cid)
                return _move_to_ma(_player_for(cid), turn_ctx)
        if names_pc(device):
            return {"playing": False, "player_online": False,
                    "line": LINE_PC_NO_SPOTIFY}
        if ma is not None and ma.configured and device.strip():
            name = _ma_player_strict(device)
            if name and not _is_spotify_device(device):
                return _move_to_ma(name, turn_ctx)
        try:
            r = hub.transfer(device)
        except SpotifyNoDevice:
            player = _ma_player_named(device) if _ma_ready() else ""
            if not player:
                raise
            return _move_to_ma(player, turn_ctx)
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
