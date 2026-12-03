"""Music Assistant through Home Assistant (docs/MUSIC_ASSISTANT.md round MA1,
docs/API.md "Music Assistant").

The Show stops handing TIDAL ids to the TIDAL app: it registers a Music
Assistant (Sendspin) player instead — `music_player: {"kind": "sendspin",
"name": "Riko Show"}` in its client registration — and the hub tells Music
Assistant what to play through Home Assistant's `music_assistant.*` actions,
with the HA token the hub already holds (RIKO_HA_URL / RIKO_HA_TOKEN).
Round MA1d: for a Music Assistant target the hub searches through MUSIC
ASSISTANT first — playlist requests through `music_assistant.get_library`
(the owner's own library: "my anime playlist" → `library://playlist/13`),
tracks/albums/artists through `music_assistant.search` with a best-match
pick (`pick_hit`). The TIDAL developer catalogue (hub/tidal.py) is only the
fallback for MA targets (it stays primary for the desktop's TIDAL Hi-Fi,
which needs numeric TIDAL ids), and a catalogue quota/outage is never the
final answer while MA can search. `shuffle`/`repeat` go through HA's
`media_player.shuffle_set` / `repeat_set` and are verified from the
entity's `shuffle` / `repeat` attributes.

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


def line_offline(name: str, pc: bool = False) -> str:
    """The plain line for an MA player HA reports `unavailable` (the
    Show app's Sendspin player — or, round MA4, the PC's Music Assistant
    companion — is not connected): nothing is sent."""
    why = ("the Music Assistant companion on the PC isn't connected" if pc
           else "the Show app isn't connected")
    return f"{name} is offline in Music Assistant right now ({why})."


# ── round MA4: the PC's Music Assistant companion player ────────────────
# A client whose registration kind is one of these is "the PC": its
# music_player is the official MA desktop companion's Sendspin player.
PC_KINDS = ("desktop",)
# owner phrasing that means "the PC" ('this PC', 'my computer')
PC_WORDS = frozenset({"pc", "computer", "desktop", "laptop"})
SNAPSHOT_TTL_S = 1.5        # MA4 client-player state cache (desktop polls)
ENTITY_TTL_S = 60.0         # player name -> entity_id resolution cache


def is_pc(mem) -> bool:
    """Is this remembered MA client the PC (desktop companion player)?"""
    return str((mem or {}).get("kind") or "").strip().lower() in PC_KINDS


def names_pc(device) -> bool:
    """Does a device phrase name the PC ('my PC', 'this computer')?"""
    toks = device_tokens(device)
    return bool(toks) and all(t in PC_WORDS for t in toks)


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


# ── round MA1d: query parsing + best-match pick ─────────────────────────
_STOP_LEFT = frozenset({"by", "song", "songs", "track", "tracks", "feat",
                        "ft", "featuring", "from", "album", "artist", "the",
                        "a", "on", "tidal", "spotify", "music", "please",
                        "version",
                        "play", "some", "of", "and", "my"})
_PLAYLIST_FILLER = frozenset({"my", "the", "playlist", "playlists", "please",
                              "our", "own", "called", "named", "shuffled",
                              "shuffle", "on", "random"})
_BY_RE = re.compile(r"^(.*?\S)\s+by\s+(\S.*)$", re.IGNORECASE)
_PLAYLIST_WORD = re.compile(r"\bplaylists?\b", re.IGNORECASE)
_SHUFFLE_WORD = re.compile(
    r"\bshuffl\w*\b|\bon\s+random\b|\b(?:in\s+)?random\s+order\b",
    re.IGNORECASE)
_SHUFFLE_NOT = re.compile(
    r"\b(?:don'?t|do\s+not|no|without|stop|turn\s+off|switch\s+off|"
    r"disable|un)\s*(?:\w+\s+){0,2}shuffl|\bshuffl\w*\s+off\b|"
    r"\bunshuffl", re.IGNORECASE)
REPEAT_MODES = ("off", "all", "one")
# exact TIDAL ids skip MA's search (numeric track/album/artist, UUID
# playlist — hub/tidal.py DIGIT_ID_RE/UUID_RE shapes)
_TIDAL_ID_RE = re.compile(r"^(?:\d{4,12}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
                          r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")
# exception class NAMES meaning "the TIDAL catalogue can't answer now"
_TIDAL_DOWN = ("TidalNotConfigured", "TidalUpstream", "TidalQuota",
               "TidalNotConnected")


def tokens(text) -> list:
    s = unicodedata.normalize("NFKD", str(text or "")).casefold()
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.findall(r"[0-9a-z]+", s)


def wants_shuffle(text) -> bool:
    """The owner's own words ask for shuffle ('shuffle my anime playlist',
    'play it shuffled', 'on random') and don't negate it."""
    text = str(text or "")
    return bool(_SHUFFLE_WORD.search(text)) and not _SHUFFLE_NOT.search(text)


