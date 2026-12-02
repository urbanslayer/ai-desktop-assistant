"""Music Assistant through Home Assistant (docs/MUSIC_ASSISTANT.md round MA1,
docs/API.md "Music Assistant").

The Show stops handing TIDAL ids to the TIDAL app: it registers a Music
Assistant (Sendspin) player instead — `music_player: {"kind": "sendspin",
"name": "Riko Show"}` in its client registration — and the hub tells Music
Assistant what to play through Home Assistant's `music_assistant.*` actions,
with the HA token the hub already holds (RIKO_HA_URL / RIKO_HA_TOKEN).
Search stays in Riko (hub/tidal.py); MA's own `music_assistant.search` is
only the fallback when the TIDAL catalogue is unavailable.

What lives here:

* `MusicAssistant` — a small blocking HA REST client: availability
  (`music_assistant` in `GET /api/config` components, cached 60 s), the MA
  players (`integration_entities('music_assistant')` filtered to
  `media_player.*` and rendered `tojson` through `POST /api/template`, then
  `GET /api/states`; fallback: media players carrying MA's
  `mass_player_type` attribute — an UNAVAILABLE MA player carries no such
  attribute, so the template path is the one that sees it), play /
  search / transport, and the per-client memory of registered player
  names (persisted, so "play X on the Show" works while the Show app is
  offline).
* `pick_target` — the target order (round MA1b: the NAMED device → the
  asking client → the most recently active → the first) over the
  `tidal_play_local` clients AND the clients that registered a Music
  Assistant player.

Shapes are pinned from a REAL capture (HA + MA 2.10.15, 2026-12-02):
the old `| list` template answered a Python repr (single quotes, button.*
entities included); an unavailable MA player is `state: unavailable` with
only device_class/icon/friendly_name/supported_features; `play_media` on
an unavailable player answers `200 []` and plays nothing — so the hub
checks the state first and never sends to an unavailable player; search
URIs carry the provider INSTANCE id (`tidal--<id>://track/<n>`) and are
passed to `play_media` verbatim.
* `play_tidal` / `control_for_source` — the tool-side flows the narrow
  hooks in hub/tools/tidal_tools.py and hub/tools/spotify_tools.py call.

Token safety (skill rule for every token-holding proxy): requests go ONLY
to RIKO_HA_URL's own origin with RELATIVE paths built here, redirects are
never followed (a 3xx is an error), and the token is a header — never in a
URL, a log line, an exception message or a result.

Every effect is verified: after `play_media` the player's state is read
again `settle_s` later (2 s; injectable for tests) and the result says
"Playing …" only when the state is `playing` and the title matches.
"""
from __future__ import annotations

import ast
import json
import logging
import re
import threading
import time
import unicodedata

import requests

log = logging.getLogger("riko.hub.music_assistant")

AVAILABLE_TTL_S = 60.0      # contract: availability cached 60 s
HA_TIMEOUT_S = 8.0
PLAY_SETTLE_S = 2.0         # contract: read the state ~2 s after play_media
CONTROL_SETTLE_S = 1.0      # pause/next re-read
STORE_KEY = "music_assistant_players"
PLAYER_KINDS = ("sendspin",)
NAME_MAX = 64

# media_id form for TIDAL items — pinned from the Music Assistant server
# source at tag 2.10.15 (the owner's add-on version):
#   music_assistant/helpers/uri.py parse_uri(): a "provider://media_type/
#   item_id" URI parses to (MediaType(media_type), provider, item_id), and
#   providers/tidal/manifest.json declares domain "tidal", so
#   `tidal://track/<id>` resolves straight to the TIDAL provider (MA's
#   get_provider() takes an instance id OR a domain).
# The share-URL branch only accepts `https://tidal.com/browse/<kind>/<id>`;
# the hub's own links (hub/tidal.py item_url) are `https://tidal.com/tracks/
# <id>`, which parse_uri would hand to the BUILTIN provider as a plain stream
# URL — so the hub never sends its link, always the tidal:// URI. HA's
# music_assistant media_player passes any media_id containing "://"
# through as a URI (homeassistant/components/music_assistant/
# media_player.py _async_handle_play_media).
MEDIA_ID_FMT = "tidal://{kind}/{id}"
MEDIA_TYPES = ("track", "album", "playlist", "artist")

