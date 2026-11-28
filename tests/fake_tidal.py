"""In-repo fake TIDAL (docs/ANDROID.md T1 tests): ONE loopback HTTP server
playing both roles — auth.tidal.com (POST /oauth2/token, GET /authorize) and
openapi.tidal.com/v2 (searchResults, tracks, albums, playlists, artists,
users). Tests point the hub's tidal.auth_url / tidal.api_url /
tidal.login_url settings at it; no real network is ever touched.

Catalogue fixtures are copied from the REAL captured responses
(/tracks/251380837 JSON:API + the /searchResults search capture, 2026-11-28):
the search `included` items carry NO relationships (real behaviour — artist
names must come from the by-id read), by-id `data` items DO carry them, and
durations are ISO-8601 strings.

Programmable: `one_shot(method, path, status, body, headers)` queues a single
canned response (e.g. 429 with Retry-After); `.token_error`, `.bad_tokens`
(401 for these bearer tokens), `.expect_basic`, `.codes` (accepted login
codes), `.granted_scope`. Every request lands in `.log` as
{method, path, query, form, json, auth, accept, content_type}. No real
tokens/credentials here.

STRICT, like the real API (rules captured live 2026-11-28 — the old hub
sent one blanket `Accept: application/vnd.api+json` for everything and the
suite stayed green while production searched 406'd):
* `POST /oauth2/token` answers 406 (REAL_406_TOKEN below) for any Accept
  that is not `application/json` (absent Accept is fine — that is exactly
  what the real endpoint answered 200 to), and 400 without the
  x-www-form-urlencoded Content-Type its form parsing depends on.
* every `GET /v2/...` answers the real 404 "No static resource jsonapi/…"
  unless Accept is exactly `application/vnd.api+json`.
* the search form is enforced: `filter[query]`, `countryCode` and
  `include` are all required.
"""
from __future__ import annotations

import base64
import hashlib
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CID = "tidalclientid"
SECRET = "tidalsecret"
BASIC_OK = "Basic " + base64.b64encode(f"{CID}:{SECRET}".encode()).decode()

# Real error bodies (captured live 2026-11-28) the fake mirrors verbatim:
# POST /v1/oauth2/token with an Accept the endpoint won't negotiate
REAL_406_TOKEN = {"detail": "Acceptable representations: [application/json].",
                  "instance": "/v1/oauth2/token", "status": 406,
                  "title": "Not Acceptable"}
API_ACCEPT = "application/vnd.api+json"


def real_404_no_static(path: str) -> dict:
    """openapi.tidal.com/v2 with an Accept that is not exactly
    application/vnd.api+json (captured live)."""
    return {"detail": f"No static resource jsonapi{path}.",
            "instance": f"/jsonapi{path}", "status": 404,
            "title": "Not Found"}

# ── real-shape catalog fixtures (from the live captures) ───────────────────
TRACK_GIRL = {
    "id": "251380837", "type": "tracks", "title": "I'M THAT GIRL",
    "version": None, "isrc": "USSM12209515", "duration": "PT3M28S",
    "explicit": True, "popularity": 0.415, "artists": ["1566"],
    "albums": ["251380836"],
}
TRACK_HALO = {
    "id": "122190815", "type": "tracks", "title": "Halo",
    "version": "Live Version", "isrc": "USCY11359101", "duration": "PT4M49S",
    "explicit": False, "popularity": 0.611, "artists": ["1566"],
    "albums": ["117062793"],
}
ALBUM_RENAISSANCE = {
    "id": "251380836", "type": "albums", "title": "RENAISSANCE",
    "duration": "PT1H2M20S", "explicit": True, "numberOfItems": 16,
    "releaseDate": "2022-07-29", "albumType": "ALBUM",
    "artists": ["1566"],
}
ALBUM_IVY = {
    "id": "117062793", "type": "albums", "title": "4 (Live)\u00b2",
    "duration": "PT1H45M2S", "explicit": False, "numberOfItems": 13,
    "releaseDate": "2013-02-04", "albumType": "ALBUM",
    "artists": ["1566"],
}
PLAYLIST_DROP = {
    "id": "1603d835-2107-42ff-8770-044a6cc47568", "type": "playlists",
    "name": "Beyonc\u00e9: Drop It For Summer",
    "description": "Some of Beyonc\u00e9's favorite dance songs.",
    "duration": "PT1H50M13S", "numberOfItems": 29, "numberOfTrackItems": 29,
}
ARTIST_BEY = {
    "id": "1566", "type": "artists", "name": "Beyonc\u00e9",
    "popularity": 0.958, "numberOfFollowers": 1918197,
}
CATALOG = {
    "tracks": [TRACK_GIRL, TRACK_HALO],
    "albums": [ALBUM_RENAISSANCE, ALBUM_IVY],
    "playlists": [PLAYLIST_DROP],
    "artists": [ARTIST_BEY],
}