def repeat_mode(value) -> str:
    """'off' | 'all' | 'one' from the model's value ('' = not asked)."""
    if value is None or value == "":
        return ""
    if value is True:
        return "all"
    if value is False:
        return "off"
    v = str(value).strip().lower()
    if v in REPEAT_MODES:
        return v
    if v in ("track", "song", "single", "this song", "this track", "1"):
        return "one"
    if v in ("on", "true", "yes", "playlist", "queue", "album", "context"):
        return "all"
    if v in ("false", "no", "none", "0", "stop"):
        return "off"
    return ""


def bool_value(value, default: bool = True) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    v = str(value).strip().lower()
    if v in ("false", "off", "no", "0", "disable", "disabled", "stop"):
        return False
    return True


def is_playlist_request(query, kind: str = "") -> bool:
    return kind == "playlist" or bool(_PLAYLIST_WORD.search(str(query or "")))


def playlist_name(query) -> str:
    """'my anime playlist' → 'anime' (original words, filler dropped)."""
    words = re.findall(r"\S+", str(query or ""))
    keep = [w for w in words
            if not (tokens(w) and all(t in _PLAYLIST_FILLER
                                      for t in tokens(w)))]
    return " ".join(keep).strip(" .,!?\"'“”") or str(query or "").strip()


def split_query(query, artist: str = "") -> tuple:
    """(title, artist): an explicit `artist` wins; else 'X by Y' splits."""
    query = str(query or "").strip()
    artist = str(artist or "").strip()
    if artist:
        return query, artist
    m = _BY_RE.match(query)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return query, ""


_BRACKETS = re.compile(r"\([^)]*\)|\[[^\]]*\]")


def _hit_score(hit: dict, title: str, artist: str):
    """Score of one MA search row for (title, artist); None = not this.
    Title: the hit's title words (also without its '(…)'/'[From …]'
    parts) all in the query, or the query's title words all in the
    hit's. Then every query word left over must be explained by the hit's
    version ('Lofi Hip Hop Mix'), its bracket words or its artist
    (compact compare, so '(G)I-DLE' ≈ 'i-dle'), or be a filler word / a
    stray letter."""
    h_title = str(hit.get("title") or "")
    h_base = _BRACKETS.sub(" ", h_title).strip() or h_title
    full = f"{title} {artist}".strip()
    q_toks = tokens(full)
    t_toks = tokens(h_title)
    b_toks = tokens(h_base)
    core = tokens(title)
    if not t_toks or not q_toks:
        return None
    qset = set(q_toks)
    if not (set(t_toks) <= qset or set(b_toks) <= qset
            or (core and set(core) <= set(t_toks)
                | set(tokens(hit.get("version"))))
            or (_norm(h_base) and _norm(h_base) in _norm(full))):
        return None
    rem = list(q_toks)
    for t in t_toks + tokens(hit.get("version")):
        if t in rem:
            rem.remove(t)
    remc = "".join(t for t in rem if t not in _STOP_LEFT)
    artist_hit = False
    names = [str(a).strip() for a in str(hit.get("artists") or "")
             .split(",") if str(a).strip()]
    for name in names:
        na = _norm(name)
        if not na:
            continue
        if na in remc:
            remc = remc.replace(na, "", 1)
            artist_hit = True
        elif remc and remc in na and len(remc) >= 3:
            remc = ""
            artist_hit = True
        if artist and (na in _norm(artist) or _norm(artist) in na):
            artist_hit = True
    if artist and not artist_hit:
        return None
    if len(remc) > 2:
        return None
    score = 1.0
    if _norm(title) in (_norm(h_title), _norm(h_base)) \
            or _norm(full) in (_norm(h_title), _norm(h_base)):
        score += 1.0
    if artist_hit:
        score += 1.0
    if not hit.get("version"):
        score += 0.2
    return score