# Artists: MA 2.10.15 plays an artist URI as that artist's tracks
# (player_queues/controller.py play_media expands it); `radio_mode` is
# documented there as "Deprecated — translated to a radio_playlist://
# dynamic playlist", so the hub never sends it.

LINE_NO_PLAYER = ("Music Assistant doesn't see the Show's player yet — "
                  "check Settings → Players in Music Assistant.")
LINE_NOT_INSTALLED = ("Music Assistant isn't set up in Home Assistant yet, "
                      "so the Show can't play TIDAL.")
LINE_UNCONFIRMED = "Sent to Music Assistant, not confirmed playing yet"
UNAVAILABLE = "unavailable"

# media_player entities only, as a JSON list (verified live: HA's REST
# template endpoint renders it as ["media_player.a", "media_player.b"]).
TEMPLATE_PLAYERS = ("{{ integration_entities('music_assistant') "
                    "| select('match', 'media_player\\.') | list "
                    "| tojson }}")


def line_offline(name: str) -> str:
    """The plain line for an MA player HA reports `unavailable` (the
    Show app's Sendspin player is not connected): nothing is sent."""
    return (f"{name} is offline in Music Assistant right now "
            f"(the Show app isn't connected).")


def parse_entity_list(out) -> list | None:
    """The template answer → [entity_id] or None. Accepts a JSON-typed
    list, JSON text, and — last resort — a Python-repr string (what the
    plain `| list` template renders)."""
    ids = out
    if isinstance(out, (str, bytes)):
        text = out.decode() if isinstance(out, bytes) else out
        text = text.strip()
        try:
            ids = json.loads(text)
        except ValueError:
            try:
                ids = ast.literal_eval(text)
            except (ValueError, SyntaxError, MemoryError, RecursionError):
                return None
    if not isinstance(ids, (list, tuple)):
        return None
    return [str(i) for i in ids if isinstance(i, str)]


class MaError(Exception):
    """One plain line; never carries a URL or the token."""


def _norm(text) -> str:
    s = unicodedata.normalize("NFKD", str(text or "")).casefold()
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^0-9a-z]+", "", s)


def same_name(a, b) -> bool:
    """Player-name match: case/space(/punctuation)-insensitive equality."""
    na, nb = _norm(a), _norm(b)
    return bool(na) and na == nb


def _title_match(want, got) -> bool:
    """MA titles may carry a version ('Halo (Remastered)'): either side
    containing the other counts, after normalising."""
    w, g = _norm(want), _norm(got)
    return bool(w and g) and (w in g or g in w)


def media_id_for(kind: str, item_id: str) -> str:
    return MEDIA_ID_FMT.format(kind=kind, id=item_id)


def clean_music_player(raw) -> dict | None:
    """A registration `music_player` object → {"kind", "name"} or None."""
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "").strip().lower()
    name = str(raw.get("name") or "").strip()[:NAME_MAX]
    if kind not in PLAYER_KINDS or not name:
        return None
    return {"kind": kind, "name": name}