def _compact(word) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKD", str(word or "")).casefold()
    return "".join(c for c in s if c.isalnum())


def _api_item(fix: dict, *, with_relationships: bool) -> dict:
    """Render one fixture as a JSON:API resource in the REAL two shapes:
    by-id `data` carries relationships, search `included` does not."""
    kind = fix["type"]
    att = {k: v for k, v in fix.items()
           if k not in ("id", "type", "artists", "albums")}
    if kind == "tracks":
        att["accessType"] = "PUBLIC"
        att["availability"] = ["STREAM", "DJ"]
        att["externalLinks"] = [{
            "href": f"https://tidal.com/browse/track/{fix['id']}",
            "meta": {"type": "TIDAL_SHARING"}}]
    elif kind == "albums":
        att["type"] = att.get("albumType", "ALBUM")
        att["externalLinks"] = [{
            "href": f"https://tidal.com/browse/album/{fix['id']}",
            "meta": {"type": "TIDAL_SHARING"}}]
    elif kind == "playlists":
        att["bounded"] = True
        att["numberOfVideoItems"] = 0
        att["externalLinks"] = [{
            "href": f"https://tidal.com/playlist/{fix['id']}",
            "meta": {"type": "TIDAL_SHARING"}}]
    else:
        att["externalLinks"] = [{
            "href": f"https://tidal.com/browse/artist/{fix['id']}",
            "meta": {"type": "TIDAL_SHARING"}}]
    item = {"id": str(fix["id"]), "type": kind, "attributes": att}
    if with_relationships:
        rels = {}
        for key in ("artists", "albums"):
            ids = fix.get(key) or []
            plural = key
            if ids:
                rels[plural] = {
                    "data": [{"id": str(i), "type": plural} for i in ids],
                    "links": {"self": f"/{kind}/{fix['id']}/relationships/"
                                      f"{plural}?countryCode=GB"}}
        item["relationships"] = rels
    return item


def _find(kind: str, item_id: str):
    for fix in CATALOG.get(kind, []):
        if str(fix["id"]) == str(item_id):
            return fix
    return None


def _matches(query: str, fix: dict) -> bool:
    hay = " ".join(str(fix.get(k) or "") for k in
                   ("title", "name", "description", "version"))
    # artist names participate so 'beyonce' hits tracks/albums/playlists
    for aid in fix.get("artists") or []:
        a = _find("artists", aid)
        if a:
            hay += " " + str(a.get("name") or "")
    h = _compact(hay)
    words = [w for w in (_compact(t) for t in str(query or "").split()) if w]
    return all(w in h for w in words) if words else False


class _Handler(BaseHTTPRequestHandler):
    def _owner(self):
        return self.server.fake

    def _record(self, body_raw):
        fake = self._owner()
        parsed = urllib.parse.urlsplit(self.path)
        entry = {"method": self.command, "path": parsed.path,
                 "query": dict(urllib.parse.parse_qsl(parsed.query)),
                 "form": {}, "json": None,
                 "auth": self.headers.get("Authorization", ""),
                 "accept": self.headers.get("Accept", ""),
                 "content_type": self.headers.get("Content-Type", "")}
        if body_raw:
            if "application/x-www-form-urlencoded" in (
                    self.headers.get("Content-Type") or ""):
                entry["form"] = dict(urllib.parse.parse_qsl(body_raw.decode()))
            else:
                try:
                    entry["json"] = json.loads(body_raw.decode())
                except ValueError:
                    pass
        fake.log.append(entry)
        return parsed

    def _respond(self, status, body, headers=None):
        payload = b"" if body is None else (
            body if isinstance(body, bytes) else json.dumps(body).encode())
        self.send_response(status)
        if payload:
            self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, str(v))
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def _dispatch(self, body_raw):
        fake = self._owner()
        parsed = self._record(body_raw)
        shot = fake.take_shot(self.command, parsed.path)
        if shot is not None:
            status, body, headers = shot
            return self._respond(status, body, headers)
        return fake.route(self.command, parsed.path,
                          fake.log[-1]["query"], fake.log[-1],
                          self._respond)

    def do_GET(self):
        self._dispatch(b"")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self._dispatch(self.rfile.read(length) if length else b"")

    do_PUT = do_POST
    do_DELETE = do_POST

    def log_message(self, format, *args):
        pass