# ── round MA6a: provider preference (docs/MUSIC_ASSISTANT.md "MA6") ─────
# MA has a Spotify provider next to TIDAL now, and its search mixes both
# (live 2026-12-03: 'Mr. Brightside' answered `spotify--<inst>://track/..`
# FIRST, then `tidal--<inst>://track/..`). TIDAL is the owner's preferred
# service: among equally good matches the pick prefers TIDAL, then Spotify,
# then any other provider — unless the owner named Spotify (then Spotify
# first). `library://` items are provider-neutral; their provider comes from
# `provider_mappings` when MA sends it, else from the cover's CDN host.
PROVIDERS = ("tidal", "spotify")
_SPOTIFY_SAID = re.compile(r"\bspotify\b", re.IGNORECASE)
_SERVICE_PHRASE = re.compile(
    r"\s*\b(?:on|from|via|in|using|with)\s+(?:spotify|tidal)\b\s*",
    re.IGNORECASE)
_IMAGE_HOSTS = (("resources.tidal.com", "tidal"), ("scdn.co", "spotify"),
                ("spotifycdn.com", "spotify"))
SPOTIFY_REF_RE = re.compile(
    r"^(?:spotify:(track|album|playlist|artist):([A-Za-z0-9]{8,40})|"
    r"https?://(?:www\.)?open\.spotify\.com/(?:intl-[a-z-]+/)?"
    r"(track|album|playlist|artist)/([A-Za-z0-9]{8,40})(?:[?#].*)?)$",
    re.IGNORECASE)


def uri_provider(uri) -> str:
    """'tidal--UJYC8JRi://track/1' → 'tidal', 'spotify://track/x' →
    'spotify', 'library://playlist/13' → '' (provider-neutral)."""
    m = re.match(r"^([a-z0-9_]+)(?:--[^:/]*)?://", str(uri or "").strip(),
                 re.IGNORECASE)
    if not m:
        return ""
    dom = m.group(1).lower()
    return "" if dom == "library" else dom


def item_providers(item: dict) -> tuple:
    """The provider domains of one MA item (raw or compact row): its URI's
    scheme, else `provider_mappings` (absent in HA's get_library answer —
    handled), else a top-level `provider`, else the cover's CDN host."""
    if not isinstance(item, dict):
        return ()
    if isinstance(item.get("providers"), (list, tuple)):
        return tuple(item["providers"])
    dom = uri_provider(item.get("uri"))
    if dom:
        return (dom,)
    out = []
    for pm in item.get("provider_mappings") or []:
        if isinstance(pm, dict):
            d = str(pm.get("provider_domain") or "").lower() \
                or uri_provider(f"{pm.get('provider_instance') or ''}://")
            if d and d not in out:
                out.append(d)
    if not out and item.get("provider"):
        d = uri_provider(f"{item.get('provider')}://")
        if d:
            out.append(d)
    if not out:
        img = item.get("image")
        if isinstance(img, dict):
            img = img.get("path") or img.get("url") or ""
        host = re.sub(r"^https?://", "", str(img or "")).split("/")[0].lower()
        for needle, dom in _IMAGE_HOSTS:
            if host == needle or host.endswith("." + needle):
                out.append(dom)
                break
    return tuple(out)


def preferred_provider(user_text: str = "", query: str = "",
                       default: str = "tidal") -> str:
    """'spotify' when the owner named Spotify (the word in their own text or
    the query, or a Spotify link/URI); otherwise `default` (TIDAL)."""
    q = str(query or "").strip()
    if SPOTIFY_REF_RE.match(q) or _SPOTIFY_SAID.search(
            f"{user_text or ''} {q}"):
        return "spotify"
    return default if default in PROVIDERS else "tidal"