class MusicAssistant:
    """Blocking HA REST client for Music Assistant (thread-safe)."""

    def __init__(self, ha_url: str = "", ha_token: str = "", store=None,
                 settle_s: float = PLAY_SETTLE_S,
                 control_settle_s: float = CONTROL_SETTLE_S,
                 sleep=time.sleep):
        self.base = str(ha_url or "").strip().rstrip("/")
        self.token = str(ha_token or "").strip()
        self.store = store
        self.settle_s = settle_s
        self.control_settle_s = control_settle_s
        self.sleep = sleep
        self._lock = threading.Lock()
        self._avail = None          # (monotonic, bool)
        self._refreshing = False
        self._mem: dict = {}        # client_id -> remembered player (no store)

    # ── config / HTTP ───────────────────────────────────────────────────
    @property
    def configured(self) -> bool:
        return bool(self.base and self.token)

    def _request(self, method: str, path: str, json_body=None):
        """One HA call → parsed JSON or text. `path` is always a relative
        path built here, so the token only ever travels to RIKO_HA_URL."""
        if not self.configured:
            raise MaError("Home Assistant is not configured on the hub")
        if not path.startswith("/api/"):
            raise MaError("refusing a non-HA path")
        try:
            r = requests.request(method, self.base + path, json=json_body,
                                 headers={"Authorization":
                                          f"Bearer {self.token}"},
                                 timeout=HA_TIMEOUT_S, allow_redirects=False)
        except requests.RequestException as exc:
            log.info("MA HA %s %s failed: %s", method, path.split("?")[0],
                     exc.__class__.__name__)
            raise MaError("Home Assistant is unreachable") from None
        if 300 <= r.status_code < 400:
            # a redirect could leave the HA host — never followed
            raise MaError("Home Assistant answered with a redirect")
        if r.status_code == 401:
            raise MaError("Home Assistant rejected the hub's token")
        if not r.ok:
            log.info("MA HA %s %s -> HTTP %d", method, path.split("?")[0],
                     r.status_code)
            raise MaError("Home Assistant returned an error")
        ctype = str(r.headers.get("Content-Type") or "")
        if "json" in ctype:
            try:
                return r.json()
            except ValueError:
                raise MaError("Home Assistant returned an error") from None
        return r.text

    # ── availability ────────────────────────────────────────────────────
    def available(self, force: bool = False) -> bool:
        """HA configured AND `music_assistant` among GET /api/config
        components (cached AVAILABLE_TTL_S). Never raises."""
        if not self.configured:
            return False
        now = time.monotonic()
        with self._lock:
            if (not force and self._avail
                    and now - self._avail[0] < AVAILABLE_TTL_S):
                return self._avail[1]
        try:
            cfg = self._request("GET", "/api/config")
            comps = cfg.get("components") if isinstance(cfg, dict) else None
            ok = isinstance(comps, list) and "music_assistant" in comps
        except MaError:
            ok = False
        with self._lock:
            self._avail = (time.monotonic(), ok)
        return ok

    def available_cached(self) -> bool:
        """Non-blocking: the last known availability (False when unknown);
        a stale/unknown cache kicks one background refresh."""
        if not self.configured:
            return False
        now = time.monotonic()
        with self._lock:
            cached = self._avail
            stale = cached is None or now - cached[0] >= AVAILABLE_TTL_S
            start = stale and not self._refreshing
            if start:
                self._refreshing = True
        if start:
            def _bg():
                try:
                    self.available(force=True)
                finally:
                    with self._lock:
                        self._refreshing = False
            threading.Thread(target=_bg, name="ma-available",
                             daemon=True).start()
        return bool(cached and cached[1])

    # ── players ─────────────────────────────────────────────────────────
    def _ma_entity_ids(self) -> list | None:
        """The integration's media_player entities through the template
        API (TEMPLATE_PLAYERS); None when the template path fails (then the
        caller falls back to the mass_player_type attribute)."""
        try:
            out = self._request("POST", "/api/template",
                                {"template": TEMPLATE_PLAYERS})
        except MaError:
            return None
        ids = parse_entity_list(out)
        if ids is None:
            return None
        return [i for i in ids if i.startswith("media_player.")]

    def players(self) -> list:
        """[{entity_id, name, state, media_title, media_artist}] for MA's
        media players (raises MaError on HA failures)."""
        ids = self._ma_entity_ids()
        rows = self._request("GET", "/api/states")
        if not isinstance(rows, list):
            raise MaError("Home Assistant returned an error")
        out = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            eid = str(row.get("entity_id") or "")
            if not eid.startswith("media_player."):
                continue
            attrs = row.get("attributes") or {}
            if ids is not None:
                if eid not in ids:
                    continue
            elif "mass_player_type" not in attrs:
                continue
            out.append(_player_item(row))
        return out

    def find_player(self, name: str) -> dict | None:
        for p in self.players():
            if same_name(p["name"], name):
                return p
        return None

    def state(self, entity_id: str) -> dict | None:
        row = self._request("GET", f"/api/states/{entity_id}")
        return _player_item(row) if isinstance(row, dict) else None

    def status(self) -> dict:
        """GET /api/music-assistant/status body (never raises)."""
        if not self.configured:
            return {"configured": False, "available": False, "players": []}
        ok = self.available(force=True)
        players = []
        if ok:
            try:
                players = [{"entity_id": p["entity_id"], "name": p["name"],
                            "state": p["state"]} for p in self.players()]
            except MaError:
                players = []
        return {"configured": True, "available": ok, "players": players}

    # ── actions ─────────────────────────────────────────────────────────
    def call(self, domain: str, service: str, data: dict,
             return_response: bool = False):
        if not re.fullmatch(r"[a-z_]+", domain + service):
            raise MaError("bad service name")
        path = f"/api/services/{domain}/{service}"
        if return_response:
            path += "?return_response"
        return self._request("POST", path, data)

    def play_media(self, entity_id: str, media_id: str, media_type: str):
        """The exact contract body (docs/MUSIC_ASSISTANT.md MA1)."""
        return self.call("music_assistant", "play_media", {
            "entity_id": entity_id, "media_id": media_id,
            "media_type": media_type, "enqueue": "replace"})

    def config_entry_id(self, entity_id: str = "") -> str:
        """The MA config entry: GET /api/config/config_entries/entry?
        domain=music_assistant (a `loaded` entry first); fallback the
        config_entry_id(<entity>) template. Raises MaError when neither
        names one."""
        try:
            rows = self._request(
                "GET", "/api/config/config_entries/entry"
                       "?domain=music_assistant")
        except MaError:
            rows = None
        if isinstance(rows, list):
            entries = [r for r in rows if isinstance(r, dict)
                       and r.get("entry_id")
                       and r.get("domain", "music_assistant")
                       == "music_assistant"]
            entries.sort(key=lambda r: r.get("state") != "loaded")
            if entries:
                return str(entries[0]["entry_id"])
        if entity_id and re.fullmatch(r"media_player\.[a-z0-9_]+",
                                      entity_id):
            try:
                entry = self._request("POST", "/api/template", {
                    "template": "{{ config_entry_id('%s') }}" % entity_id})
            except MaError:
                entry = ""
            entry = str(entry or "").strip()
            if entry and entry != "None":
                return entry
        raise MaError("Music Assistant search is unavailable")

    def search(self, entity_id: str, query: str, kind: str,
               limit: int = 3) -> list:
        """Fallback search through music_assistant.search. Returns compact
        rows {kind, uri, title, artists}; `uri` is MA's own (it carries
        the provider instance, `tidal--<id>://track/<n>`) and is played
        verbatim."""
        entry = self.config_entry_id(entity_id)
        out = self.call("music_assistant", "search", {
            "config_entry_id": entry, "name": query,
            "media_type": [kind], "limit": int(limit)}, return_response=True)
        resp = (out or {}).get("service_response") if isinstance(out, dict) \
            else None
        items = (resp or {}).get(kind + "s") if isinstance(resp, dict) else None
        rows = []
        for it in items or []:
            if not isinstance(it, dict) or not it.get("uri"):
                continue
            artists = ", ".join(str(a.get("name") or "")
                                for a in (it.get("artists") or [])
                                if isinstance(a, dict) and a.get("name"))
            rows.append({"kind": kind, "uri": str(it["uri"]),
                         "title": str(it.get("name") or ""),
                         "artists": artists})
        return rows

    # ── registered players (per client) ────────────────────────────────
    def _load(self) -> dict:
        if self.store is not None:
            data = self.store.get_json(STORE_KEY, {})
            return dict(data) if isinstance(data, dict) else {}
        return dict(self._mem)

    def _save(self, data: dict) -> None:
        if self.store is not None:
            self.store.set_json(STORE_KEY, data)
        else:
            self._mem = dict(data)

    def note_registration(self, client_id: str, music_player, name: str = "",
                          kind: str = "") -> None:
        """Every client registration passes through here: a valid
        `music_player` is remembered (name per client id, persisted); a
        registration WITHOUT one forgets the client (player switched off).
        A DELETE/offline client keeps its memory on purpose."""
        cid = str(client_id or "")
        mp = clean_music_player(music_player)
        with self._lock:
            data = self._load()
            if mp is None:
                if cid not in data:
                    return
                data.pop(cid, None)
            else:
                data[cid] = {"player": mp["name"], "player_kind": mp["kind"],
                             "name": str(name or cid)[:100],
                             "kind": str(kind or "")[:16]}
            self._save(data)

    def remembered(self) -> dict:
        with self._lock:
            return self._load()

    def source_has_player(self, source: str) -> bool:
        """Did the client a turn's `source` names (client_id or kind)
        register a Music Assistant player? (MA1 music_default hint.)"""
        src = str(source or "").strip().lower()
        if not src or not self.configured:
            return False
        return any(cid.lower() == src or str(m.get("kind") or "") == src
                   for cid, m in self.remembered().items())

    def has_clients(self) -> bool:
        return bool(self.configured and self.remembered())

    def offerable(self) -> bool:
        """tidal_play may be offered for MA alone (no TIDAL credentials):
        a registered player client exists and MA was last seen available."""
        return self.has_clients() and self.available_cached()

    # ── tool flows ──────────────────────────────────────────────────────
    def play_tidal(self, tidal_hub, args: dict, target: dict,
                   row_line, payload_for, note: str = "") -> dict:
        """tidal_play for a client that registered an MA player.
        `row_line`/`payload_for` are tidal_tools' own formatters, so the
        lines match the hand-off path. `note` (round MA1c) rides after the
        player name in the result line — a redirected spotify_* call says
        " (TIDAL via Music Assistant)" there."""
        player_name = target["player"]
        query = str(args.get("query_or_id") or "")
        kind = str(args.get("kind") or "").strip().lower().rstrip("s")
        if not self.available():
            return self._fail_line(tidal_hub, query, kind, LINE_NOT_INSTALLED,
                                   row_line, payload_for)
        try:
            player = self.find_player(player_name)
        except MaError as e:
            return {"playing": False, "player_online": False,
                    "line": f"Music Assistant is unreachable ({e})."}
        if player is None:
            return {"playing": False, "player_online": False,
                    "line": LINE_NO_PLAYER}
        if player["state"] == UNAVAILABLE:
            # HA answers play_media on an unavailable player with 200 []
            # and nothing plays (real capture) — never send, never claim
            return {"playing": False, "player_online": False,
                    "device": player["name"], "player": player["entity_id"],
                    "via": "music_assistant",
                    "line": line_offline(player["name"])}
        row, media_id, source = None, "", "tidal"
        try:
            row = tidal_hub.resolve_play(query, kind)
            media_id = media_id_for(row["kind"], row["id"])
        except Exception as e:  # noqa: BLE001 — classified below
            if type(e).__name__ not in ("TidalNotConfigured", "TidalUpstream",
                                        "TidalQuota", "TidalNotConnected"):
                raise          # "TIDAL found nothing" etc. stay as before
            source = "ma_search"
            try:
                hits = self.search(player["entity_id"], query,
                                   kind or "track")
            except MaError as me:
                return {"playing": False, "player_online": True,
                        "line": f"TIDAL search is unavailable and Music "
                                f"Assistant search failed ({me})."}
            if not hits:
                return {"playing": False, "player_online": True,
                        "line": f"Music Assistant found nothing for "
                                f"“{query}”."}
            hit = hits[0]
            row = {"kind": hit["kind"], "id": "", "url": "",
                   "title": hit["title"], "artists": hit["artists"]}
            media_id = hit["uri"]
        before = player
        try:
            self.play_media(player["entity_id"], media_id, row["kind"])
        except MaError as e:
            return {"playing": False, "player_online": True,
                    **_safe_payload(row, payload_for),
                    "line": f"Music Assistant did not start "
                            f"{row_line(row)} ({e})."}
        self.sleep(self.settle_s)
        try:
            after = self.state(player["entity_id"])
        except MaError:
            after = None
        line = row_line(row)
        confirmed = bool(after) and confirms(row, after, before)
        out = {"playing": confirmed, "player_online": True,
               **_safe_payload(row, payload_for), "media_id": media_id,
               "device": player["name"], "player": player["entity_id"],
               "via": "music_assistant", "search": source}
        if row.get("url"):
            out["link"] = row["url"]
        alts = [x for x in (row.get("alternatives") or []) if x]
        alt_note = (" Other TIDAL matches: "
                    + ", ".join(f"“{x}”" for x in alts)
                    + " — say which one you meant if it wasn't this."
                    if alts else "")
        if confirmed:
            out["line"] = (f"Playing {line} on {player['name']}{note}."
                           + alt_note)
        else:
            out["line"] = (f"{LINE_UNCONFIRMED} ({line} on "
                           f"{player['name']}{note}).") + alt_note
        return out

    def _fail_line(self, tidal_hub, query, kind, why, row_line,
                   payload_for) -> dict:
        try:
            row = tidal_hub.resolve_play(query, kind)
        except Exception:  # noqa: BLE001 — the reason line is what matters
            return {"playing": False, "player_online": False, "line": why}
        return {"playing": False, "player_online": False,
                **_safe_payload(row, payload_for), "link": row.get("url", ""),
                "line": f"{why} {row_line(row)} — offer this link to the "
                        f"user (do not read it aloud)."}

    def _resolve_named(self, device: str, device_words=None) -> str | None:
        """client_id of the remembered MA client the owner NAMED (online
        or not), or None."""
        words_of = device_words or _default_words
        words = words_of(device)
        if not words:
            return None
        for cid, mem in self.remembered().items():
            hay = _haystack(cid, mem or {}, str((mem or {}).get("player")
                                                or ""))
            if any(w in hay for w in words):
                return cid
        return None

    def control_for_source(self, action: str, value, ctx,
                           device: str = "", device_words=None,
                           named_cid: str | None = None) -> str | None:
        """spotify_control hook. Target: the device the owner NAMED
        (`device`, round MA1b — 'pause the music on the Show' from the PC),
        else the turn's own client. When that client registered an MA
        player that is playing/paused, act on THAT player through HA's
        media_player transport and return a verified line; a NAMED player
        that is unavailable gets the plain offline line (nothing sent).
        Otherwise None (Spotify handles it exactly as before).
        `named_cid` (round MA1c): the caller already resolved the named
        device to this remembered client — skip the word match; a NAMED
        player with nothing to act on gets a plain line, never Spotify
        (Spotify would act on whatever it plays elsewhere)."""
        turn = ctx if isinstance(ctx, dict) else {}
        if not self.configured:
            return None
        mem = self.remembered()
        if not mem:
            return None
        named = bool(str(device or "").strip()) or bool(named_cid)
        cid = None
        if named_cid:
            cid = named_cid if named_cid in mem else None
        elif named:
            cid = self._resolve_named(device, device_words)
            if cid is None:
                # a named non-MA device (the PC, a Spotify speaker):
                # Spotify, never the asking client's MA player
                return None
        else:
            source = str(turn.get("source") or "").strip().lower()
            if not source:
                return None
            channel = turn.get("clients")
            online = {}
            fn = getattr(channel, "online_clients", None)
            if fn is not None:
                try:
                    online = {str(c.get("client_id") or ""): c
                              for c in (fn() or [])}
                except Exception:  # noqa: BLE001
                    online = {}
            cid = next((c for c in mem if c.lower() == source
                        and c in online), None)
            if cid is None:
                cid = next((c for c in mem if c in online and str(
                    online[c].get("kind") or "").lower() == source), None)
        if cid is None or not self.available():
            return None
        try:
            player = self.find_player(mem[cid]["player"])
        except MaError:
            return None
        if player is None:
            return None
        state = player["state"]
        if state == UNAVAILABLE:
            # an implicit (asking-client) target that is offline is not
            # playing anything through MA → Spotify as before; a NAMED one
            # gets the plain line, never a claim
            return line_offline(player["name"]) if named else None
        svc, data = None, {}
        if action == "pause" and state == "playing":
            svc = "media_pause"
        elif action == "resume" and state == "paused":
            svc = "media_play"
        elif action == "next" and state in ("playing", "paused"):
            svc = "media_next_track"
        elif action == "prev" and state in ("playing", "paused"):
            svc = "media_previous_track"
        elif action == "volume" and (named_cid
                                     or state in ("playing", "paused")):
            try:
                pct = max(0.0, min(100.0, float(value)))
            except (TypeError, ValueError):
                return None
            svc, data = "volume_set", {"volume_level": round(pct / 100.0, 3)}
        if svc is None:
            if named_cid:
                if action in ("seek", "shuffle"):
                    return (f"{action.capitalize()} isn't available for "
                            f"{player['name']} (Music Assistant).")
                return (f"Nothing to {action} on {player['name']} right now "
                        f"(Music Assistant player is {state}).")
            return None
        name = player["name"]
        try:
            self.call("media_player", svc,
                      {"entity_id": player["entity_id"], **data})
        except MaError as e:
            return f"Music Assistant did not take that on {name} ({e})."
        self.sleep(self.control_settle_s)
        try:
            after = self.state(player["entity_id"]) or {}
        except MaError:
            after = {}
        st = after.get("state")
        if svc == "media_pause":
            return (f"Paused {name}." if st == "paused" else
                    f"{LINE_UNCONFIRMED} (pause on {name}).")
        if svc == "media_play":
            return (f"{name} is playing again." if st == "playing" else
                    f"{LINE_UNCONFIRMED} (resume on {name}).")
        if svc in ("media_next_track", "media_previous_track"):
            word = "next" if svc == "media_next_track" else "previous"
            moved = (after.get("media_title")
                     and after.get("media_title") != player["media_title"])
            if moved:
                return f"Skipped to the {word} track on {name}: " \
                       f"“{after['media_title']}”."
            return f"{LINE_UNCONFIRMED} ({word} track on {name})."
        return f"Volume on {name} set to {round(float(value))}%."


