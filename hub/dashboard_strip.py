"""Round DB1 (docs/DASHBOARD.md): the dashboard info strip's hub side.

* Owner settings for the strip (`GET/PUT /api/dashboard/strip`): RSS/Atom
  feed URLs, headlines per feed, refresh interval, lyrics on/off.
* Headlines (`GET /api/dashboard/headlines`): every configured feed is
  fetched through the same SSRF guard as the fetch_page tool (public hosts
  only unless RIKO_ALLOW_PRIVATE_FETCH, re-checked on every redirect hop),
  capped at 1 MB and 10 s, parsed with the stdlib XML parser after a
  DOCTYPE/ENTITY refusal (defusedxml is not a dependency; without a DTD
  expat cannot expand any custom entity), titles HTML-stripped and capped
  at 200 characters. A failing feed keeps its last good items and logs
  once per distinct error.
* Lyrics (`GET /api/dashboard/lyrics`): lrclib.net `/api/get`, then
  `/api/search` as the fallback, synced lines only; results cached in the
  hub store per normalised track (hits 30 days, misses 1 day). The only
  header sent to lrclib is a descriptive User-Agent — never the hub key or
  the HA token.

Pure stdlib + requests; the HTTP getter, the SSRF guard and the clock are
injectable so the tests run against fakes with no network.
"""
from __future__ import annotations

import hashlib
import html
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import requests

try:
    from .tools import web as _web
except ImportError:  # standalone (Docker: /app)
    from tools import web as _web  # type: ignore[no-redef]

log = logging.getLogger("riko.hub.strip")

# ── settings ────────────────────────────────────────────────────────────────
STRIP_DEFAULTS = {
    "feeds": [],            # RSS/Atom URLs (http/https)
    "per_feed": 5,          # headlines taken from each feed
    "refresh_minutes": 15,  # how often the hub re-reads the feeds
    "lyrics": True,         # synced lyrics while music plays
}
MAX_FEEDS = 20
MAX_FEED_URL = 500
PER_FEED_RANGE = (1, 20)
REFRESH_RANGE = (5, 1440)

# ── feed limits ─────────────────────────────────────────────────────────────
FEED_TIMEOUT = 10.0
FEED_MAX_BYTES = 1024 * 1024
FEED_MAX_REDIRECTS = 5
TITLE_MAX = 200
SOURCE_MAX = 60
FEED_USER_AGENT = "riko-hub/1 (dashboard headlines; +https://example.com/riko)"

# ── lyrics ──────────────────────────────────────────────────────────────────
LRCLIB_URL = "https://lrclib.net"
LRCLIB_TIMEOUT = 10.0
LYRICS_USER_AGENT = "riko-hub/1 (Riko companion dashboard lyrics; https://example.com/riko)"
HIT_TTL_S = 30 * 86400
MISS_TTL_S = 86400
LYRICS_CACHE_PREFIX = "lyrics_cache:"
LYRICS_INDEX_KEY = "lyrics_cache_index"
LYRICS_CACHE_MAX = 500
MAX_LYRIC_LINES = 400
MAX_LYRIC_CHARS = 200


class StripError(ValueError):
    """Bad owner settings (the PUT answers 400 with the message)."""


class FeedError(RuntimeError):
    pass


# ── settings validation ─────────────────────────────────────────────────────
def valid_feed_url(url: str) -> bool:
    parts = urlparse(url)
    return parts.scheme in ("http", "https") and bool(parts.hostname)