def provider_rank(item, prefer: str = "tidal") -> int:
    """Higher = better: the preferred service 3, the other of TIDAL/Spotify
    2, an unknown/neutral provider 1, any other provider 0."""
    prefer = prefer if prefer in PROVIDERS else "tidal"
    order = [prefer] + [p for p in PROVIDERS if p != prefer]
    provs = item_providers(item) if isinstance(item, dict) else (
        (uri_provider(item),) if uri_provider(item) else ())
    if not provs:
        return 1
    best = 0
    for p in provs:
        if p in order:
            best = max(best, 3 - order.index(p))
    return best


def strip_service(query) -> str:
    """'Mr. Brightside on Spotify' → 'Mr. Brightside' (the service is a
    routing word, not part of the title)."""
    q = _SERVICE_PHRASE.sub(" ", str(query or "")).strip()
    return q or str(query or "").strip()


def spotify_media_id(query) -> str:
    """A Spotify link/URI → MA's provider-domain URI ('spotify://track/<id>',
    resolved like 'tidal://…' by MA's parse_uri); '' for anything else."""
    m = SPOTIFY_REF_RE.match(str(query or "").strip())
    if not m:
        return ""
    kind = (m.group(1) or m.group(3)).lower()
    ident = m.group(2) or m.group(4)
    return f"spotify://{kind}/{ident}"


def pick_hit(hits: list, title: str, artist: str = "",
             prefer: str = "tidal") -> dict | None:
    """The best MA search row for the request, or None when no row really
    matches (then the TIDAL catalogue gets its turn). Among equally good
    matches (round MA6a) the preferred provider wins, then MA's order."""
    best, best_key = None, None
    for i, hit in enumerate(hits or []):
        sc = _hit_score(hit, title, artist)
        if sc is None:
            continue
        key = (round(sc, 3), provider_rank(hit, prefer), -i)
        if best_key is None or key > best_key:
            best, best_key = hit, key
    return best


def top_hit(hits: list, prefer: str = "tidal") -> dict | None:
    """MA's top hit from the preferred provider (MA's order otherwise) —
    the fallback when no row matched confidently."""
    rows = [h for h in hits or [] if isinstance(h, dict) and h.get("uri")]
    if not rows:
        return None
    return max(enumerate(rows),
               key=lambda p: (provider_rank(p[1], prefer), -p[0]))[1]


