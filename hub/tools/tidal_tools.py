"""TIDAL hub tools (docs/ANDROID.md T1, docs/API.md "TIDAL").

Two tools through hub/tidal.py (TidalHub): `tidal_search` (catalogue
search with the client-credentials token — works with nobody logged in)
and `tidal_play` (resolve → hand off to the CLIENT tool `tidal_play_local`
on an online client, round T2: the Android Show opens the TIDAL app;
round T3 the desktop adds TIDAL Hi-Fi as a second target).
Playback is never the hub's job, so there is no player/device state here.

Which client plays when SEVERAL registered tidal_play_local (round T3,
reordered in round MA1b): a device the owner NAMED in the request
(device="my PC" / "the Show") wins, else the client the turn came from
(ctx['source'] — the chat request's source/client, matched against
client_id / kind / name), else the most recently active, else the first.
The result names the device that played.

Spoken results never read a URL aloud: the human line names the track,
the JSON result carries the `link` field separately (the system prompt's
no-URL rule does the rest, same convention as the spotify_* tools).
"""
from __future__ import annotations

import re
import time

from .registry import ToolSpec, permission_for

try:                                   # package mode (uv run python -m hub.server)
    from ..music_assistant import pick_target as _ma_pick
except ImportError:                    # standalone mode (`python server.py` in hub/)
    from music_assistant import pick_target as _ma_pick  # type: ignore[no-redef]

CLIENT_PLAY_TOOL = "tidal_play_local"

# Owner phrasing -> strings that identify such a client (client_id, name
# or kind all count; round T3 "on my PC" / "on the Show").
_DEVICE_WORDS = {
    "pc": ("pc", "desktop", "computer"),
    "computer": ("pc", "desktop", "computer"),
    "desktop": ("pc", "desktop", "computer"),
    "show": ("show", "echo", "android"),
    "echo": ("show", "echo", "android"),
    "speaker": ("show", "echo", "speaker", "android"),
    "phone": ("phone", "android"),
}
_DEVICE_STOP = {"my", "the", "own", "on", "device", "player", "use",
                "play", "put", "it", "to", "in", "a", "an", "her", "his"}


def _device_words(text) -> tuple[str, ...]:
    text = str(text or "").strip().lower()
    if not text:
        return ()
    words: set[str] = set(_DEVICE_WORDS.get(text, ()))
    for tok in re.findall(r"[a-z0-9]+", text):
        if tok in _DEVICE_STOP:
            continue
        words.update(_DEVICE_WORDS.get(tok, (tok,)))
    return tuple(sorted(words))

DESCRIPTIONS = {
    "tidal_search": (
        "Search the TIDAL catalogue: query is a song, artist, album or "
        "playlist name. Returns compact rows {kind, id, title, artists, "
        "album, duration_s, explicit, url} — name titles/artists in your "
        "reply, NEVER read a url aloud (the link rides along for the "
        "screen)."),
    "tidal_play": (
        "Play on TIDAL (your library playlists too; shuffle/repeat). "
        "query_or_id is a song/artist/album/playlist name "
        "or an exact TIDAL id (digits = track/album, UUID = playlist). "
        "Resolves the best hit and hands it to the owner's online TIDAL "
        "player (the Echo Show and — while its Music Assistant companion "
        "runs — the PC play through Music Assistant, the PC's TIDAL Hi-Fi "
        "app is the fallback; MA also has the owner's own playlists: 'my "
        "anime playlist' = kind=playlist, query 'anime'). shuffle=true / "
        "repeat=off|all|one set those for the Show. When the owner names "
        "the device ('on my PC', 'on the Show'), pass those exact words as "
        "device — the named device wins. Otherwise the player is the "
        "device this request came from, else the most recently active one. "
        "If no TIDAL player is online nothing starts — say that plainly "
        "and offer the link; do not claim it is playing."),
}

SPECS = (
    ("tidal_search", "read", {
        "type": "object",
        "properties": {
            "query": {"type": "string",
                      "description": "song / artist / album / playlist words"},
            "kind": {"type": "string",
                     "enum": ["track", "album", "playlist", "artist"]},
        },
        "required": ["query"],
    }, lambda a: f"searching TIDAL for "
                 f"“{str((a or {}).get('query', ''))[:60]}”"),
    ("tidal_play", "act", {
        "type": "object",
        "properties": {
            "query_or_id": {"type": "string",
                            "description": "song/artist/album/playlist name "
                                           "or exact TIDAL id"},
            "kind": {"type": "string",
                     "enum": ["track", "album", "playlist", "artist"]},
            "device": {"type": "string",
                       "description": "the device the owner named for "
                                      "playback (e.g. 'my PC', 'the "
                                      "Show'), empty = pick automatically"},
            "artist": {"type": "string",
                       "description": "the artist, when the owner said "
                                      "'X by Y'"},
            "shuffle": {"type": "boolean",
                        "description": "shuffle (playlists/albums)"},
            "repeat": {"type": "string", "enum": ["off", "all", "one"]},
        },
        "required": ["query_or_id"],
    }, lambda a: f"playing “{str((a or {}).get('query_or_id', ''))[:60]}” "
                 f"on TIDAL"),
)