def normalize_config(body: dict, current: dict | None = None) -> dict:
    """Merge a PUT body over [current] (only known keys, validated)."""
    out = dict(STRIP_DEFAULTS)
    out.update({k: v for k, v in (current or {}).items() if k in STRIP_DEFAULTS})
    if not isinstance(body, dict):
        raise StripError("body must be a JSON object")
    unknown = [k for k in body if k not in STRIP_DEFAULTS]
    if unknown:
        raise StripError(f"unknown strip setting(s): {', '.join(sorted(unknown))}")
    if "feeds" in body:
        feeds = body["feeds"]
        if isinstance(feeds, str):
            feeds = feeds.splitlines()
        if not isinstance(feeds, list):
            raise StripError("feeds must be a list of URLs")
        clean: list[str] = []
        for f in feeds:
            if not isinstance(f, str):
                raise StripError("feeds must be a list of URLs")
            f = f.strip()
            if not f:
                continue
            if len(f) > MAX_FEED_URL or not valid_feed_url(f):
                raise StripError(f"not an http(s) feed URL: {f[:80]}")
            if f not in clean:
                clean.append(f)
        if len(clean) > MAX_FEEDS:
            raise StripError(f"too many feeds (max {MAX_FEEDS})")
        out["feeds"] = clean
    for key, (lo, hi) in (("per_feed", PER_FEED_RANGE),
                          ("refresh_minutes", REFRESH_RANGE)):
        if key in body:
            v = body[key]
            if isinstance(v, bool) or not isinstance(v, (int, float, str)):
                raise StripError(f"{key} must be a number {lo}-{hi}")
            try:
                n = int(v)
            except (TypeError, ValueError):
                raise StripError(f"{key} must be a number {lo}-{hi}") from None
            if not lo <= n <= hi:
                raise StripError(f"{key} must be {lo}-{hi}")
            out[key] = n
    if "lyrics" in body:
        if not isinstance(body["lyrics"], bool):
            raise StripError("lyrics must be true or false")
        out["lyrics"] = body["lyrics"]
    return out