def pick_playlist(items: list, name: str,
                  prefer: str = "tidal") -> dict | None:
    """Library playlist by normalised name: exact first, else the
    shortest name containing the request (or contained in it). Two
    playlists with the same name (round MA6a: one per provider) → the
    preferred provider's."""
    want = _norm(name)
    if not want:
        return None
    rows = [it for it in items or [] if _norm(it.get("title"))]
    exact = [(i, it) for i, it in enumerate(rows)
             if _norm(it["title"]) == want]
    if exact:
        return max(exact, key=lambda p: (provider_rank(p[1], prefer),
                                         -p[0]))[1]
    near = [(i, it) for i, it in enumerate(rows)
            if want in _norm(it["title"]) or _norm(it["title"]) in want]
    if not near:
        return None
    return min(near, key=lambda p: (len(_norm(p[1]["title"])),
                                    -provider_rank(p[1], prefer), p[0]))[1]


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
        self._snaps: dict = {}      # MA4: norm(name) -> (monotonic, snapshot)
        self._eids: dict = {}       # MA4: norm(name) -> (monotonic, entity_id)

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

    def player_rows(self) -> list:
        """The RAW HA state rows of MA's media players (round MA3 needs
        volume/picture attributes); raises MaError on HA failures."""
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
            out.append(row)
        return out

    def players(self) -> list:
        """[{entity_id, name, state, media_title, media_artist}] for MA's
        media players (raises MaError on HA failures)."""
        return [_player_item(row) for row in self.player_rows()]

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

    # ── round MA4: is a named player usable right now? ─────────────────
    def player_ready(self, name: str) -> dict | None:
        """The MA player `name` when Music Assistant is available AND HA
        reports the entity in any state but `unavailable`; None otherwise
        (HA down, MA missing, no such player, player offline). Never
        raises — routing uses it to choose MA vs the TIDAL Hi-Fi fallback."""
        if not name or not self.available():
            return None
        try:
            player = self.find_player(name)
        except MaError:
            return None
        if player is None or player["state"] == UNAVAILABLE:
            return None
        return player

    def player_snapshot(self, name: str) -> dict:
        """Round MA4 (GET /api/music-assistant/client-player): the state of
        ONE MA player by name, cached SNAPSHOT_TTL_S so a desktop polling
        every ~2 s costs about one HA call. `known` is True only when HA
        actually answered for this player; an unknown state must never be
        read as 'playing' (the desktop's duck/dance rule). Never raises."""
        key = _norm(name)
        out = {"player": str(name or ""), "known": False, "available": False,
               "entity_id": "", "state": "", "playing": False, "title": "",
               "artist": "", "album": ""}
        if not key or not self.configured:
            return out
        now = time.monotonic()
        with self._lock:
            hit = self._snaps.get(key)
            if hit and now - hit[0] < SNAPSHOT_TTL_S:
                return dict(hit[1])
            eid_hit = self._eids.get(key)
        if self.available():
            try:
                eid = (eid_hit[1] if eid_hit and now - eid_hit[0]
                       < ENTITY_TTL_S else "")
                item = None
                if eid:
                    try:
                        item = self.state(eid)
                    except MaError:
                        item = None     # renamed/removed: resolve again
                if item is None:
                    found = self.find_player(name)
                    eid = found["entity_id"] if found else ""
                    item = found
                    with self._lock:
                        if eid:
                            self._eids[key] = (time.monotonic(), eid)
                        else:
                            self._eids.pop(key, None)
                if item is not None:
                    st = item["state"]
                    out.update({"known": True, "entity_id": item["entity_id"],
                                "state": st,
                                "available": st != UNAVAILABLE,
                                "playing": st == "playing",
                                "title": item["media_title"],
                                "artist": item["media_artist"],
                                "album": item["media_album_name"]})
                else:
                    # HA answered: MA has no player of that name
                    out["known"] = True
            except MaError:
                pass
        with self._lock:
            self._snaps[key] = (time.monotonic(), dict(out))
        return out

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
               limit: int = 3, artist: str = "") -> list:
        """music_assistant.search (round MA1d: the FIRST search for MA
        targets). Returns compact rows {kind, uri, title, artists,
        version}; `uri` is MA's own (it carries the provider instance,
        `tidal--<id>://track/<n>`) and is played verbatim. `artist` rides
        as its own field (real capture: {name:'hide and seek',
        artist:'i-dle'} finds the same top hit)."""
        entry = self.config_entry_id(entity_id)
        body = {"config_entry_id": entry, "name": query,
                "media_type": [kind], "limit": int(limit)}
        if artist:
            body["artist"] = artist
        out = self.call("music_assistant", "search", body,
                        return_response=True)
        resp = (out or {}).get("service_response") if isinstance(out, dict) \
            else None
        items = (resp or {}).get(kind + "s") if isinstance(resp, dict) else None
        return [_media_row(it, kind) for it in items or []
                if isinstance(it, dict) and it.get("uri")]

    def library_playlists(self, entity_id: str, name: str,
                          limit: int = 5) -> list:
        """The owner's own MA library playlists matching `name`
        (music_assistant.get_library, real capture: service_response
        {items: [{media_type, uri: 'library://playlist/13', name, …}]})."""
        entry = self.config_entry_id(entity_id)
        out = self.call("music_assistant", "get_library", {
            "config_entry_id": entry, "media_type": "playlist",
            "search": name, "limit": int(limit)}, return_response=True)
        resp = (out or {}).get("service_response") if isinstance(out, dict) \
            else None
        items = (resp or {}).get("items") if isinstance(resp, dict) else None
        return [_media_row(it, "playlist") for it in items or []
                if isinstance(it, dict) and it.get("uri")]

    def ma_resolve(self, entity_id: str, query: str, kind: str = "",
                   artist: str = "", prefer: str = "tidal") -> tuple:
        """Round MA1d: resolve through Music Assistant FIRST.
        Returns (row|None, media_id, source, hits): a playlist request
        looks in the owner's library (then MA's catalogue search for
        playlists); anything else is one music_assistant.search with the
        best-match pick. `hits` (the raw catalogue rows) let the caller
        fall back to MA's top hit when the TIDAL catalogue is down.
        Round MA6a: `prefer` ('tidal' | 'spotify') breaks ties between
        equally good rows from different providers (MA mixes them)."""
        kind = kind if kind in MEDIA_TYPES else ""
        query = strip_service(query)
        if is_playlist_request(query, kind):
            name = playlist_name(query)
            lib = self.library_playlists(entity_id, name)
            hit = pick_playlist(lib, name, prefer)
            if hit is not None:
                return (_hit_row(hit, library=True), hit["uri"],
                        "ma_library", lib)
            hits = self.search(entity_id, name, "playlist", limit=5)
            hit = pick_playlist(hits, name, prefer)
            if hit is not None:
                return _hit_row(hit), hit["uri"], "ma_search", hits
            return None, "", "", hits
        title, artist = split_query(query, artist)
        kind = kind or "track"
        hits = self.search(entity_id, title, kind, limit=5, artist=artist)
        hit = pick_hit(hits, title, artist, prefer)
        if hit is None and artist:
            # the artist field narrowed MA's search to nothing useful:
            # one more try with the whole query as the name
            more = self.search(entity_id, query, kind, limit=5)
            hit = pick_hit(more, title, artist, prefer)
            hits = hits or more
        if hit is not None:
            return _hit_row(hit), hit["uri"], "ma_search", hits
        return None, "", "", hits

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
                   row_line, payload_for, note: str | None = "",
                   user_text: str = "", prefer: str | None = None) -> dict:
        """tidal_play for a client that registered an MA player.
        `row_line`/`payload_for` are tidal_tools' own formatters, so the
        lines match the hand-off path. `note` (round MA1c) rides after the
        player name in the result line — a redirected spotify_* call says
        " (TIDAL via Music Assistant)" there.

        Round MA1d: Music Assistant searches FIRST (`ma_resolve`: the
        owner's library for playlists, MA's catalogue search with a
        best-match pick otherwise); the TIDAL developer catalogue is the
        fallback (and the path for exact TIDAL ids). A catalogue
        quota/outage falls back to MA's top hit. `shuffle` (true, or the
        owner's own words in `user_text` asking for it — hub-side
        backstop) and `repeat` are set on the player BEFORE play_media and
        the line says 'shuffled' only when the entity's `shuffle`
        attribute confirms it.

        Round MA6a: `prefer` ('tidal' | 'spotify'; None = from the owner's
        own words: 'spotify' when they named Spotify or sent a Spotify link,
        else TIDAL) picks between equally good TIDAL and Spotify items in
        MA's mixed results. With Spotify preferred the TIDAL developer
        catalogue is not asked (it only knows TIDAL); a Spotify link plays
        directly as `spotify://<kind>/<id>`. `note=None` derives the note
        from the provider that actually played (" (Spotify via Music
        Assistant)" / " (TIDAL via Music Assistant)")."""
        player_name = target["player"]
        query = str(args.get("query_or_id") or "")
        kind = str(args.get("kind") or "").strip().lower().rstrip("s")
        artist = str(args.get("artist") or "").strip()
        shuffle = (args.get("shuffle") is True
                   or str(args.get("shuffle")).strip().lower() == "true"
                   or wants_shuffle(user_text))
        repeat = repeat_mode(args.get("repeat"))
        if prefer not in PROVIDERS:
            prefer = preferred_provider(user_text, query)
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
                    "line": line_offline(player["name"],
                                         pc=bool(target.get("pc")))}
        eid = player["entity_id"]
        row, media_id, source, hits, ma_err = None, "", "", [], None
        sp_id = spotify_media_id(query)
        if sp_id:
            # a Spotify link/URI needs no search: MA resolves the
            # provider-domain URI itself (round MA6a)
            sp_kind = sp_id.split("://", 1)[1].split("/", 1)[0]
            row = {"kind": sp_kind, "id": "", "url": "", "title": "",
                   "artists": "", "providers": ["spotify"]}
            media_id, source = sp_id, "spotify_link"
        elif not _TIDAL_ID_RE.match(query.strip()):
            try:
                row, media_id, source, hits = self.ma_resolve(
                    eid, query, kind, artist, prefer=prefer)
            except MaError as me:
                ma_err = me
        if row is None and prefer == "spotify" and hits:
            # the owner asked for Spotify: the TIDAL catalogue can't
            # answer that — MA's top Spotify hit is the answer
            top = top_hit(hits, prefer)
            row, media_id, source = _hit_row(top), top["uri"], "ma_search"
        if row is None:
            try:
                row = tidal_hub.resolve_play(query, kind)
                media_id = media_id_for(row["kind"], row["id"])
                source = "tidal"
            except Exception as e:  # noqa: BLE001 — classified below
                if type(e).__name__ not in _TIDAL_DOWN:
                    raise      # "TIDAL found nothing" etc. stay as before
                if hits:
                    # the catalogue is down/rate-limited: MA's own top hit
                    # (preferred provider first, round MA6a) beats a quota
                    # error as the final answer
                    top = top_hit(hits, prefer)
                    row, media_id, source = (_hit_row(top), top["uri"],
                                             "ma_search")
                elif ma_err is not None:
                    return {"playing": False, "player_online": True,
                            "line": f"TIDAL search is unavailable and Music "
                                    f"Assistant search failed ({ma_err})."}
                else:
                    return {"playing": False, "player_online": True,
                            "line": f"Music Assistant found nothing for "
                                    f"“{query}”."}
        before = player
        modes = []
        if shuffle:
            modes.append(("shuffle_set", {"shuffle": True}))
        if repeat:
            modes.append(("repeat_set", {"repeat": repeat}))
        mode_errors = {}
        for svc, data in modes:
            try:
                self.call("media_player", svc, {"entity_id": eid, **data})
            except MaError as e:
                mode_errors[svc] = str(e)
        if row.get("library"):
            what = f"your playlist “{row['title']}”"
        elif not row.get("title"):
            what = f"the Spotify {row['kind']} you linked"
        else:
            what = row_line(row)
        played_by = uri_provider(media_id) or next(
            iter(item_providers(row)), "")
        if note is None:
            note = {"tidal": " (TIDAL via Music Assistant)",
                    "spotify": " (Spotify via Music Assistant)"}.get(
                played_by, " (via Music Assistant)")
        try:
            self.play_media(eid, media_id, row["kind"])
        except MaError as e:
            return {"playing": False, "player_online": True,
                    **_safe_payload(row, payload_for),
                    "line": f"Music Assistant did not start "
                            f"{what} ({e})."}
        self.sleep(self.settle_s)
        try:
            after = self.state(eid)
        except MaError:
            after = None
        confirmed = bool(after) and confirms(row, after, before)
        out = {"playing": confirmed, "player_online": True,
               **_safe_payload(row, payload_for), "media_id": media_id,
               "device": player["name"], "player": eid,
               "via": "music_assistant", "search": source,
               "provider": played_by}
        if row.get("library"):
            out["library"] = True
        if row.get("url"):
            out["link"] = row["url"]
        extra = ""
        if shuffle:
            ok = bool(after) and after.get("shuffle") is True
            out["shuffle"] = ok
            extra += ", shuffled" if ok else " (shuffle not confirmed)"
        if repeat:
            ok = bool(after) and after.get("repeat") == repeat
            out["repeat"] = (after or {}).get("repeat")
            extra += (f", repeat {repeat}" if ok
                      else f" (repeat {repeat} not confirmed)")
        alts = [x for x in (row.get("alternatives") or []) if x]
        alt_note = (" Other TIDAL matches: "
                    + ", ".join(f"“{x}”" for x in alts)
                    + " — say which one you meant if it wasn't this."
                    if alts else "")
        if confirmed:
            out["line"] = (f"Playing {what} on {player['name']}{note}"
                           f"{extra}." + alt_note)
        else:
            out["line"] = (f"{LINE_UNCONFIRMED} ({what} on "
                           f"{player['name']}{note}{extra}).") + alt_note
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
        return self._control(player, action, value, named=named,
                             explicit=bool(named_cid))

    def control_player(self, name: str, action: str, value) -> str | None:
        """Round MA6a: a spotify_control the owner aimed at ANY Music
        Assistant player by its MA name (the TV stick, a speaker nobody
        registered as a Riko client). None when MA is down or has no such
        player (then Spotify keeps the call); otherwise a verified line."""
        if not self.configured or not name or not self.available():
            return None
        try:
            player = self.find_player(name)
        except MaError:
            return None
        if player is None:
            return None
        return self._control(player, action, value, named=True,
                             explicit=True)

    def _control(self, player: dict, action: str, value, named: bool,
                 explicit: bool) -> str | None:
        """The transport half of control_for_source: `explicit` = the
        owner aimed at THIS player (a plain line instead of None when
        there is nothing to act on)."""
        named_cid = explicit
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
        elif action == "shuffle" and (named_cid or state in ("playing",
                                                             "paused")):
            # round MA1d: a bare 'shuffle' (no value) turns it ON
            svc, data = "shuffle_set", {"shuffle": bool_value(value)}
        elif action == "repeat" and (named_cid or state in ("playing",
                                                            "paused")):
            mode = repeat_mode(value if value not in (None, "") else "all")
            if not mode:
                return (f"Repeat on {player['name']} takes off, all or "
                        f"one.")
            svc, data = "repeat_set", {"repeat": mode}
        if svc is None:
            if named_cid:
                if action == "seek":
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
        if svc == "shuffle_set":
            on = data["shuffle"]
            if after.get("shuffle") is on:
                return f"Shuffle is {'on' if on else 'off'} on {name}."
            return f"{LINE_UNCONFIRMED} (shuffle {'on' if on else 'off'} " \
                   f"on {name})."
        if svc == "repeat_set":
            mode = data["repeat"]
            if after.get("repeat") == mode:
                return (f"Repeat is off on {name}." if mode == "off" else
                        f"Repeat {'this track' if mode == 'one' else 'all'}"
                        f" is on for {name}.")
            return f"{LINE_UNCONFIRMED} (repeat {mode} on {name})."
        return f"Volume on {name} set to {round(float(value))}%."


