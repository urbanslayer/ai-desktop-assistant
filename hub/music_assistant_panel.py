"""Round MA3 (docs/MUSIC_ASSISTANT.md "MA3 hub", docs/API.md "Music
Assistant panel"): the Show's Playlists page and output picker.

* favourite playlists (`music_assistant.get_library {favorite: true}`)
  as a cached list with short opaque ids, plus a cover proxy;
* play a listed playlist on the asking client's remembered MA player,
  shuffle set before play and verified after;
* the MA players with now-playing + an art proxy, and which player is
  `active` for the asking client (the last one it started or moved a
  queue to);
* `music_assistant.transfer_queue` and transport/mode/volume control on
  MA players only.

Security (skill rule for every token-holding proxy) — the same allowlist
guards data AND proxy routes:

* a playlist cover is served only for an id in the CURRENT cached list;
  a player's art only for an entity in MA's current player list;
* the HA token travels only to RIKO_HA_URL's origin, with RELATIVE
  `/api/...` paths built here (never a path or URL taken whole from
  upstream data with a host in it);
* the TIDAL CDN (`https://resources.tidal.com/`) is fetched WITHOUT any
  token (a fresh `requests.Session` with `trust_env=False`, so not even a
  .netrc credential rides along); every other absolute host is refused,
  except MA's own advertised origin for player art (also tokenless);
* redirects are never followed, answers are capped at 2 MB and must be a
  raster `image/*` type (no SVG: it would be served from the hub origin).
"""
from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from urllib.parse import urlsplit

import requests

try:
    from . import music_assistant as mam
except ImportError:  # flat layout inside the hub image
    import music_assistant as mam  # type: ignore[no-redef]

log = logging.getLogger("riko.hub.music_assistant_panel")

TIDAL_CDN = "https://resources.tidal.com"
PLAYLIST_TTL_S = 120.0          # contract: list cached about 2 min
FAVORITES_LIMIT = 50            # verified live: 7 favourites
LIBRARY_LIMIT = 100             # verified live: 27 playlists in total
IMAGE_TTL_S = 600.0             # covers: short cache
ART_TTL_S = 60.0                # player art changes with the track
IMAGE_CACHE_MAX = 64
MAX_IMAGE_BYTES = 2 * 1024 * 1024
IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")
FETCH_TIMEOUT_S = 8.0
ACTIVE_KEY = "music_assistant_active"
ACTIVE_MAX = 32
CDN_SMALL = 320                 # ask the CDN for 320x320 instead of 1080

_LIB_ID_RE = re.compile(r"^library://playlist/(\d{1,12})$")
PLAYLIST_ID_RE = re.compile(r"^(?:\d{1,12}|h[0-9a-f]{10})$")
ENTITY_RE = re.compile(r"^media_player\.[a-z0-9_]{1,100}$")
CLIENT_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")
_SIZE_RE = re.compile(r"/(\d{3,4})x(\d{3,4})\.jpg$")

ACTIONS = ("play", "pause", "toggle", "next", "previous", "shuffle",
           "repeat", "volume")
_SERVICES = {"play": "media_play", "pause": "media_pause",
             "toggle": "media_play_pause", "next": "media_next_track",
             "previous": "media_previous_track", "shuffle": "shuffle_set",
             "repeat": "repeat_set", "volume": "volume_set"}
_REPEAT_NEXT = {"off": "all", "all": "one", "one": "off"}


class PanelError(Exception):
    """(HTTP status, one plain line) — never a URL or the token."""

    def __init__(self, status: int, line: str):
        super().__init__(line)
        self.status = status
        self.line = line


def playlist_id_for(uri: str) -> str:
    """'library://playlist/13' → '13'; any other uri → 'h' + 10 hex."""
    m = _LIB_ID_RE.match(uri)
    if m:
        return m.group(1)
    return "h" + hashlib.sha1(uri.encode()).hexdigest()[:10]