def _row_line(row: dict) -> str:
    who = f" by {row['artists']}" if row.get("artists") else ""
    if row["kind"] == "playlist":
        return f"TIDAL playlist “{row['title']}”"
    if row["kind"] == "artist":
        return f"the artist {row['title']}"
    if row["kind"] == "album":
        return f"TIDAL album “{row['title']}”{who}"
    return f"“{row['title']}”{who}"


def _play_payload(row: dict) -> dict:
    """The exact tidal_play_local argument contract (docs/API.md)."""
    return {"kind": row["kind"], "id": row["id"], "url": row["url"],
            "title": row["title"], "artist": row.get("artists") or ""}


def _client_records(channel) -> dict:
    """client_id -> online record ({name, kind, seconds_since_seen, …});
    {} when the channel test double does not expose them."""
    fn = getattr(channel, "online_clients", None)
    if fn is None:
        return {}
    try:
        return {str(c.get("client_id") or ""): c for c in (fn() or [])}
    except Exception:
        return {}


def _client_haystack(cid: str, rec: dict) -> str:
    return " ".join([cid, str(rec.get("name") or ""),
                     str(rec.get("kind") or "")]).lower()


def _matches_device(cid: str, rec: dict, words) -> bool:
    hay = _client_haystack(cid, rec)
    return any(w in hay for w in words)


def pick_client_play_spec(specs: list, records: dict, source: str = "",
                          device: str = "") -> tuple:
    """Target selection over the ONLINE tidal_play_local specs (round T3,
    reordered in MA1b): the device named in the request → the turn's own
    client/source → the most recently active → the first. Returns (spec, reason) or
    (None, 'none'). One spec per client (the first registration wins,
    matching online_tool_specs' own dedup)."""
    if not specs:
        return None, "none"
    by_client: dict[str, ToolSpec] = {}
    for s in specs:
        by_client.setdefault(str(getattr(s, "client_id", "") or ""), s)
    words = _device_words(device)
    if words:
        for cid, s in by_client.items():
            if _matches_device(cid, records.get(cid, {}), words):
                return s, "named"
    source = str(source or "").strip().lower()
    if source:
        for cid, s in by_client.items():
            if cid.lower() == source:
                return s, "turn"
        words = _device_words(source)
        for cid, s in by_client.items():
            if words and _matches_device(cid, records.get(cid, {}), words):
                return s, "turn"

    def recency(s):
        rec = records.get(str(getattr(s, "client_id", "") or ""), {})
        try:
            return float(rec.get("seconds_since_seen", 1e18))
        except (TypeError, ValueError):
            return 1e18
    # min() keeps registration order on ties (and with no records at all)
    return min(by_client.values(), key=recency), (
        "recent" if records else "first")