def _media_row(it: dict, kind: str) -> dict:
    artists = ", ".join(str(a.get("name") or "")
                        for a in (it.get("artists") or [])
                        if isinstance(a, dict) and a.get("name"))
    return {"kind": str(it.get("media_type") or kind) if str(
                it.get("media_type") or "") in MEDIA_TYPES else kind,
            "uri": str(it["uri"]), "title": str(it.get("name") or ""),
            "artists": artists, "version": str(it.get("version") or ""),
            # round MA6a: provider domains for the TIDAL/Spotify preference
            "providers": list(item_providers(it))}


def _hit_row(hit: dict, library: bool = False) -> dict:
    row = {"kind": hit["kind"], "id": "", "url": "", "title": hit["title"],
           "artists": hit["artists"],
           "providers": list(item_providers(hit))}
    if library:
        row["library"] = True
    return row


def _player_item(row: dict) -> dict:
    attrs = row.get("attributes") or {}
    return {"entity_id": str(row.get("entity_id") or ""),
            # real friendly_names can carry a trailing space
            "name": (str(attrs.get("friendly_name") or "").strip()
                     or str(row.get("entity_id") or "")),
            "state": str(row.get("state") or "unknown"),
            "media_title": str(attrs.get("media_title") or ""),
            "media_artist": str(attrs.get("media_artist") or ""),
            "media_album_name": str(attrs.get("media_album_name") or ""),
            # round MA1d: real MA players carry both (shuffle bool,
            # repeat 'off'|'all'|'one'); None when HA doesn't say
            "shuffle": attrs.get("shuffle") if isinstance(
                attrs.get("shuffle"), bool) else None,
            "repeat": str(attrs.get("repeat")) if attrs.get("repeat")
            else None}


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
    if not title:
        kind = ""           # a linked item: nothing to compare (MA6a)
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
    pc_words = all(t in PC_WORDS for t in toks)
    for cid, mem in (remembered or {}).items():
        mem = mem or {}
        if not mem.get("player"):
            continue
        if pc_words and is_pc(mem):
            # round MA4: 'my PC' / 'this computer' = the desktop client's
            # Music Assistant companion player
            return cid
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
            | {"reason": reason,
               "pc": is_pc((remembered or {}).get(c["client_id"]) or {})
               or str((c["rec"] or {}).get("kind") or "").lower()
               in PC_KINDS}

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