def smaller_cdn_url(url: str) -> str:
    """`…/1080x1080.jpg` → `…/320x320.jpg` (TIDAL serves square variants
    160/320/480/640/750/1080); anything else unchanged."""
    m = _SIZE_RE.search(url)
    if not m or m.group(1) != m.group(2) or int(m.group(1)) <= CDN_SMALL:
        return url
    return url[:m.start()] + f"/{CDN_SMALL}x{CDN_SMALL}.jpg"


def safe_relative(path) -> str | None:
    """A RELATIVE HA path (`/api/...`) safe to append to RIKO_HA_URL."""
    if not isinstance(path, str) or not path.startswith("/api/"):
        return None
    if len(path) > 2048 or "\\" in path or ".." in path or "@" in path \
            or any(ord(c) < 33 for c in path):
        return None
    return path


def same_origin(url, origin: str) -> bool:
    """`url` is an absolute http(s) URL on exactly `origin` (scheme +
    host + port, no userinfo)."""
    if not isinstance(url, str) or not origin or len(url) > 2048:
        return False
    try:
        u, o = urlsplit(url), urlsplit(origin)
        if u.username is not None or u.password is not None:
            return False
        return (u.scheme in ("http", "https") and u.scheme == o.scheme
                and (u.hostname or "") == (o.hostname or "")
                and u.port == o.port and bool(u.hostname)
                and u.path.startswith("/"))
    except ValueError:
        return False


def _num(v):
    """A finite non-negative float, or None (HA attrs may be junk)."""
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return round(f, 3) if f == f and 0 <= f < 1e7 else None


def _iso(v):
    """HA's media_position_updated_at as a string, or None."""
    return str(v)[:40] if isinstance(v, str) and v.strip() else None


def _volume(attrs: dict):
    v = attrs.get("volume_level")
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return max(0, min(100, round(float(v) * 100)))