# ── feed parsing ────────────────────────────────────────────────────────────
_TAG_RE = re.compile(r"<[^>]*>")
_WS_RE = re.compile(r"\s+")
_DTD_RE = re.compile(rb"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)


def clean_text(raw: str | None, cap: int = TITLE_MAX) -> str:
    """HTML-strip, unescape, collapse whitespace, cap (titles and names)."""
    if not raw:
        return ""
    s = html.unescape(_TAG_RE.sub(" ", str(raw)))
    s = _TAG_RE.sub(" ", s)          # tags that were entity-escaped
    s = _WS_RE.sub(" ", s).strip()
    if len(s) > cap:
        s = s[: cap - 1].rstrip() + "…"
    return s


def _local(tag) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _child_text(el, name: str) -> str:
    for c in el:
        if _local(c.tag) == name:
            return "".join(c.itertext())
    return ""


def parse_feed(data: bytes) -> tuple[str, list[str]]:
    """RSS 2.0 / RSS 1.0 (RDF) / Atom → (feed title, item titles in order).

    A document carrying a DOCTYPE or ENTITY declaration is refused before
    parsing: no DTD means expat has no custom entity to expand (no
    billion-laughs, no external entities)."""
    if _DTD_RE.search(data):
        raise FeedError("feed has a DOCTYPE/ENTITY declaration (refused)")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise FeedError(f"not valid XML ({e})") from None
    kind = _local(root.tag)
    if kind not in ("rss", "rdf", "feed"):
        raise FeedError(f"not an RSS/Atom feed (root <{kind}>)")
    title = ""
    if kind == "feed":
        title = _child_text(root, "title")
    else:
        for el in root.iter():
            if _local(el.tag) == "channel":
                title = _child_text(el, "title")
                break
    items: list[str] = []
    wanted = "entry" if kind == "feed" else "item"
    for el in root.iter():
        if _local(el.tag) == wanted:
            t = clean_text(_child_text(el, "title"))
            if t:
                items.append(t)
    return clean_text(title, SOURCE_MAX), items


def feed_host(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def guarded_get(url: str, allow_private: bool, http_get=None,
                guard=None, max_bytes: int = FEED_MAX_BYTES,
                timeout: float = FEED_TIMEOUT) -> bytes:
    """GET with the fetch_page SSRF guard on every hop, no auto-redirects,
    a byte cap (over it = error, never a truncated parse) and a timeout."""
    http_get = http_get or requests.get
    guard = guard or _web._guard_public
    current = url
    for _ in range(FEED_MAX_REDIRECTS + 1):
        guard(current, allow_private)
        r = http_get(current, timeout=timeout, allow_redirects=False,
                     stream=True,
                     headers={"User-Agent": FEED_USER_AGENT,
                              "Accept": "application/rss+xml, application/atom+xml, "
                                        "application/xml, text/xml;q=0.9, */*;q=0.5"})
        try:
            status = r.status_code
            if status in (301, 302, 303, 307, 308):
                loc = r.headers.get("location") or ""
                if not loc:
                    raise FeedError(f"HTTP {status} redirect with no Location")
                current = urljoin(current, loc)
                continue
            if status != 200:
                raise FeedError(f"HTTP {status}")
            declared = r.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise FeedError("feed is larger than 1 MB")
            body = b""
            for chunk in r.iter_content(65536):
                body += chunk
                if len(body) > max_bytes:
                    raise FeedError("feed is larger than 1 MB")
            return body
        finally:
            close = getattr(r, "close", None)
            if close:
                close()
    raise FeedError("too many redirects")


class Headlines:
    """Per-feed cache of the last good items; refreshed at most once per
    `refresh_minutes`. Concurrent requests never wait on a refresh in
    progress: they get the cached answer."""

    def __init__(self, config, allow_private, http_get=None, guard=None,
                 clock=time.time):
        self._config = config              # () -> stored strip settings
        self._allow_private = allow_private  # () -> bool
        self._http_get = http_get
        self._guard = guard
        self._clock = clock
        self._lock = threading.Lock()
        self._feeds: dict[str, dict] = {}  # url -> {source, items, ok_at}
        self._logged: dict[str, str] = {}  # url -> last logged error
        self._fetched_at = 0.0
        self._sig = None

    def invalidate(self) -> None:
        self._fetched_at = 0.0

    def _refresh(self, cfg: dict) -> None:
        feeds = list(cfg.get("feeds") or [])
        for url in list(self._feeds):
            if url not in feeds:
                self._feeds.pop(url, None)
                self._logged.pop(url, None)
        for url in feeds:
            try:
                data = guarded_get(url, bool(self._allow_private()),
                                   self._http_get, self._guard)
                source, titles = parse_feed(data)
            except (_web._BadUrl, FeedError, requests.RequestException, OSError) as e:
                msg = f"{type(e).__name__}: {e}"
                if self._logged.get(url) != msg:
                    self._logged[url] = msg
                    log.warning("headlines: feed %s failed (%s); keeping %d "
                                "old items", feed_host(url), msg,
                                len(self._feeds.get(url, {}).get("items", [])))
                continue
            self._logged.pop(url, None)
            self._feeds[url] = {"source": source or feed_host(url),
                                "items": titles, "ok_at": self._clock()}
        self._fetched_at = self._clock()

    def get(self) -> dict:
        cfg = self._config()
        feeds = list(cfg.get("feeds") or [])
        refresh_s = int(cfg.get("refresh_minutes") or 15) * 60
        sig = (tuple(feeds), cfg.get("per_feed"))
        stale = (sig != self._sig or not self._fetched_at
                 or self._clock() - self._fetched_at >= refresh_s)
        if stale and feeds and self._lock.acquire(blocking=not self._fetched_at):
            try:
                self._sig = sig
                self._refresh(cfg)
            finally:
                self._lock.release()
        elif not feeds:
            self._feeds.clear()
            self._sig = sig
        per = int(cfg.get("per_feed") or 5)
        lists = []
        for url in feeds:
            f = self._feeds.get(url)
            if f:
                lists.append([{"source": f["source"], "title": t}
                              for t in f["items"][:per]])
        # round-robin across feeds so one source never fills the ticker
        items = []
        for i in range(max((len(x) for x in lists), default=0)):
            for x in lists:
                if i < len(x):
                    items.append(x[i])
        ok = [f["ok_at"] for f in self._feeds.values() if f.get("ok_at")]
        updated = (datetime.fromtimestamp(max(ok), timezone.utc)
                   .isoformat(timespec="seconds").replace("+00:00", "Z")
                   if ok else None)
        return {"items": items, "updated": updated, "configured": bool(feeds),
                "refresh_s": refresh_s}


# ── lyrics ──────────────────────────────────────────────────────────────────
_LRC_TIME = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")


def parse_lrc(text: str | None) -> list[dict]:
    """`[mm:ss.xx] line` (several stamps per line allowed) → sorted
    [{t_ms, line}]; metadata tags ([ar:], [ti:] …) are skipped."""
    out = []
    for raw in (text or "").splitlines():
        stamps = []
        pos = 0
        while True:
            m = _LRC_TIME.match(raw, pos)
            if not m:
                break
            mm, ss, frac = m.group(1), m.group(2), m.group(3) or "0"
            ms = int(frac.ljust(3, "0")[:3]) if frac else 0
            stamps.append((int(mm) * 60 + int(ss)) * 1000 + ms)
            pos = m.end()
        if not stamps:
            continue
        line = raw[pos:].strip()[:MAX_LYRIC_CHARS]
        for t in stamps:
            out.append({"t_ms": t, "line": line})
    out.sort(key=lambda r: r["t_ms"])
    return out[:MAX_LYRIC_LINES]


def norm_track(s: str) -> str:
    return _WS_RE.sub(" ", str(s or "").strip().lower())


def track_key(title: str, artist: str) -> str:
    raw = f"{norm_track(title)}\u0000{norm_track(artist)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def _result(found=False, instrumental=False, synced=None, **extra) -> dict:
    out = {"found": bool(found), "instrumental": bool(instrumental),
           "synced": synced or [], "source": "lrclib"}
    out.update(extra)
    return out


def _from_record(rec: dict) -> dict:
    if rec.get("instrumental"):
        return _result(found=False, instrumental=True)
    synced = parse_lrc(rec.get("syncedLyrics"))
    return _result(found=bool(synced), synced=synced)


class Lyrics:
    def __init__(self, store, enabled, http_get=None, clock=time.time,
                 base_url: str = LRCLIB_URL):
        self._store = store
        self._enabled = enabled            # () -> bool
        self._http_get = http_get or requests.get
        self._clock = clock
        self._base = base_url.rstrip("/")
        self._lock = threading.Lock()

    def _call(self, path: str, params: dict):
        r = self._http_get(f"{self._base}{path}", params=params,
                           timeout=LRCLIB_TIMEOUT,
                           headers={"User-Agent": LYRICS_USER_AGENT})
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            raise FeedError(f"lrclib HTTP {r.status_code}")
        return r.json()

    def _lookup(self, title: str, artist: str, album: str,
                duration: float) -> dict:
        params: dict = {"track_name": title, "artist_name": artist}
        if album:
            params["album_name"] = album
        if duration and duration > 0:
            params["duration"] = int(round(duration))
        rec = self._call("/api/get", params)
        if isinstance(rec, dict) and (rec.get("syncedLyrics") or rec.get("instrumental")):
            return _from_record(rec)
        rows = self._call("/api/search", {"track_name": title, "artist_name": artist})
        if not isinstance(rows, list):
            return _result()
        rows = [r for r in rows if isinstance(r, dict)]

        def score(r):
            d = r.get("duration")
            off = abs(float(d) - duration) if (duration and isinstance(d, (int, float))) else 0.0
            return off
        synced = sorted((r for r in rows if r.get("syncedLyrics")), key=score)
        if synced and (not duration or score(synced[0]) <= 10):
            return _from_record(synced[0])
        if any(r.get("instrumental") for r in rows):
            return _result(instrumental=True)
        return _result()

    def _cache_get(self, key: str):
        row = self._store.get_json(LYRICS_CACHE_PREFIX + key, None)
        if not isinstance(row, dict) or not isinstance(row.get("result"), dict):
            return None
        res = row["result"]
        ttl = HIT_TTL_S if (res.get("found") or res.get("instrumental")) else MISS_TTL_S
        if self._clock() - float(row.get("at") or 0) >= ttl:
            return None
        return res

    def _cache_put(self, key: str, res: dict) -> None:
        self._store.set_json(LYRICS_CACHE_PREFIX + key,
                             {"at": self._clock(), "result": res})
        index = self._store.get_json(LYRICS_INDEX_KEY, [])
        if not isinstance(index, list):
            index = []
        index = [k for k in index if k != key] + [key]
        while len(index) > LYRICS_CACHE_MAX:
            self._store.del_json(LYRICS_CACHE_PREFIX + index.pop(0))
        self._store.set_json(LYRICS_INDEX_KEY, index)

    def get(self, title: str, artist: str = "", album: str = "",
            duration: float = 0.0) -> dict:
        title = str(title or "").strip()
        artist = str(artist or "").strip()
        if not self._enabled():
            return _result(disabled=True)
        if not title:
            return _result()
        key = track_key(title, artist)
        with self._lock:
            hit = self._cache_get(key)
        if hit is not None:
            return dict(hit, cached=True)
        try:
            res = self._lookup(title, artist, str(album or "").strip(),
                               float(duration or 0))
        except (requests.RequestException, FeedError, ValueError, OSError) as e:
            # an outage is not a miss: nothing cached, the Show asks again
            log.warning("lyrics: lrclib lookup failed (%s: %s)",
                        type(e).__name__, e)
            return _result(error="lyrics service unreachable")
        with self._lock:
            self._cache_put(key, res)
        return dict(res, cached=False)