def _player_item(row: dict) -> dict:
    attrs = row.get("attributes") or {}
    return {"entity_id": str(row.get("entity_id") or ""),
            # real friendly_names can carry a trailing space
            "name": (str(attrs.get("friendly_name") or "").strip()
                     or str(row.get("entity_id") or "")),
            "state": str(row.get("state") or "unknown"),
            "media_title": str(attrs.get("media_title") or ""),
            "media_artist": str(attrs.get("media_artist") or ""),
            "media_album_name": str(attrs.get("media_album_name") or "")}


def _safe_payload(row: dict, payload_for) -> dict:
    try:
        return payload_for(row)
    except Exception:  # noqa: BLE001 — MA search rows have no TIDAL id/url
        return {"kind": row.get("kind", ""), "title": row.get("title", ""),
                "artist": row.get("artists") or ""}


def confirms(row: dict, after: dict, before: dict | None = None) -> bool:
    """Is the player now playing what was asked? state must be `playing`;
    a track matches by title, an album by album name (or its artist), an
    artist by media_artist; a playlist (no single title to check) counts
    when playback started or the track changed."""
    if after.get("state") != "playing":
        return False
    kind = row.get("kind")
    title = row.get("title") or ""
    if kind == "track":
        return _title_match(title, after.get("media_title"))
    if kind == "album":
        return (_title_match(title, after.get("media_album_name"))
                or _title_match(row.get("artists"), after.get("media_artist")))
    if kind == "artist":
        return _title_match(title, after.get("media_artist"))
    before = before or {}
    return (before.get("state") != "playing"
            or before.get("media_title") != after.get("media_title"))


