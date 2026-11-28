"""TIDAL integration, hub side (docs/ANDROID.md "Tidal" round T1).

Two credentials models, one module (docs/API.md "TIDAL"):

* CLIENT CREDENTIALS — `POST {auth}/oauth2/token` with
  `Authorization: Basic base64(client_id:client_secret)` and
  `grant_type=client_credentials` → a read-only catalogue token (verified
  live 2026-11-28: expires_in 14400). Cached until expiry − 60 s. This is
  what the search/browse calls use; it works with nobody logged in.
* AUTHORIZATION CODE + PKCE — the owner login (docs/SPOTIFY_NOTES.md rules
  apply: loopback redirect `http://127.0.0.1:8912/callback`, state check,
  S256, the verifier stays on the hub, paste-back fallback, refresh token
  stored hub-side under the write-only store key `tidal_user_tokens`).
  Scopes from the official spec v1.10.277 security scheme
  `Authorization_Code_PKCE`: user.read playlists.read collection.read
  entitlements.read playback search.read.

Catalogue API: `GET {api}/searchResults?filter[query]=…&countryCode=XX
&include=tracks,albums,artists,playlists` — one searchResults resource whose
relationships data arrays carry the ordered hit ids per kind; full objects
ride in `included` (JSON:API; verified live — the older
`GET /searchResults/<query>` path form is a 400 INVALID_RESOURCE_ID).
Header policy (verified live 2026-11-28 against BOTH hosts — a blanket
Accept broke every search in production): the catalogue API demands
exactly `Accept: application/vnd.api+json` (anything else, or none, is a
404 "No static resource jsonapi/…"), while `POST {auth}/oauth2/token`
accepts ONLY `Accept: application/json` (vnd.api+json → 406 "Acceptable
representations: [application/json]."). So Accept is per-call, never
blanket: TOKEN_ACCEPT for the token endpoint, API_ACCEPT for {api}.
By-id reads: `GET {api}/{tracks|albums|playlists}/{id}?countryCode=…
&include=…`. Errors: 401 once (re-token / re-refresh), 429 → TidalQuota
respecting Retry-After, unexpected 4xx / 5xx → TidalUpstream (the route
answers 502 — an upstream fault is never blamed on the caller).

Playback happens on a CLIENT (round T2, the Android Show): this module only
resolves a playable {kind, id, url, title, artist}; the tool hands that to
the client tool `tidal_play_local` (docs/API.md "Client tool channel").
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_AUTH_URL = "https://auth.tidal.com/v1"
DEFAULT_API_URL = "https://openapi.tidal.com/v2"
DEFAULT_AUTHORIZE_URL = "https://login.tidal.com/authorize"
# The URI the OWNER registers in the TIDAL developer dashboard (exact match).
# Port 8912 = the TIDAL sibling of Spotify's 8911 loopback listener.
DEFAULT_REDIRECT_URI = "http://127.0.0.1:8912/callback"
# scopes from the official spec's Authorization_Code_PKCE scheme
# (THIRD_PARTY tier): account info, playlists, My Collection, entitlements,
# playback rights for later rounds, personalized search reads.
SCOPES = ("user.read playlists.read collection.read entitlements.read "
          "playback search.read")

TOKEN_EARLY_S = 60            # refresh this many seconds before real expiry
PENDING_TTL_S = 600           # a login handshake older than this is stale
TOKEN_TTL_FALLBACK_S = 14400  # client-credentials lifetime seen live
HTTP_TIMEOUT_S = 20.0
QUOTA_BACKOFF_S = 30.0        # 429 with no Retry-After header
COUNTRY_RE = re.compile(r"^[A-Za-z]{2}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
                     r"[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
DIGIT_ID_RE = re.compile(r"^\d{4,12}$")

KIND_PLURAL = {"track": "tracks", "album": "albums",
               "artist": "artists", "playlist": "playlists"}
PLURAL_KIND = {v: k for k, v in KIND_PLURAL.items()}

# Per-endpoint Accept (both verified live 2026-11-28 — see the module
# docstring): a blanket header was the production 406 bug.
API_ACCEPT = "application/vnd.api+json"
TOKEN_ACCEPT = "application/json"

_SETTINGS_KEYS = ("country", "auth_url", "api_url", "login_url",
                  "redirect_uri")

_DURATION_RE = re.compile(
    r"^P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?$")


class TidalError(Exception):
    """One plain, human-sentenceable problem line (docs/ROUNDS.md style)."""


class TidalNotConfigured(TidalError):
    pass


class TidalNotConnected(TidalError):
    pass


class TidalQuota(TidalError):
    def __init__(self, message: str, retry_after: float = QUOTA_BACKOFF_S):
        super().__init__(message)
        self.retry_after = max(1.0, float(retry_after))


class TidalUpstream(TidalError):
    """TIDAL answered the HUB's request with an error that is not the
    caller's fault (unexpected 4xx — e.g. a 406 header rejection — or a
    5xx). The route maps this to 502; a plain TidalError stays 400/409
    for the caller's own bad input."""