def build_tidal_specs(hub, tools_cfg: dict | None = None,
                      clients=None, music_assistant=None) -> list[ToolSpec]:
    """tidal_* specs bound to a TidalHub (hub/tidal.py) + the client
    channel. LISTED while tools are on, OFFERED only when TIDAL is
    configured (ToolSpec.available), like the spotify_* tools.
    `music_assistant` (hub/music_assistant.py, round MA1) routes tidal_play
    for clients that registered a Music Assistant player; tidal_play is
    then also offered when only Music Assistant can play."""
    cfg = dict(tools_cfg or {})
    permissions = cfg.get("permissions") or {}
    ma = music_assistant

    def _available() -> bool:
        try:
            return bool(hub.configured())
        except Exception:
            return False

    def _play_available() -> bool:
        if _available():
            return True
        try:
            return bool(ma is not None and ma.offerable())
        except Exception:
            return False

    def search(args: dict):
        a = args or {}
        rows = hub.search(str(a.get("query") or ""),
                          str(a.get("kind") or "track"), limit=5)
        if not rows:
            return {"results": [],
                    "line": f"TIDAL found nothing for “{a.get('query')}”."}
        lines = [f"{i + 1}. {_row_line(r)}" for i, r in enumerate(rows)]
        return {"results": rows,
                "line": ("TIDAL results: " + "; ".join(lines)
                         + " — name titles/artists only, do not read the "
                         "links aloud.")}

    def play(args: dict, ctx: dict | None = None):
        a = args or {}
        turn_ctx = ctx if isinstance(ctx, dict) else {}
        channel = turn_ctx.get("clients") if turn_ctx else None
        specs = [s for s in (channel.online_tool_specs() if channel
                             is not None else [])
                 if getattr(s, "display", "") == CLIENT_PLAY_TOOL]
        records = _client_records(channel) if channel is not None else {}
        # ── round MA1 hook (docs/MUSIC_ASSISTANT.md): when any client has
        # registered a Music Assistant player, the T3 order runs over the
        # hand-off clients AND the MA clients; an MA pick plays through
        # Home Assistant. Without MA clients this block is skipped and the
        # T3 path below runs exactly as before.
        ma_target = None
        ma_fallback = ""
        if ma is not None and ma.has_clients():
            ma_target = _ma_pick(specs, records, ma.remembered(),
                                 source=str(turn_ctx.get("source") or ""),
                                 device=str(a.get("device") or ""),
                                 device_words=_device_words)
            if ma_target is not None and ma_target["player"] and (
                    ma_target["spec"] is None or ma.available()):
                # round MA1d: the owner's own words ride along, so an
                # explicit 'shuffle' is applied even when the model
                # didn't pass shuffle=true (hub-side backstop)
                out = ma.play_tidal(hub, a, ma_target, _row_line,
                                    _play_payload,
                                    user_text=str(turn_ctx.get("user_text")
                                                  or ""))
                # round MA4: a client with BOTH a Music Assistant player
                # and tidal_play_local (the PC: MA desktop companion +
                # TIDAL Hi-Fi) plays through MA while its HA entity is
                # usable; when MA could not even reach the player (HA
                # unreachable, no such player, player offline — nothing
                # was sent) TIDAL Hi-Fi is the fallback.
                if ma_target["spec"] is None or out.get("player_online",
                                                        True):
                    return out
                ma_fallback = str(out.get("line") or "")
        row = hub.resolve_play(str(a.get("query_or_id") or ""),
                               str(a.get("kind") or ""))
        payload = _play_payload(row)
        if ma_target is not None:
            spec = ma_target["spec"]
        else:
            # a named device first (MA1b), then the turn's own client,
            # then the most recently active, then the first
            spec, _reason = pick_client_play_spec(
                specs, records, source=str(turn_ctx.get("source") or ""),
                device=str(a.get("device") or ""))
        player_name = ""
        if spec is not None:
            cid = str(getattr(spec, "client_id", "") or "")
            player_name = str((records.get(cid) or {}).get("name")
                              or cid or "the TIDAL player")
        line = _row_line(row)
        alts = [x for x in (row.get("alternatives") or []) if x]
        alt_note = (" Other TIDAL matches: "
                    + ", ".join(f"“{x}”" for x in alts)
                    + " — say which one you meant if it wasn't this."
                    if alts else "")
        if spec is None:
            return {"playing": False, "player_online": False,
                    **payload, "link": row["url"],
                    "line": f"No TIDAL player is online (the Echo Show app "
                            f"plays TIDAL). {line} — offer this link to "
                            f"the user (do not read it aloud).{alt_note}"}
        perm = permission_for(spec.name, "client", spec.risk, permissions,
                              getattr(spec, "permission_override", ""),
                              getattr(spec, "permission_default", ""))
        wait = 20.0
        if turn_ctx.get("deadline"):
            wait = max(5.0, turn_ctx["deadline"] - time.monotonic())
        out = channel.dispatch(spec, payload, needs_approval=(perm == "ask"),
                               summary=f"play {payload['title']} on TIDAL",
                               wait_seconds=wait)
        if not out.get("ok"):
            return {"playing": False, "player_online": True, **payload,
                    "link": row["url"],
                    "line": f"The TIDAL player did not start "
                            f"{line} ({out.get('error') or 'no answer'})."
                            + alt_note}
        out = {"playing": True, "player_online": True, **payload,
               "link": row["url"], "player": spec.client_id,
               "device": player_name,
               "line": f"Playing {line} on {player_name}." + alt_note}
        if ma_fallback:
            out["via"] = "tidal_hifi"
            out["fallback_from"] = "music_assistant"
            out["line"] = (f"Playing {line} on {player_name} with TIDAL "
                           f"Hi-Fi (Music Assistant couldn't use the PC's "
                           f"player: {ma_fallback})" + alt_note)
        return out

    runs = {"tidal_search": search, "tidal_play": play}
    specs = []
    for name, risk, params, label in SPECS:
        specs.append(ToolSpec(
            name=name, display=name, description=DESCRIPTIONS[name],
            parameters=params, source="hub", risk=risk,
            available=(_play_available() if name == "tidal_play"
                       else _available()),
            needs_ctx=(name == "tidal_play"),
            run=runs[name], label=label))
    del cfg
    return specs
