"""TIDAL hub tools (docs/ANDROID.md T1, docs/API.md "TIDAL").

Two tools through hub/tidal.py (TidalHub): `tidal_search` (catalogue
search with the client-credentials token — works with nobody logged in)
and `tidal_play` (resolve → hand off to the CLIENT tool `tidal_play_local`
on an online client, round T2: the Android Show opens the TIDAL app).
Playback is never the hub's job, so there is no player/device state here.

Spoken results never read a URL aloud: the human line names the track,
the JSON result carries the `link` field separately (the system prompt's
no-URL rule does the rest, same convention as the spotify_* tools).
"""
from __future__ import annotations

import time

from .registry import ToolSpec, permission_for

CLIENT_PLAY_TOOL = "tidal_play_local"

DESCRIPTIONS = {
    "tidal_search": (
        "Search the TIDAL catalogue: query is a song, artist, album or "
        "playlist name; kind: track (default) | album | playlist | artist. "
        "Returns compact rows {kind, id, title, artists, album, "
        "duration_s, explicit, url} — name titles/artists in your reply, "
        "NEVER read a url aloud (the link rides along for the screen)."),
    "tidal_play": (
        "Play on TIDAL: query_or_id is a song/artist/album/playlist name "
        "or an exact TIDAL id (digits = track/album, UUID = playlist); "
        "kind as above (omit to guess). Resolves the best hit and hands it "
        "to the owner's online TIDAL player app (the Echo Show app "
        "implements the play). If no TIDAL player is online nothing "
        "starts — say that plainly and offer the link; do not claim it is "
        "playing."),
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


def build_tidal_specs(hub, tools_cfg: dict | None = None,
                      clients=None) -> list[ToolSpec]:
    """tidal_* specs bound to a TidalHub (hub/tidal.py) + the client
    channel. LISTED while tools are on, OFFERED only when TIDAL is
    configured (ToolSpec.available), like the spotify_* tools."""
    cfg = dict(tools_cfg or {})
    permissions = cfg.get("permissions") or {}

    def _available() -> bool:
        try:
            return bool(hub.configured())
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
        row = hub.resolve_play(str(a.get("query_or_id") or ""),
                               str(a.get("kind") or ""))
        payload = _play_payload(row)
        turn_ctx = ctx if isinstance(ctx, dict) else {}
        spec = None
        channel = turn_ctx.get("clients") if turn_ctx else None
        if channel is not None:
            for s in channel.online_tool_specs():
                if getattr(s, "display", "") == CLIENT_PLAY_TOOL:
                    spec = s
                    break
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
        return {"playing": True, "player_online": True, **payload,
                "link": row["url"], "player": spec.client_id,
                "line": f"Playing {line} on the TIDAL player." + alt_note}

    runs = {"tidal_search": search, "tidal_play": play}
    specs = []
    for name, risk, params, label in SPECS:
        specs.append(ToolSpec(
            name=name, display=name, description=DESCRIPTIONS[name],
            parameters=params, source="hub", risk=risk,
            available=_available(),
            needs_ctx=(name == "tidal_play"),
            run=runs[name], label=label))
    del cfg
    return specs