class MaPanel:
    """The MA3 routes' logic over hub/music_assistant.py's HA client."""

    def __init__(self, ma: "mam.MusicAssistant", store=None,
                 cdn_origin: str = TIDAL_CDN, ma_origin: str = "",
                 now=time.monotonic):
        self.ma = ma
        self.store = store
        self.cdn_origin = cdn_origin.rstrip("/")
        # MA's own advertised origin (player art `entity_picture`
        # http://<host>:8095/imageproxy/…). Unknown → those URLs are never
        # fetched; entity_picture_local (relative, HA proxy) is used.
        self.ma_origin = ma_origin.rstrip("/")
        self.now = now
        self._lock = threading.Lock()
        self._lists: dict = {}        # favorite(bool) -> (t, [entries])
        self._images: dict = {}       # key -> (t, bytes, ctype)
        self._active_mem: dict = {}

    # ── outbound fetches ────────────────────────────────────────────────
    def _read_image(self, r) -> tuple | None:
        try:
            if 300 <= r.status_code < 400:
                # a redirect could leave the allowed host — never followed
                raise PanelError(502, "the image host answered a redirect")
            if r.status_code == 404:
                return None
            if not r.ok:
                raise PanelError(502, "the image host returned an error")
            ctype = str(r.headers.get("Content-Type") or "").split(";")[0]
            ctype = ctype.strip().lower()
            if ctype not in IMAGE_TYPES:
                raise PanelError(502, "the image host did not return an "
                                      "image")
            try:
                if int(r.headers.get("Content-Length") or 0) \
                        > MAX_IMAGE_BYTES:
                    raise PanelError(502, "the image is too large")
            except ValueError:
                pass
            chunks, total = [], 0
            for chunk in r.iter_content(64 * 1024):
                total += len(chunk)
                if total > MAX_IMAGE_BYTES:
                    raise PanelError(502, "the image is too large")
                chunks.append(chunk)
            return b"".join(chunks), ctype
        finally:
            r.close()

    def _get(self, url: str, headers: dict):
        s = requests.Session()
        s.trust_env = False       # no .netrc auth, no env proxies
        try:
            return s.get(url, headers=headers, timeout=FETCH_TIMEOUT_S,
                         stream=True, allow_redirects=False)
        except requests.RequestException as exc:
            log.info("MA3 image fetch failed: %s", exc.__class__.__name__)
            raise PanelError(502, "the image host is unreachable") from None
        finally:
            s.close()

    def _fetch_public(self, url: str) -> tuple | None:
        """A tokenless GET (TIDAL CDN / MA's own origin)."""
        return self._read_image(self._get(url, {"User-Agent": "riko-hub",
                                                "Accept": "image/*"}))

    def _fetch_ha(self, path: str) -> tuple | None:
        """A relative HA path, WITH the token, only to RIKO_HA_URL."""
        rel = safe_relative(path)
        if rel is None or not self.ma.configured:
            raise PanelError(404, "no image")
        return self._read_image(self._get(
            self.ma.base + rel,
            {"Authorization": f"Bearer {self.ma.token}",
             "Accept": "image/*"}))

    def _cached_image(self, key: str, ttl: float, fetch) -> tuple:
        now = self.now()
        with self._lock:
            hit = self._images.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1], hit[2]
        got = fetch()
        if got is None:
            raise PanelError(404, "no image")
        with self._lock:
            if len(self._images) >= IMAGE_CACHE_MAX:
                oldest = min(self._images, key=lambda k: self._images[k][0])
                self._images.pop(oldest, None)
            self._images[key] = (now, got[0], got[1])
        return got

    # ── image allowlists ────────────────────────────────────────────────
    def cover_source(self, image) -> tuple | None:
        """('cdn', url) for the TIDAL CDN, ('ha', path) for a relative HA
        path, else None (never fetched)."""
        rel = safe_relative(image)
        if rel is not None:
            return "ha", rel
        if same_origin(image, self.cdn_origin):
            return "cdn", image
        return None

    def art_source(self, attrs: dict) -> tuple | None:
        """Player art: entity_picture_local (relative HA proxy) first,
        then a relative entity_picture, then an absolute entity_picture on
        MA's own advertised origin (tokenless). Anything else: None."""
        attrs = attrs or {}
        for key in ("entity_picture_local", "entity_picture"):
            rel = safe_relative(attrs.get(key))
            if rel is not None:
                return "ha", rel
        pic = attrs.get("entity_picture")
        if self.ma_origin and same_origin(pic, self.ma_origin):
            return "ma", pic
        return None

    # ── playlists ───────────────────────────────────────────────────────
    def _require_ma(self):
        if not self.ma.configured:
            raise PanelError(409, "Home Assistant is not configured on the "
                                  "hub")
        if not self.ma.available():
            raise PanelError(409, mam.LINE_NOT_INSTALLED)

    def _load(self, favorite: bool) -> list:
        self._require_ma()
        try:
            entry = self.ma.config_entry_id()
            body = {"config_entry_id": entry, "media_type": "playlist",
                    "limit": FAVORITES_LIMIT if favorite else LIBRARY_LIMIT}
            if favorite:
                body["favorite"] = True
            out = self.ma.call("music_assistant", "get_library", body,
                               return_response=True)
        except mam.MaError as e:
            raise PanelError(502, f"Music Assistant is unreachable ({e}).") \
                from None
        resp = out.get("service_response") if isinstance(out, dict) else None
        items = resp.get("items") if isinstance(resp, dict) else None
        rows, seen = [], set()
        for it in items or []:
            if not isinstance(it, dict):
                continue
            uri = str(it.get("uri") or "")
            if not uri or len(uri) > 300 or "://" not in uri:
                continue
            if favorite and it.get("favorite") is False:
                continue
            pid = playlist_id_for(uri)
            if pid in seen:
                continue
            seen.add(pid)
            image = it.get("image")
            rows.append({"id": pid, "uri": uri,
                         "name": str(it.get("name") or "").strip()[:200]
                         or uri,
                         "image": image if self.cover_source(image) else None})
        with self._lock:
            self._lists[favorite] = (self.now(), rows)
        return rows

    def _cached(self, favorite: bool) -> list | None:
        with self._lock:
            hit = self._lists.get(favorite)
        if hit and self.now() - hit[0] < PLAYLIST_TTL_S:
            return hit[1]
        return None

    def entries(self, favorite: bool = True, force: bool = False) -> list:
        rows = None if force else self._cached(favorite)
        return rows if rows is not None else self._load(favorite)

    def playlists(self, favorite: bool = True) -> dict:
        return {"playlists": [{"id": r["id"], "uri": r["uri"],
                               "name": r["name"],
                               "has_image": bool(r["image"])}
                              for r in self.entries(favorite)]}

    def playlist_image(self, pid: str) -> tuple:
        """(bytes, ctype) for a playlist in the CURRENT cached list."""
        if not PLAYLIST_ID_RE.match(str(pid or "")):
            raise PanelError(404, "unknown playlist")
        pools = [self._cached(True), self._cached(False)]
        if not any(p is not None for p in pools):
            pools = [self.entries(True)]
        row = next((r for pool in pools if pool for r in pool
                    if r["id"] == pid), None)
        if row is None or not row["image"]:
            raise PanelError(404, "unknown playlist" if row is None
                             else "no image")
        source = self.cover_source(row["image"])
        if source is None:
            raise PanelError(404, "no image")
        kind, src = source

        def fetch():
            if kind == "ha":
                return self._fetch_ha(src)
            small = smaller_cdn_url(src)
            got = self._fetch_public(small)
            if got is None and small != src:
                got = self._fetch_public(src)
            return got
        return self._cached_image(f"pl:{kind}:{src}", IMAGE_TTL_S, fetch)

    def find_entry(self, playlist_id: str = "", uri: str = "") -> dict:
        """A listed playlist (favourites, then the full library); a miss
        in fresh-from-cache lists refreshes them once. Anything not listed
        is refused (404)."""
        def look(rows):
            for r in rows or []:
                if (playlist_id and r["id"] == playlist_id) or \
                        (uri and r["uri"] == uri):
                    return r
            return None
        if playlist_id and not PLAYLIST_ID_RE.match(playlist_id):
            raise PanelError(404, "That playlist is not in your Music "
                                  "Assistant favourites or library.")
        stale = []
        for fav in (True, False):
            cached = self._cached(fav)
            rows = cached if cached is not None else self._load(fav)
            hit = look(rows)
            if hit:
                return hit
            if cached is not None:
                stale.append(fav)
        for fav in stale:          # served from cache: refresh once
            hit = look(self._load(fav))
            if hit:
                return hit
        raise PanelError(404, "That playlist is not in your Music Assistant "
                              "favourites or library.")

    # ── clients / players ───────────────────────────────────────────────
    def _active_map(self) -> dict:
        if self.store is not None:
            data = self.store.get_json(ACTIVE_KEY, {})
            return dict(data) if isinstance(data, dict) else {}
        return dict(self._active_mem)

    def _note_active(self, client_id: str, entity_id: str) -> None:
        if not client_id or not CLIENT_RE.match(client_id):
            return
        with self._lock:
            data = self._active_map()
            data[client_id] = {"entity_id": entity_id, "at": time.time()}
            if len(data) > ACTIVE_MAX:
                for cid in sorted(data, key=lambda c: data[c].get("at", 0)
                                  )[:len(data) - ACTIVE_MAX]:
                    data.pop(cid, None)
            if self.store is not None:
                self.store.set_json(ACTIVE_KEY, data)
            else:
                self._active_mem = data

    def active_for(self, client_id: str) -> str | None:
        rec = self._active_map().get(str(client_id or ""))
        return str(rec.get("entity_id")) if isinstance(rec, dict) \
            and rec.get("entity_id") else None

    def client_player_name(self, client_id: str) -> tuple:
        """(client_id, remembered MA player name) of the asking client; a
        missing client_id is allowed only when exactly one client
        registered an MA player."""
        mem = self.ma.remembered()
        cid = str(client_id or "").strip()
        if not cid:
            if len(mem) == 1:
                cid = next(iter(mem))
            else:
                raise PanelError(400, "client_id is required")
        rec = mem.get(cid)
        if not isinstance(rec, dict) or not rec.get("player"):
            raise PanelError(409, "This client has no Music Assistant player "
                                  "registered.")
        return cid, str(rec["player"])

    def _rows(self) -> list:
        self._require_ma()
        try:
            return self.ma.player_rows()
        except mam.MaError as e:
            raise PanelError(502, f"Music Assistant is unreachable ({e}).") \
                from None

    def player_public(self, row: dict) -> dict:
        attrs = row.get("attributes") or {}
        item = mam._player_item(row)
        return {"entity_id": item["entity_id"], "name": item["name"],
                "state": item["state"], "title": item["media_title"],
                "artist": item["media_artist"],
                "album": item["media_album_name"],
                "has_art": self.art_source(attrs) is not None,
                "shuffle": item["shuffle"], "repeat": item["repeat"],
                "volume": _volume(attrs),
                # Round DB1 (docs/DASHBOARD.md): lyrics timing for remote
                # players — HA's media_position is the position AT
                # media_position_updated_at (extrapolate while playing).
                "position_s": _num(attrs.get("media_position")),
                "position_updated_at": _iso(attrs.get("media_position_updated_at")),
                "duration_s": _num(attrs.get("media_duration"))}

    def players(self, client_id: str = "") -> dict:
        rows = self._rows()
        out = [self.player_public(r) for r in rows]
        ids = {p["entity_id"] for p in out}
        active = self.active_for(client_id) if client_id else None
        return {"players": out, "active": active if active in ids else None}

    def _row_for(self, rows: list, entity_id: str) -> dict:
        if not ENTITY_RE.match(str(entity_id or "")):
            raise PanelError(404, "not a Music Assistant player")
        row = next((r for r in rows if r.get("entity_id") == entity_id),
                   None)
        if row is None:
            raise PanelError(404, "not a Music Assistant player")
        return row

    def player_art(self, entity_id: str) -> tuple:
        row = self._row_for(self._rows(), entity_id)
        src = self.art_source(row.get("attributes") or {})
        if src is None:
            raise PanelError(404, "no art")
        kind, where = src
        fetch = (lambda: self._fetch_ha(where)) if kind == "ha" else \
            (lambda: self._fetch_public(where))
        return self._cached_image(f"art:{kind}:{where}", ART_TTL_S, fetch)

    # ── actions ─────────────────────────────────────────────────────────
    def _state(self, entity_id: str) -> dict:
        try:
            row = self.ma._request("GET", f"/api/states/{entity_id}")
        except mam.MaError:
            return {}
        return row if isinstance(row, dict) else {}

    def play(self, playlist_id: str = "", uri: str = "", shuffle=None,
             client_id: str = "") -> dict:
        playlist_id = str(playlist_id or "").strip()
        uri = str(uri or "").strip()
        if not playlist_id and not uri:
            raise PanelError(400, "playlist_id or uri is required")
        if shuffle is not None and not isinstance(shuffle, bool):
            raise PanelError(400, "shuffle must be true or false")
        cid, pname = self.client_player_name(client_id)
        entry = self.find_entry(playlist_id, uri)
        rows = self._rows()
        row = next((r for r in rows if mam.same_name(
            mam._player_item(r)["name"], pname)), None)
        if row is None:
            raise PanelError(409, mam.LINE_NO_PLAYER)
        before = mam._player_item(row)
        if before["state"] == mam.UNAVAILABLE:
            raise PanelError(409, mam.line_offline(before["name"]))
        eid, name = before["entity_id"], before["name"]
        shuffle_err = ""
        if shuffle is not None:
            try:
                self.ma.call("media_player", "shuffle_set",
                             {"entity_id": eid, "shuffle": shuffle})
            except mam.MaError as e:
                shuffle_err = str(e)
        what = f"your playlist “{entry['name']}”"
        try:
            self.ma.play_media(eid, entry["uri"], "playlist")
        except mam.MaError as e:
            raise PanelError(502, f"Music Assistant did not start {what} "
                                  f"({e}).") from None
        self._note_active(cid, eid)
        self.ma.sleep(self.ma.settle_s)
        after_row = self._state(eid)
        after = mam._player_item(after_row) if after_row else {}
        confirmed = bool(after) and mam.confirms(
            {"kind": "playlist", "title": entry["name"]}, after, before)
        if not confirmed and after.get("state") == "playing":
            # replaying the playlist that is already playing (same first
            # title): a restarted queue moves media_position_updated_at
            pos_b = (row.get("attributes") or {}).get(
                "media_position_updated_at")
            pos_a = (after_row.get("attributes") or {}).get(
                "media_position_updated_at")
            confirmed = bool(pos_a) and pos_a != pos_b
        extra, shuf = "", None
        if shuffle is not None:
            shuf = bool(after) and after.get("shuffle") is shuffle
            word = "shuffled" if shuffle else "in order"
            extra = f", {word}" if shuf else \
                f" ({'shuffle' if shuffle else 'in order'} not confirmed)"
            if shuffle_err:
                log.info("MA3 shuffle_set failed: %s", shuffle_err)
        line = (f"Playing {what} on {name}{extra}." if confirmed else
                f"{mam.LINE_UNCONFIRMED} ({what} on {name}{extra}).")
        return {"ok": confirmed, "playing": confirmed, "line": line,
                "entity_id": eid, "player": name,
                "playlist_id": entry["id"], "uri": entry["uri"],
                "shuffle": shuf}

    def transfer(self, to_entity_id: str, from_entity_id: str = "",
                 client_id: str = "") -> dict:
        rows = self._rows()
        target = mam._player_item(self._row_for(rows, to_entity_id))
        if target["state"] == mam.UNAVAILABLE:
            raise PanelError(409, f"{target['name']} is offline in Music "
                                  f"Assistant right now.")
        items = {r["entity_id"]: mam._player_item(r) for r in rows}
        cid = str(client_id or "").strip()
        if cid and not CLIENT_RE.match(cid):
            raise PanelError(400, "bad client_id")
        if from_entity_id:
            source = mam._player_item(self._row_for(rows, from_entity_id))
        else:
            source = self._default_source(items, cid, target["entity_id"])
        if source is None:
            raise PanelError(409, "Nothing is playing in Music Assistant to "
                                  "move.")
        if source["entity_id"] == target["entity_id"]:
            on = target["state"] == "playing"
            return {"ok": on, "line": f"The music is already on "
                                      f"{target['name']}.",
                    "entity_id": target["entity_id"],
                    "from_entity_id": source["entity_id"]}
        try:
            self.ma.call("music_assistant", "transfer_queue",
                         {"entity_id": target["entity_id"],
                          "source_player": source["entity_id"]})
        except mam.MaError as e:
            raise PanelError(502, f"Music Assistant did not move the music "
                                  f"to {target['name']} ({e}).") from None
        self._note_active(cid, target["entity_id"])
        self.ma.sleep(self.ma.settle_s)
        after = self._state(target["entity_id"])
        ok = after.get("state") == "playing"
        line = (f"Moved the music from {source['name']} to "
                f"{target['name']}." if ok else
                f"{mam.LINE_UNCONFIRMED} (moved to {target['name']}).")
        return {"ok": ok, "line": line, "entity_id": target["entity_id"],
                "from_entity_id": source["entity_id"]}

    def _default_source(self, items: dict, cid: str, target: str):
        """The asking client's player (the one it last started/moved a
        queue to, then its own registered player) when it is playing or
        paused; else the first MA player that is playing."""
        busy = ("playing", "paused")
        if cid:
            act = self.active_for(cid)
            if act in items and items[act]["state"] in busy \
                    and act != target:
                return items[act]
            rec = self.ma.remembered().get(cid) or {}
            for it in items.values():
                if rec.get("player") and mam.same_name(it["name"],
                                                       rec["player"]) \
                        and it["state"] in busy and it["entity_id"] != target:
                    return it
        for it in items.values():
            if it["state"] == "playing" and it["entity_id"] != target:
                return it
        return None

    def control(self, entity_id: str, action: str, value=None) -> dict:
        action = str(action or "").strip().lower()
        if action not in ACTIONS:
            raise PanelError(400, "action must be one of " + ", ".join(
                ACTIONS))
        row = self._row_for(self._rows(), entity_id)
        before = mam._player_item(row)
        name = before["name"]
        if before["state"] == mam.UNAVAILABLE:
            raise PanelError(409, f"{name} is offline in Music Assistant "
                                  f"right now.")
        data: dict = {}
        if action == "volume":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise PanelError(400, "volume needs a value 0-100")
            if not 0 <= float(value) <= 100:
                raise PanelError(400, "volume needs a value 0-100")
            data = {"volume_level": round(float(value) / 100.0, 3)}
        elif action == "shuffle":
            # a bare shuffle button toggles; true/false sets
            on = (not before["shuffle"]) if value is None \
                else mam.bool_value(value)
            data = {"shuffle": on}
        elif action == "repeat":
            mode = _REPEAT_NEXT.get(before["repeat"] or "off", "all") \
                if value is None else mam.repeat_mode(value)
            if not mode:
                raise PanelError(400, "repeat takes off, all or one")
            data = {"repeat": mode}
        try:
            self.ma.call("media_player", _SERVICES[action],
                         {"entity_id": entity_id, **data})
        except mam.MaError as e:
            raise PanelError(502, f"Music Assistant did not take that on "
                                  f"{name} ({e}).") from None
        self.ma.sleep(self.ma.control_settle_s)
        after_row = self._state(entity_id)
        after = mam._player_item(after_row) if after_row else {}
        ok, line = _verify(action, data, before, after, name, value,
                           (after_row or {}).get("attributes"))
        return {"ok": ok, "line": line,
                "player": self.player_public(after_row) if after_row
                else None}