class FakeTidal:
    """Programmable state + server. The hub settings point auth_url=base,
    api_url=base+'/v2', login_url=base+'/authorize' at it."""

    def __init__(self):
        self.log: list[dict] = []
        self._shots: dict[tuple[str, str], list] = {}
        self._n = 0
        self.expect_basic = BASIC_OK      # False to disable the check
        self.token_error = None           # (status, body) for /oauth2/token
        self.bad_tokens: set[str] = set()  # bearer tokens answered 401
        self.codes: set[str] | None = None  # accepted login codes (None=all)
        self.granted_scope = ("user.read playlists.read collection.read "
                              "entitlements.read playback search.read")
        self.pending_auth = None          # {challenge,state,...} from /authorize
        self.refresh_fails = False
        self.me = {"displayName": "Owner Person", "email": "owner@example.test"}
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.server.fake = self
        self.server.daemon_threads = True
        self._thread = threading.Thread(target=self.server.serve_forever,
                                        daemon=True)
        self._thread.start()

    @property
    def base(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # -- programmability ----------------------------------------------------
    def one_shot(self, method: str, path: str, status: int, body=None,
                 headers=None) -> None:
        self._shots.setdefault((method, path), []).append(
            (status, body, headers or {}))

    def take_shot(self, method, path):
        queue = self._shots.get((method, path))
        return queue.pop(0) if queue else None

    def requests(self, method=None, path=None) -> list[dict]:
        return [e for e in self.log
                if (method is None or e["method"] == method)
                and (path is None or e["path"] == path)]

    # -- routing ------------------------------------------------------------
    def route(self, method, path, query, entry, respond):
        if method == "POST" and path == "/oauth2/token":
            # real Accept policy (captured live): anything but
            # application/json (or none) is a hard 406; the form body needs
            # its urlencoded Content-Type.
            accept = (entry.get("accept") or "").split(";")[0].strip()
            if accept and accept != "application/json":
                return respond(406, REAL_406_TOKEN)
            if "application/x-www-form-urlencoded" not in (
                    entry.get("content_type") or ""):
                return respond(400, {"error": "invalid_request",
                                     "error_description":
                                     "form body must be "
                                     "application/x-www-form-urlencoded"})
            return self._token(entry, respond)
        if method == "GET" and path == "/authorize":
            self.pending_auth = dict(query)
            return respond(200, {"ok": True})   # owner's browser, unused
        if method == "GET" and path.startswith("/v2/"):
            # the catalogue API routes on Accept: not exactly
            # application/vnd.api+json → the real 404 "No static resource"
            if (entry.get("accept") or "") != API_ACCEPT:
                return respond(404, real_404_no_static(path[len("/v2"):]))
            return self._api(path[len("/v2"):], query, entry, respond)
        return respond(404, {"errors": [{"code": "NOT_FOUND",
                                         "detail": f"no route {path}"}]})

    def _token(self, entry, respond):
        if self.token_error is not None:
            status, body = self.token_error
            return respond(status, body)
        if self.expect_basic and entry["auth"] != self.expect_basic:
            return respond(400, {"errors": [{"code": "INVALID_CLIENT",
                                             "detail": "bad client auth"}]})
        form = entry["form"]
        grant = form.get("grant_type")
        if grant == "client_credentials":
            self._n += 1
            return respond(200, {"access_token": f"CLIENT-{self._n}",
                                 "expires_in": 3600, "scope": "",
                                 "token_type": "Bearer"})
        if grant == "authorization_code":
            code = form.get("code") or ""
            if self.codes is not None and code not in self.codes:
                return respond(400, {"errors": [{"code": "INVALID_GRANT",
                                                 "detail": "unknown code"}]})
            pending = self.pending_auth or {}
            verifier = form.get("code_verifier") or ""
            digest = hashlib.sha256(verifier.encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=")
            if verifier and challenge.decode() != pending.get("code_challenge"):
                return respond(400, {"errors": [{"code": "INVALID_GRANT",
                                                 "detail": "bad verifier"}]})
            self._n += 1
            return respond(200, {"access_token": f"USER-{self._n}",
                                 "refresh_token": "REFRESH-1",
                                 "expires_in": 3600,
                                 "scope": self.granted_scope,
                                 "token_type": "Bearer",
                                 "user_id": "u-77"})
        if grant == "refresh_token":
            if self.refresh_fails or form.get("refresh_token") != "REFRESH-1":
                return respond(400, {"errors": [{"code": "INVALID_GRANT",
                                                 "detail": "bad refresh"}]})
            self._n += 1
            return respond(200, {"access_token": f"USER-{self._n}",
                                 "refresh_token": "REFRESH-2",
                                 "expires_in": 3600,
                                 "scope": self.granted_scope,
                                 "token_type": "Bearer"})
        return respond(400, {"errors": [{"code": "UNSUPPORTED_GRANT",
                                         "detail": grant or "no grant"}]})

    def _check_bearer(self, entry, respond):
        auth = entry["auth"] or ""
        token = auth[7:] if auth.startswith("Bearer ") else ""
        if not token or token in self.bad_tokens:
            respond(401, {"errors": [{"code": "UNAUTHORIZED",
                                      "detail": "token rejected"}]})
            return False
        return True

    def _api(self, path, query, entry, respond):
        if not self._check_bearer(entry, respond):
            return
        if path == "/searchResults":
            return self._search(query, respond)
        for kind in ("tracks", "albums", "playlists", "artists"):
            prefix = f"/{kind}/"
            if path.startswith(prefix):
                item_id = urllib.parse.unquote(path[len(prefix):])
                if "/" in item_id:            # relationships sub-path
                    return self._not_found(respond, item_id)
                fix = _find(kind, item_id)
                if fix is None:
                    return self._not_found(respond, item_id)
                inc = []
                wanted = {w.strip() for w in
                          (query.get("include") or "").split(",") if w.strip()}
                for key in ("artists", "albums"):
                    if key in wanted:
                        for aid in fix.get(key) or []:
                            other = _find(key, aid)
                            if other:
                                inc.append(_api_item(other,
                                                     with_relationships=True))
                body = {"data": _api_item(fix, with_relationships=True),
                        "links": {"self": f"/{kind}/{item_id}"}}
                if inc:
                    body["included"] = inc
                return respond(200, body)
        if path.startswith("/users/"):
            return respond(200, {"data": {"id": path[len("/users/"):],
                                          "type": "users",
                                          "attributes": dict(self.me)}})
        return self._not_found(respond, path)

    def _not_found(self, respond, what):
        return respond(404, {"errors": [{"code": "INVALID_RESOURCE_ID",
                                         "detail": f"no resource {what}",
                                         "source": {"pointer": "/data/id"}}]})

    def _search(self, query, respond):
        if "filter[query]" not in query:
            return respond(400, {"errors": [{"code": "INVALID_PARAMETER",
                                             "detail": "filter[query] is "
                                             "required"}]})
        if not query.get("countryCode"):
            return respond(400, {"errors": [{"code": "INVALID_PARAMETER",
                                             "detail": "countryCode is "
                                             "required"}]})
        if not query.get("include"):
            return respond(400, {"errors": [{"code": "INVALID_PARAMETER",
                                             "detail": "include is "
                                             "required"}]})
        q = query["filter[query]"]
        wanted = {w.strip() for w in
                  (query.get("include") or "").split(",") if w.strip()}
        hits = {kind: [f for f in fixes if _matches(q, f)]
                for kind, fixes in CATALOG.items()}
        rels, included = {}, []
        for kind, rows in hits.items():
            rels[kind] = {"data": [{"id": str(f["id"]), "type": kind}
                                   for f in rows],
                          "links": {"self": f"/searchResults/rel/{kind}"}}
            if kind in wanted:
                included.extend(_api_item(f, with_relationships=False)
                                for f in rows)
        body = {"data": [{"id": "sr-1", "type": "searchResults",
                          "attributes": {"query": q,
                                         "trackingId": "track-me"}}],
                "included": included,
                "links": {"self": "/searchResults"}}
        body["data"][0]["relationships"] = rels
        return respond(200, body)