# ── named-device matching for the spotify_* redirect (round MA1c) ───────
# Only literal words count here (no 'phone'/'speaker' -> android expansion
# like tidal_tools._device_words): a real Spotify device such as "Living
# Room Echo" or "my phone" must never be mistaken for the Show.
_NAME_STOP = frozenset({"my", "the", "own", "on", "device", "player", "use",
                        "play", "put", "it", "to", "in", "a", "an", "her",
                        "his", "our", "this", "that", "there", "please"})
_NAME_ALIAS = {"show": ("show", "echo"), "echo": ("echo", "show")}


def device_tokens(text) -> list:
    """The significant words of a named device ('the Show' -> ['show'])."""
    return [t for t in re.findall(r"[a-z0-9]+", str(text or "").lower())
            if t not in _NAME_STOP]


def _client_hay(cid: str, mem: dict) -> str:
    return " ".join([cid, str(mem.get("name") or ""),
                     str(mem.get("player") or "")]).lower()


def named_client(remembered: dict, device, loose: bool = False):
    """client_id of the remembered Music Assistant client a device phrase
    names, or None. Strict (default): EVERY significant word appears in
    the client's id / name / MA player name ('the Show', 'Echo Show',
    'Riko Show'). Loose (only after Spotify said no device has that name):
    ANY word, with show<->echo aliasing ('the kitchen show')."""
    toks = device_tokens(device)
    if not toks:
        return None
    for cid, mem in (remembered or {}).items():
        mem = mem or {}
        if not mem.get("player"):
            continue
        hay = _client_hay(cid, mem)
        if strict_words_match(hay, toks) if not loose else any(
                a in hay for t in toks for a in _NAME_ALIAS.get(t, (t,))):
            return cid
    return None