def _verify(action, data, before, after, name, value,
            after_attrs=None) -> tuple:
    st = after.get("state")
    unconf = f"{mam.LINE_UNCONFIRMED} ({action} on {name})."
    if action == "play":
        return (True, f"{name} is playing.") if st == "playing" \
            else (False, unconf)
    if action == "pause":
        return (True, f"Paused {name}.") if st == "paused" \
            else (False, unconf)
    if action == "toggle":
        if st in ("playing", "paused") and st != before["state"]:
            return True, (f"{name} is playing." if st == "playing"
                          else f"Paused {name}.")
        return False, unconf
    if action in ("next", "previous"):
        title = after.get("media_title")
        if title and title != before["media_title"]:
            return True, f"Skipped to the {action} track on {name}: “{title}”."
        return False, unconf
    if action == "shuffle":
        on = data["shuffle"]
        if after.get("shuffle") is on:
            return True, f"Shuffle is {'on' if on else 'off'} on {name}."
        return False, unconf
    if action == "repeat":
        mode = data["repeat"]
        if after.get("repeat") == mode:
            return True, (f"Repeat is off on {name}." if mode == "off" else
                          f"Repeat {'this track' if mode == 'one' else 'all'}"
                          f" is on for {name}.")
        return False, unconf
    pct = round(float(value))
    if _volume(after_attrs or {}) == pct:
        return True, f"Volume on {name} set to {pct}%."
    return False, unconf