def make_pkce() -> tuple[str, str]:
    """(verifier, S256 challenge) — same shape as the Spotify helper."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def parse_redirect_paste(text: str) -> dict:
    """The owner pastes either the full loopback URL from the address bar,
    a bare query string, or a bare code (mirrors hub/spotify.py)."""
    raw = str(text or "").strip()
    if not raw:
        raise TidalError("Nothing to finish the TIDAL login with.")
    if "?" in raw:
        raw = raw.split("?", 1)[1]
    if "=" in raw and "&" in raw or (
            "=" in raw and "&" not in raw and raw.split("=")[0].isascii()
            and raw.split("=")[0].isalpha()):
        q = dict(urllib.parse.parse_qsl(raw))
        if q.get("error"):
            raise TidalError(f"The TIDAL login was not completed: "
                             f"{q.get('error_description') or q['error']}.")
        if not q.get("code"):
            raise TidalError("The pasted TIDAL link carries no authorization "
                             "code — copy the whole address-bar URL.")
        redirect = ""
        return {"code": q["code"], "state": q.get("state") or "",
                "redirect_uri": redirect}
    return {"code": raw, "state": "", "redirect_uri": ""}


def parse_iso_duration(text) -> int | None:
    """'PT3M28S' → 208; None when unparseable."""
    m = _DURATION_RE.match(str(text or "").strip().upper())
    if not m or not any(m.groups()):
        return None
    days, hours, minutes, seconds = m.groups()
    total = int(days or 0) * 86400 + int(hours or 0) * 3600 \
        + int(minutes or 0) * 60
    return int(total + float(seconds or 0))


def item_url(kind: str, item_id: str) -> str:
    """The share link the Show/browser opens (playlist ids are UUIDs)."""
    return f"https://tidal.com/{KIND_PLURAL.get(kind, kind)}/{item_id}"


def _compact(word) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKD", str(word or "")).casefold()
    return "".join(c for c in s if c.isalnum())


class TidalClient:
    """HTTP layer for BOTH auth flows against one settings snapshot.

    The hub rebuilds this per call (settings may have changed); the
    client-credentials TOKEN itself is cached in the shared `token_cache`
    dict passed in, so it survives across calls but not across restarts.
    """

    def __init__(self, settings: dict, client_id: str, client_secret: str,
                 token_cache: dict, lock):
        self.auth = (str(settings.get("auth_url") or DEFAULT_AUTH_URL)
                     ).rstrip("/")
        self.api = (str(settings.get("api_url") or DEFAULT_API_URL)
                    ).rstrip("/")
        self.country = (str(settings.get("country") or "GB")
                        ).strip().upper()[:2] or "GB"
        self.client_id = client_id
        self.client_secret = client_secret
        self._tokens = token_cache
        self._lock = lock

    # ── transport ──────────────────────────────────────────────────────────
    def _basic(self) -> str:
        raw = f"{self.client_id}:{self.client_secret}".encode()
        return "Basic " + base64.b64encode(raw).decode()

    def _request(self, method: str, url: str, *, headers=None, form=None,
                 accept=API_ACCEPT, timeout=HTTP_TIMEOUT_S):
        data = urllib.parse.urlencode(form).encode() if form else None
        req = urllib.request.Request(url, data=data, method=method)
        if accept:
            req.add_header("Accept", accept)
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
                return resp.status, (json.loads(body) if body.strip() else {})
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(body) if body.strip() else {}
            except ValueError:
                parsed = {}
            if e.code == 429:
                try:
                    ra = float(e.headers.get("Retry-After") or QUOTA_BACKOFF_S)
                except ValueError:
                    ra = QUOTA_BACKOFF_S
                detail = _error_detail(parsed) or "TIDAL asked us to slow down"
                raise TidalQuota(f"TIDAL rate limit hit: {detail}", ra) from None
            if e.code in (500, 502, 503, 504):
                raise TidalUpstream(
                    f"TIDAL is unavailable right now (HTTP {e.code}) — "
                    "try again shortly.") from None
            if e.code in (401, 403):
                raise _AuthRejected(_error_detail(parsed) or
                                    f"HTTP {e.code}") from None
            if e.code == 404:
                # a missing resource is the caller's id, not our fault
                raise TidalError(_error_detail(parsed) or
                                 "TIDAL has no such resource.") from None
            # any other 4xx: TIDAL rejected OUR request (e.g. a header it
            # won't accept). Not the caller's fault — the route answers 502.
            detail = _error_detail(parsed)
            raise TidalUpstream(
                f"TIDAL's API rejected the hub's request (HTTP {e.code}"
                f"{': ' + detail if detail else ''}) — not a problem with "
                "your request.") from None
        except urllib.error.URLError as e:
            raise TidalError(f"Cannot reach TIDAL: {e.reason}") from None
        except TimeoutError:
            raise TidalError("TIDAL timed out — try again shortly.") from None

    # ── client credentials (catalogue reads) ───────────────────────────────
    def client_token(self, force: bool = False) -> str:
        with self._lock:
            tok = self._tokens.get("client") or {}
            if (not force and tok.get("access_token")
                    and float(tok.get("expires_at") or 0) > time.time()):
                return str(tok["access_token"])
            status, body = self._request(
                "POST", f"{self.auth}/oauth2/token",
                headers={"Authorization": self._basic(),
                         "Content-Type": "application/x-www-form-urlencoded"},
                form={"grant_type": "client_credentials"},
                accept=TOKEN_ACCEPT)
            token = str(body.get("access_token") or "")
            if status != 200 or not token:
                raise TidalError("TIDAL rejected the client credentials — "
                                 "check the app's Client ID/Secret.")
            ttl = float(body.get("expires_in") or TOKEN_TTL_FALLBACK_S)
            self._tokens["client"] = {
                "access_token": token,
                "expires_at": time.time() + max(30.0, ttl - TOKEN_EARLY_S)}
            return token

    def api_get(self, path: str, params: dict | None = None, *,
                access_token: str | None = None):
        """GET {api}{path} with a Bearer token; one auto-retry after a 401
        (client token: re-grant; user token: caller refreshes separately).
        Returns the parsed JSON body."""
        q = dict(params or {})
        q.setdefault("countryCode", self.country)
        url = f"{self.api}{path}?{urllib.parse.urlencode(q)}"
        token = access_token or self.client_token()
        try:
            status, body = self._request(
                "GET", url, headers={"Authorization": f"Bearer {token}"})
        except _AuthRejected:
            if access_token:
                raise
            token = self.client_token(force=True)
            status, body = self._request(
                "GET", url, headers={"Authorization": f"Bearer {token}"})
        return body

    # ── user login (authorization code + PKCE) ─────────────────────────────
    def exchange_code(self, code: str, verifier: str, redirect_uri: str,
                      scope: str = SCOPES) -> dict:
        status, body = self._request(
            "POST", f"{self.auth}/oauth2/token",
            headers={"Authorization": self._basic(),
                     "Content-Type": "application/x-www-form-urlencoded"},
            form={"grant_type": "authorization_code", "code": code,
                  "redirect_uri": redirect_uri, "scope": scope,
                  "code_verifier": verifier, "client_id": self.client_id},
            accept=TOKEN_ACCEPT)
        token = str(body.get("access_token") or "")
        if status != 200 or not token:
            raise TidalError("TIDAL did not accept the login code — ask it "
                             "for a new link and try again.")
        return _user_token_dict(body)

    def refresh_user(self, refresh_token: str) -> dict:
        status, body = self._request(
            "POST", f"{self.auth}/oauth2/token",
            headers={"Authorization": self._basic(),
                     "Content-Type": "application/x-www-form-urlencoded"},
            form={"grant_type": "refresh_token", "refresh_token": refresh_token,
                  "client_id": self.client_id},
            accept=TOKEN_ACCEPT)
        token = str(body.get("access_token") or "")
        if status != 200 or not token:
            raise TidalError("TIDAL refused to refresh the login — "
                             "Disconnect, then Connect again.")
        return _user_token_dict(body, keep_refresh=refresh_token)


class _AuthRejected(Exception):
    """Internal: bearer token rejected (401/403) — caller retries once."""


def _user_token_dict(body: dict, keep_refresh: str = "") -> dict:
    ttl = float(body.get("expires_in") or TOKEN_TTL_FALLBACK_S)
    return {
        "access_token": str(body.get("access_token") or ""),
        "refresh_token": str(body.get("refresh_token") or keep_refresh),
        "expires_at": time.time() + max(30.0, ttl - TOKEN_EARLY_S),
        "scope": str(body.get("scope") or ""),
        "user_id": str(body.get("user_id") or body.get("userId")
                       or (body.get("user") or {}).get("userId") or ""),
    }


def _error_detail(body) -> str:
    """First TIDAL errors[].detail (JSON:API shape), the Spring-problem
    `detail` the auth endpoint answers with ({"detail", "title", "status",
    "instance"} — captured live), or the OAuth plain message."""
    if isinstance(body, dict):
        errs = body.get("errors")
        if isinstance(errs, list) and errs:
            first = errs[0] if isinstance(errs[0], dict) else {}
            return str(first.get("detail") or first.get("title") or "")
        return str(body.get("detail") or body.get("error_description")
                   or body.get("error") or "")
    return ""


# ── catalog mapping (JSON:API → compact rows) ──────────────────────────────

def _index_included(body: dict) -> dict:
    out = {}
    for item in (body.get("included") or []):
        if isinstance(item, dict) and item.get("id") and item.get("type"):
            out[(str(item["type"]), str(item["id"]))] = item
    data = body.get("data")
    if isinstance(data, dict) and data.get("id"):
        out.setdefault((str(data["type"]), str(data["id"])), data)
    return out


def _rel_ids(item: dict, rel: str) -> list[str]:
    entry = (item.get("relationships") or {}).get(rel) or {}
    return [str(x.get("id")) for x in (entry.get("data") or [])
            if isinstance(x, dict) and x.get("id")]


def _names(index: dict, kind_plural: str, ids: list[str]) -> list[str]:
    out = []
    for i in ids:
        obj = index.get((kind_plural, i))
        if obj is None:
            continue
        att = obj.get("attributes") or {}
        name = str(att.get("name") or att.get("title") or "").strip()
        if name:
            out.append(name)
    return out


def _row(kind: str, item: dict, index: dict) -> dict:
    """One compact playable row (docs/API.md 'TIDAL'): never raw JSON:API."""
    att = item.get("attributes") or {}
    item_id = str(item.get("id") or "")
    kind = PLURAL_KIND.get(kind, kind)
    if kind == "artist":
        title = str(att.get("name") or "")
    elif kind == "playlist":
        title = str(att.get("name") or "")
    else:
        title = str(att.get("title") or "")
        version = str(att.get("version") or "").strip()
        if version and kind == "track":
            title = f"{title} ({version})"
    index = index or {}
    artists = _names(index, "artists", _rel_ids(item, "artists"))
    album = ""
    albums = _names(index, "albums", _rel_ids(item, "albums"))
    if albums:
        album = albums[0]
    return {
        "kind": kind,
        "id": item_id,
        "title": title,
        "artists": ", ".join(artists),
        "album": album,
        "duration_s": parse_iso_duration(att.get("duration")),
        "explicit": bool(att.get("explicit")),
        "url": item_url(kind, item_id),
    }


def _is_id(text: str) -> str:
    """'' or the kind for a bare TIDAL id (digits → track, UUID → playlist)."""
    t = str(text or "").strip()
    if DIGIT_ID_RE.match(t):
        return "track"
    if UUID_RE.match(t):
        return "playlist"
    return ""


class TidalHub:
    """Orchestrator: settings merge, token custody, status, login handshake,
    catalogue reads, play resolution. Mirrors SpotifyHub's shape, minus the
    device/player half — playback is a CLIENT tool (docs/API.md hand-off)."""

    def __init__(self, store, events, settings_fn, *,
                 defaults: dict | None = None, on_change=None):
        self.store = store
        self.events = events
        self.settings_fn = settings_fn
        self.defaults = dict(defaults or {})
        self.on_change = on_change
        self._lock = threading.RLock()
        self._client_tokens: dict = {}
        self._quota_until = 0.0

    # ── settings / custody ─────────────────────────────────────────────────
    def settings(self) -> dict:
        return dict(self.settings_fn() or {})

    def configured(self) -> bool:
        return bool(str(self.defaults.get("client_id") or "").strip()
                    and str(self.defaults.get("client_secret") or "").strip())

    def _client(self) -> TidalClient:
        if not self.configured():
            raise TidalNotConfigured(
                "TIDAL is not configured — the owner adds the app's Client "
                "ID and Secret to the hub's .env file.")
        now = time.time()
        if now < self._quota_until:
            raise TidalQuota("TIDAL asked us to slow down — try again in a "
                             "moment.", self._quota_until - now)
        return TidalClient(self.settings(),
                           str(self.defaults.get("client_id") or "").strip(),
                           str(self.defaults.get("client_secret") or "").strip(),
                           self._client_tokens, self._lock)

    def _user_tokens(self) -> dict:
        return dict(self.store.get_json("tidal_user_tokens", {}) or {})

    def _user_access(self, client: TidalClient) -> str:
        """User bearer token, refreshed on the fly; falls back to the cheap
        client-credentials token when nobody is logged in / refresh dies."""
        tok = self._user_tokens()
        if not tok.get("refresh_token"):
            return client.client_token()
        try:
            if float(tok.get("expires_at") or 0) > time.time():
                return str(tok["access_token"])
            with self._lock:
                tok = self._user_tokens()
                if float(tok.get("expires_at") or 0) > time.time():
                    return str(tok["access_token"])
                fresh = client.refresh_user(str(tok.get("refresh_token")))
                self.store.set_json("tidal_user_tokens", fresh)
                return fresh["access_token"]
        except TidalQuota:
            raise
        except TidalError:
            return client.client_token()

    # ── status (booleans/expiry ONLY — never a token) ──────────────────────
    def status(self) -> dict:
        st = self.settings()
        tok = self._user_tokens()
        scope = str(tok.get("scope") or "")
        granted = set(scope.split())
        missing = [s for s in SCOPES.split() if s not in granted] if tok \
            else list(SCOPES.split())
        connected = bool(tok.get("refresh_token"))
        client_cached = bool(
            (self._client_tokens.get("client") or {}).get("access_token")
            and float(self._client_tokens["client"].get("expires_at") or 0)
            > time.time())
        return {
            "configured": self.configured(),
            "connected": connected,
            "connected_as": str(tok.get("connected_as") or ""),
            "country": str(st.get("country") or "GB"),
            "missing_scopes": missing if connected else [],
            "token_expires_at": (float(tok["expires_at"])
                                 if connected and tok.get("expires_at")
                                 else None),
            "client_token_cached": client_cached,
            "quota_backoff_s": max(0.0, self._quota_until - time.time()),
            "default_redirect_uri": DEFAULT_REDIRECT_URI,
            "scopes": list(SCOPES.split()),
        }

    # ── login handshake ────────────────────────────────────────────────────
    def connect_url(self, redirect_uri: str = "") -> dict:
        if not self.configured():
            raise TidalNotConfigured(
                "TIDAL is not configured — the owner adds the app's Client "
                "ID and Secret to the hub's .env file.")
        st = self.settings()
        redirect = (str(redirect_uri or "").strip()
                    or str(st.get("redirect_uri") or "").strip()
                    or DEFAULT_REDIRECT_URI)
        verifier, challenge = make_pkce()
        state = secrets.token_urlsafe(24)
        params = {"response_type": "code",
                  "client_id": str(self.defaults.get("client_id") or ""),
                  "redirect_uri": redirect,
                  "scope": SCOPES,
                  "state": state,
                  "code_challenge": challenge,
                  "code_challenge_method": "S256"}
        login = str(st.get("login_url") or DEFAULT_AUTHORIZE_URL)
        url = f"{login}?{urllib.parse.urlencode(params)}"
        self.store.set_json("tidal_pending", {
            "verifier": verifier, "state": state, "redirect_uri": redirect,
            "created": time.time()})
        return {"url": url, "state": state, "redirect_uri": redirect,
                "expires_in": PENDING_TTL_S}

    def connect(self, payload: dict) -> dict:
        """Finish the login: {code, state?, redirect_uri?} from the loopback
        listener or {paste} from the address bar (docs/SPOTIFY_NOTES.md)."""
        if not self.configured():
            raise TidalNotConfigured(
                "TIDAL is not configured — the owner adds the app's Client "
                "ID and Secret to the hub's .env file.")
        p = dict(payload or {})
        if str(p.get("paste") or "").strip():
            p.update({k: v for k, v in parse_redirect_paste(
                str(p["paste"])).items() if not p.get(k)})
        code = str(p.get("code") or "").strip()
        if not code:
            raise TidalError("A TIDAL login code is required to connect.")
        pending = dict(self.store.get_json("tidal_pending", {}) or {})
        self.store.del_json("tidal_pending")
        if not pending or time.time() - float(pending.get("created") or 0) \
                > PENDING_TTL_S:
            raise TidalError("The TIDAL login was not completed: the link "
                             "expired — ask for a new one.")
        got_state = str(p.get("state") or "").strip()
        if got_state and got_state != str(pending.get("state") or ""):
            raise TidalError("The TIDAL login was not completed: state "
                             "mismatch — ask for a new link.")
        client = self._client()
        tokens = client.exchange_code(
            code, str(pending.get("verifier") or ""),
            str(p.get("redirect_uri") or "").strip()
            or str(pending.get("redirect_uri") or ""))
        # best effort: user.read gives the display name for connected_as
        # (GET /users/{id} for the id the token response carried, if any)
        me_id = str(tokens.get("user_id") or "")
        if me_id:
            try:
                me = client.api_get(f"/users/{urllib.parse.quote(me_id)}", {},
                                    access_token=tokens["access_token"])
                att = (me.get("data") or {}).get("attributes") or {}
                name = str(att.get("displayName") or att.get("name")
                           or att.get("email") or "").strip()
                if name:
                    tokens["connected_as"] = name
            except TidalError:
                pass
        self.store.set_json("tidal_user_tokens", tokens)
        if self.on_change:
            self.on_change()
        return self.status()

    def logout(self) -> dict:
        self.store.del_json("tidal_user_tokens")
        self.store.del_json("tidal_pending")
        if self.on_change:
            self.on_change()
        return self.status()

    # ── catalogue ──────────────────────────────────────────────────────────
    def search(self, query: str, kind: str = "track", limit: int = 5) -> list[dict]:
        kind = str(kind or "track").strip().lower().rstrip("s")
        if kind not in KIND_PLURAL:
            kind = "track"
        query = str(query or "").strip()
        if not query:
            raise TidalError("A search word is required for TIDAL.")
        try:
            return self._search(query, kind, limit)
        except TidalQuota as q:
            self._quota_until = time.time() + q.retry_after
            raise

    def _search(self, query: str, kind: str, limit: int) -> list[dict]:
        client = self._client()
        limit = max(1, min(10, int(limit or 5)))
        body = client.api_get("/searchResults", {
            "filter[query]": query,
            "include": "tracks,albums,artists,playlists"})
        data = body.get("data")
        first = data[0] if isinstance(data, list) and data else (
            data if isinstance(data, dict) else {})
        rel = (first.get("relationships") or {}).get(KIND_PLURAL[kind]) or {}
        index = _index_included(body)
        rows = []
        for ref in (rel.get("data") or [])[:limit]:
            item = index.get((KIND_PLURAL[kind], str(ref.get("id") or "")))
            if item is not None:
                rows.append(_row(kind, item, index))
        # search hits carry no artist/album names (verified live) — enrich
        # the few rows we return with the by-id read that includes them
        for i, row in enumerate(rows):
            if row["kind"] in ("track", "album"):
                try:
                    full = self._fetch_by_id(client, row["kind"], row["id"])
                    rows[i] = {**row, "artists": full["artists"],
                               **({"album": full["album"]}
                                  if full["kind"] == "track" else {})}
                except TidalQuota:
                    raise
                except TidalError:
                    pass
        return rows

    def _fetch_by_id(self, client: TidalClient, kind: str,
                     item_id: str) -> dict:
        kind = PLURAL_KIND.get(kind, kind)
        include = {"track": "artists,albums", "album": "artists",
                   "artist": "", "playlist": ""}[kind]
        params = {}
        if include:
            params["include"] = include
        body = client.api_get(f"/{KIND_PLURAL[kind]}/{urllib.parse.quote(item_id)}",
                              params, access_token=self._user_access(client)
                              if kind == "playlist" else None)
        data = body.get("data")
        item = data[0] if isinstance(data, list) and data else data
        if not isinstance(item, dict) or not item.get("id"):
            raise TidalError(f"TIDAL has no {kind} with id {item_id}.")
        return _row(kind, item, _index_included(body))

    def get(self, kind: str, item_id: str) -> dict:
        kind = str(kind or "").strip().lower().rstrip("s")
        if kind not in KIND_PLURAL:
            raise TidalError(f"Unknown TIDAL kind '{kind}'.")
        item_id = str(item_id or "").strip()
        if not item_id:
            raise TidalError("A TIDAL id is required.")
        try:
            return self._fetch_by_id(self._client(), kind, item_id)
        except TidalQuota as q:
            self._quota_until = time.time() + q.retry_after
            raise

    # ── play resolution (hand-off payload) ─────────────────────────────────
    def resolve_play(self, text: str, kind: str = "") -> dict:
        """query_or_id → one playable row {kind,id,url,title,artist,…}.
        Bare ids fetch directly; anything else takes the best search hit."""
        text = str(text or "").strip()
        if not text:
            raise TidalError("What should I play on TIDAL?")
        kind = str(kind or "").strip().lower().rstrip("s")
        if kind and kind not in KIND_PLURAL:
            raise TidalError(f"Unknown TIDAL kind '{kind}'.")
        if DIGIT_ID_RE.match(text) and kind in ("", "track", "album",
                                                "artist"):
            return self.get(kind or "track", text)
        if UUID_RE.match(text) and kind in ("", "playlist"):
            return self.get("playlist", text)
        rows = self.search(text, kind or "track", limit=3)
        if not rows:
            raise TidalError(f"TIDAL found nothing for “{text}”.")
        row = dict(rows[0])
        row["alternatives"] = [f"{r['title']}"
                               for r in rows[1:] if r["title"]]
        return row