def strict_words_match(hay: str, toks) -> bool:
    hay = str(hay or "").lower()
    return bool(toks) and all(t in hay for t in toks)


# ── target choice (round T3 order over local + MA clients) ──────────────
def _haystack(cid: str, rec: dict, player: str = "") -> str:
    return " ".join([cid, str(rec.get("name") or ""),
                     str(rec.get("kind") or ""), player]).lower()


def _default_words(text) -> tuple:
    return tuple(re.findall(r"[a-z0-9]+", str(text or "").lower()))


def pick_target(specs: list, records: dict, remembered: dict,
                source: str = "", device: str = "",
                device_words=None) -> dict | None:
    """The target order (round MA1b) — the device the owner NAMED, then
    the turn's own client, then the most recently active, then the first —
    over ONLINE tidal_play_local clients and
    clients that registered a Music Assistant player (remembered ones too
    for a NAMED device: the Show's player still plays while its app is
    offline). Returns {client_id, spec, player, online, reason} or None.
    `player` is the registered MA player name ('' = hand-off client)."""
    words_of = device_words or _default_words
    cands: list[dict] = []
    seen: dict[str, dict] = {}
    for s in specs:
        cid = str(getattr(s, "client_id", "") or "")
        if cid in seen:
            continue
        c = {"client_id": cid, "spec": s, "player": "", "online": True,
             "rec": records.get(cid, {})}
        seen[cid] = c
        cands.append(c)
    for cid, mem in (remembered or {}).items():
        player = str((mem or {}).get("player") or "")
        if not player:
            continue
        if cid in seen:
            seen[cid]["player"] = player
            continue
        online = cid in records
        rec = records.get(cid) or {"name": mem.get("name", ""),
                                   "kind": mem.get("kind", "")}
        c = {"client_id": cid, "spec": None, "player": player,
             "online": online, "rec": rec}
        seen[cid] = c
        cands.append(c)
    live = [c for c in cands if c["online"]]

    def hay(c):
        return _haystack(c["client_id"], c["rec"], c["player"])

    def done(c, reason):
        return {k: c[k] for k in ("client_id", "spec", "player", "online")} \
            | {"reason": reason}

    # an explicitly named device outranks the asking client (owner: "play
    # it on the Show" said at the PC plays on the Show)
    words = words_of(device)
    if words:
        for pool in (live, [c for c in cands if not c["online"]]):
            for c in pool:
                if any(w in hay(c) for w in words):
                    return done(c, "named")
    source = str(source or "").strip().lower()
    if source:
        for c in live:
            if c["client_id"].lower() == source:
                return done(c, "turn")
        words = words_of(source)
        for c in live:
            if words and any(w in hay(c) for w in words):
                return done(c, "turn")
    if not live:
        return None

    def recency(c):
        try:
            return float(c["rec"].get("seconds_since_seen", 1e18))
        except (TypeError, ValueError, AttributeError):
            return 1e18
    return done(min(live, key=recency), "recent" if records else "first")
