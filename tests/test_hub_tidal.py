"""TIDAL round T1, hub side (docs/ANDROID.md "Tidal", docs/API.md "TIDAL").

Everything runs against tests/fake_tidal.py (one loopback server playing
auth.tidal.com + openapi.tidal.com/v2 with the REAL captured JSON:API
shapes): client-credentials token caching/expiry, search mapping +
enrichment (search hits carry no artist names — the by-id read does),
by-id reads, 401 re-grant / 429 Retry-After back-off / upstream 4xx-5xx →
502 (TidalUpstream — an upstream fault never blames the caller), the REAL
per-endpoint Accept policy (the strict fake 406s a vnd.api+json token POST
and 404s a catalogue GET without it — the blanket-header bug that shipped
green past the old lenient fake), the PKCE login round trip (incl.
paste-back, state mismatch), status
secrecy (no token ever in a GET), tool availability while unconfigured,
and the tidal_play client hand-off with and without an online
tidal_play_local — spoken lines never contain a URL. No real network.
"""
import time
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from fake_tidal import CID, SECRET, FakeTidal
from hub.server import create_app
from hub.tidal import (TidalError, TidalNotConfigured, TidalQuota,
                       make_pkce, parse_iso_duration, parse_redirect_paste)
from hub.tools.tidal_tools import build_tidal_specs

REDIRECT = "http://127.0.0.1:8912/callback"
GIRL_ID = "251380837"
PL_ID = "1603d835-2107-42ff-8770-044a6cc47568"


@pytest.fixture
def fake():
    srv = FakeTidal()
    yield srv
    srv.stop()


def make_app(tmp_path, fake, configured=True, name="hubdata"):
    defaults = {}
    if configured:
        defaults = {"client_id": CID, "client_secret": SECRET,
                    "auth_url": fake.base, "api_url": fake.base + "/v2",
                    "login_url": fake.base + "/authorize"}
    app = create_app(tmp_path / name, tidal_defaults=defaults)
    return app, TestClient(app)


@pytest.fixture
def hub_app(tmp_path, fake):
    return make_app(tmp_path, fake)


def seed_user(app, expires_in=3600.0, refresh="REFRESH-1",
              scope="user.read playlists.read collection.read "
                    "entitlements.read playback search.read"):
    app.state.store.set_json("tidal_user_tokens", {
        "access_token": "USER-SEED", "refresh_token": refresh,
        "expires_at": time.time() + expires_in, "scope": scope,
        "user_id": "u-77"})


def specs_by_name(hub, cfg=None, clients=None):
    return {s.name: s for s in build_tidal_specs(hub, cfg, clients)}


class FakeChannel:
    """Stand-in for clients_hub (the Spotify/desktop-tool tests drive
    specs directly with a ctx dict; tidal_play reads ctx['clients'])."""

    def __init__(self, specs=(), dispatch_out=None, records=None):
        self._specs = list(specs)
        self._records = list(records or [])
        self.dispatch_out = dispatch_out or {"ok": True, "result": {}}
        self.dispatched = []

    def online_tool_specs(self):
        return list(self._specs)

    def online_clients(self):
        return list(self._records)

    def dispatch(self, spec, args, needs_approval=False, summary="",
                 wait_seconds=0):
        self.dispatched.append({"spec": spec, "args": args,
                                "needs_approval": needs_approval,
                                "summary": summary})
        return self.dispatch_out


def play_local_spec(default="", client_id="show-1"):
    return SimpleNamespace(name=f"{client_id.split('-')[0]}__tidal_play_local",
                           display="tidal_play_local", risk="act",
                           client_id=client_id, permission_override="",
                           permission_default=default)


def ctx_for(channel, deadline=None):
    ctx = {"clients": channel, "persona": "riko"}
    if deadline:
        ctx["deadline"] = deadline
    return ctx


# ── helpers ────────────────────────────────────────────────────────────────

def test_pkce_pair_and_challenge():
    verifier, challenge = make_pkce()
    import base64, hashlib
    expect = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    assert challenge == expect and verifier != challenge


def test_parse_iso_duration_real_shapes():
    assert parse_iso_duration("PT3M28S") == 208       # the captured track
    assert parse_iso_duration("PT1H2M20S") == 3740    # the captured album
    assert parse_iso_duration("PT1H50M13S") == 6613   # the captured playlist
    assert parse_iso_duration("nonsense") is None
    assert parse_iso_duration(None) is None


def test_parse_redirect_paste_forms():
    got = parse_redirect_paste(f"{REDIRECT}?code=CODE1&state=ST1")
    assert got["code"] == "CODE1" and got["state"] == "ST1"
    assert parse_redirect_paste("code=CODE2&state=ST2")["code"] == "CODE2"
    assert parse_redirect_paste("CODE3")["code"] == "CODE3"
    with pytest.raises(TidalError, match="not completed"):
        parse_redirect_paste(f"{REDIRECT}?error=access_denied")


# ── client-credentials token ───────────────────────────────────────────────

def test_client_token_cached_until_expiry(tmp_path, fake):
    app, _ = make_app(tmp_path, fake)
    hub = app.state.tidal_hub
    rows = hub.search("halo")
    assert rows and rows[0]["title"].startswith("Halo")
    hub.search("halo")
    tokens = fake.requests("POST", "/oauth2/token")
    assert len(tokens) == 1                     # one grant, then cached
    assert tokens[0]["form"]["grant_type"] == "client_credentials"
    assert tokens[0]["auth"].startswith("Basic ")   # Basic client auth


def test_client_token_regrants_after_expiry(tmp_path, fake):
    app, client = make_app(tmp_path, fake)
    hub = app.state.tidal_hub
    hub.search("halo")
    hub.search("halo")
    assert len(fake.requests("POST", "/oauth2/token")) == 1
    # force the cached token past its expiry (expiry-60 discipline)
    hub._client_tokens["client"]["expires_at"] = time.time() - 1
    hub.search("halo")
    assert len(fake.requests("POST", "/oauth2/token")) == 2


# ── search + by-id mapping ─────────────────────────────────────────────────

def test_search_maps_track_rows_from_real_shapes(hub_app, fake):
    app, client = hub_app
    r = client.get("/api/tidal/search", params={"q": "beyonce girl"})
    assert r.status_code == 200
    rows = r.json()["results"]
    assert rows, "search on the real JSON:API shape must return rows"
    row = rows[0]
    assert row["kind"] == "track" and row["id"] == GIRL_ID
    assert row["title"] == "I'M THAT GIRL"
    # artist/album names come from the by-id enrichment (search `included`
    # items carry no relationships — the real API behaves that way)
    assert "Beyonc\u00e9" in row["artists"]
    assert row["album"] == "RENAISSANCE"
    assert row["duration_s"] == 208 and row["explicit"] is True
    assert row["url"] == f"https://tidal.com/tracks/{GIRL_ID}"
    # searchResults carries countryCode + filter[query] (verified live form)
    shot = fake.requests("GET", "/v2/searchResults")[-1]
    assert shot["query"]["countryCode"] == "GB"
    assert shot["query"]["filter[query]"] == "beyonce girl"


def test_search_kinds_and_urls(hub_app):
    app, client = hub_app
    pl = client.get("/api/tidal/search",
                    params={"q": "beyonce summer", "kind": "playlist"}
                    ).json()["results"]
    assert pl and pl[0]["kind"] == "playlist"
    assert pl[0]["id"] == PL_ID
    assert pl[0]["url"] == f"https://tidal.com/playlists/{PL_ID}"
    assert pl[0]["duration_s"] == 6613
    ar = client.get("/api/tidal/search",
                    params={"q": "beyonce", "kind": "artist"}
                    ).json()["results"]
    assert ar and ar[0]["kind"] == "artist"
    assert ar[0]["url"] == "https://tidal.com/artists/1566"


def test_get_by_id_and_id_resolution(hub_app):
    app, client = hub_app
    hub = app.state.tidal_hub
    row = hub.resolve_play(GIRL_ID)
    assert row["kind"] == "track" and row["id"] == GIRL_ID
    assert row["title"] == "I'M THAT GIRL"
    assert "Beyonc\u00e9" in row["artists"]
    row = hub.resolve_play(PL_ID)
    assert row["kind"] == "playlist" and row["id"] == PL_ID
    row = hub.resolve_play("beyonce girl")     # text → best search hit
    assert row["id"] == GIRL_ID and row["url"].startswith("https://")
    with pytest.raises(TidalError):
        hub.resolve_play("999999999")          # digits → direct id → 404
    with pytest.raises(TidalError):
        hub.get("album", "")


# ── error mapping ──────────────────────────────────────────────────────────

def test_401_regrants_client_token_once(hub_app, fake):
    app, client = hub_app
    fake.bad_tokens.add("CLIENT-1")     # first issued token is rejected
    r = client.get("/api/tidal/search", params={"q": "halo"})
    assert r.status_code == 200
    assert len(fake.requests("POST", "/oauth2/token")) == 2


def test_429_respects_retry_after_and_holds_back(hub_app, fake):
    app, client = hub_app
    fake.one_shot("GET", "/v2/searchResults", 429,
                  {"errors": [{"code": "RATE_LIMITED",
                               "detail": "too many requests"}]},
                  {"Retry-After": "7"})
    r = client.get("/api/tidal/search", params={"q": "halo"})
    assert r.status_code == 429
    assert "too many requests" in r.json()["detail"]
    calls_before = len(fake.requests("GET", "/v2/searchResults"))
    r = client.get("/api/tidal/search", params={"q": "halo"})
    assert r.status_code == 429          # plain message, no hammering
    assert len(fake.requests("GET", "/v2/searchResults")) == calls_before


def test_5xx_plain_unavailable(hub_app, fake):
    app, client = hub_app
    fake.one_shot("GET", "/v2/searchResults", 503, {"errors": []})
    r = client.get("/api/tidal/search", params={"q": "halo"})
    assert r.status_code == 502         # upstream fault, not the caller's
    assert "unavailable" in r.json()["detail"]


def test_upstream_406_maps_to_502_not_400(hub_app, fake):
    """An unexpected 4xx TIDAL sends to the HUB (a header/contract fault on
    our side, e.g. the production 406) is an upstream fault: 502 with a
    plain message — never a 400 blaming the caller."""
    app, client = hub_app
    fake.one_shot("GET", "/v2/searchResults", 406,
                  {"detail": "Acceptable representations: "
                             "[application/vnd.api+json].",
                   "instance": "/v2/searchResults", "status": 406,
                   "title": "Not Acceptable"})
    r = client.get("/api/tidal/search", params={"q": "halo"})
    assert r.status_code == 502
    d = r.json()["detail"]
    assert "HTTP 406" in d and "not a problem with your request" in d


def test_search_missing_query_still_422(hub_app):
    app, client = hub_app
    assert client.get("/api/tidal/search").status_code == 422


def test_hub_sends_the_headers_the_real_api_accepts(hub_app, fake):
    """THE regression this whole fake was tightened for: the old hub sent a
    blanket `Accept: application/vnd.api+json`, auth.tidal.com 406'd the
    token POST, and every search died in production while the lenient fake
    stayed green. The strict fake 406s/404s such requests outright; this
    additionally pins what the hub actually put on the wire."""
    app, client = hub_app
    r = client.get("/api/tidal/search", params={"q": "beyonce girl"})
    assert r.status_code == 200
    tokens = fake.requests("POST", "/oauth2/token")
    assert tokens, "the hub never fetched a client token"
    for e in tokens:                     # auth.tidal.com's Accept policy
        assert e["accept"] == "application/json"
        assert "x-www-form-urlencoded" in e["content_type"]
    apis = [e for e in fake.log if e["path"].startswith("/v2/")]
    assert apis, "the hub never called the catalogue API"
    for e in apis:                       # openapi.tidal.com's Accept policy
        assert e["accept"] == "application/vnd.api+json"
        assert not e["content_type"]     # no Content-Type on a GET
    for e in apis:                       # the real search query form
        if e["path"] == "/v2/searchResults":
            assert e["query"]["filter[query]"]
            assert e["query"]["countryCode"]
            assert e["query"]["include"]


def test_fake_enforces_the_real_accept_policy(fake):
    """The fake itself must answer the real API's captured 406/404 bodies,
    so a future blanket-header regression fails the suite, not production."""
    import json as _json

    def call(method, url, headers, data=None):
        req = urllib.request.Request(url, data=data, method=method)
        for k, v in headers.items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, _json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, _json.loads(e.read().decode())

    from fake_tidal import BASIC_OK, REAL_406_TOKEN
    form = urllib.parse.urlencode(
        {"grant_type": "client_credentials"}).encode()
    st, body = call("POST", fake.base + "/oauth2/token",
                    {"Authorization": BASIC_OK,
                     "Content-Type": "application/x-www-form-urlencoded",
                     "Accept": "application/vnd.api+json"}, form)
    assert st == 406 and body == REAL_406_TOKEN      # the production bug
    st, body = call("POST", fake.base + "/oauth2/token",
                    {"Authorization": BASIC_OK,
                     "Content-Type": "application/x-www-form-urlencoded",
                     "Accept": "application/json"}, form)
    assert st == 200 and body["access_token"]
    q = urllib.parse.urlencode({"filter[query]": "halo",
                                "countryCode": "GB",
                                "include": "tracks"})
    for bad in ("application/json", None):           # catalogue side
        h = {"Authorization": "Bearer anything"}
        if bad:
            h["Accept"] = bad
        st, body = call("GET", f"{fake.base}/v2/searchResults?{q}", h)
        assert st == 404 and body["title"] == "Not Found"
        assert "No static resource jsonapi" in body["detail"]
    # wrong search query form (missing include) is refused like the real API
    st, body = call("GET", f"{fake.base}/v2/searchResults?" +
                    urllib.parse.urlencode({"filter[query]": "halo",
                                            "countryCode": "GB"}),
                    {"Authorization": "Bearer anything",
                     "Accept": "application/vnd.api+json"})
    assert st == 400 and body["errors"][0]["code"] == "INVALID_PARAMETER"


# ── login (authorization code + PKCE) ──────────────────────────────────────

def _authorize(client, url):
    with urllib.request.urlopen(url, timeout=10) as resp:
        assert resp.status == 200


def test_login_roundtrip(hub_app, fake):
    app, client = hub_app
    r = client.post("/api/tidal/login", json={})
    assert r.status_code == 200
    info = r.json()
    assert "code_verifier" not in info      # the verifier stays on the hub
    assert f"client_id={CID}" in info["url"]
    assert "code_challenge_method=S256" in info["url"]
    assert info["redirect_uri"] == REDIRECT
    assert info["url"].startswith(fake.base + "/authorize?")
    _authorize(client, info["url"])         # the owner's browser lands here
    assert fake.pending_auth["code_challenge"]
    st = client.post("/api/tidal/callback",
                     json={"code": "CODE-1", "state": info["state"]}).json()
    assert st["connected"] is True
    assert st["connected_as"] == "Owner Person"
    assert st["missing_scopes"] == []
    assert st["token_expires_at"] and st["token_expires_at"] > time.time()
    tok = app.state.store.get_json("tidal_user_tokens", {})
    assert tok["refresh_token"] == "REFRESH-1"
    # the token exchange used the stored verifier against the challenge
    ex = fake.requests("POST", "/oauth2/token")[-1]
    assert ex["form"]["grant_type"] == "authorization_code"
    assert ex["form"]["redirect_uri"] == REDIRECT
    assert "code_verifier" in ex["form"]


def test_login_paste_back(hub_app, fake):
    app, client = hub_app
    info = client.post("/api/tidal/login", json={}).json()
    _authorize(client, info["url"])
    paste = f"{REDIRECT}?code=CODE-2&state={info['state']}"
    st = client.post("/api/tidal/callback", json={"paste": paste}).json()
    assert st["connected"] is True


def test_login_state_mismatch_and_stale(hub_app, fake):
    app, client = hub_app
    info = client.post("/api/tidal/login", json={}).json()
    _authorize(client, info["url"])
    r = client.post("/api/tidal/callback",
                    json={"code": "X", "state": "not-the-state"})
    assert r.status_code == 400
    assert "state mismatch" in r.json()["detail"]
    # handshake is single-use: a second attempt has no pending pair
    r = client.post("/api/tidal/callback",
                    json={"code": "X", "state": info["state"]})
    assert r.status_code == 400
    assert "expired" in r.json()["detail"]


def test_logout_keeps_catalog_working(hub_app, fake):
    app, client = hub_app
    info = client.post("/api/tidal/login", json={}).json()
    _authorize(client, info["url"])
    client.post("/api/tidal/callback",
                json={"code": "CODE-3", "state": info["state"]})
    st = client.post("/api/tidal/logout").json()
    assert st["connected"] is False and st["configured"] is True
    assert client.get("/api/tidal/search",
                      params={"q": "halo"}).status_code == 200


def test_user_token_refresh_on_expiry(hub_app, fake):
    app, client = hub_app
    seed_user(app, expires_in=-10.0)
    row = app.state.tidal_hub.resolve_play(PL_ID)
    assert row["id"] == PL_ID             # read used the refreshed user token
    refreshes = [e for e in fake.requests("POST", "/oauth2/token")
                 if e["form"].get("grant_type") == "refresh_token"]
    assert len(refreshes) == 1
    tok = app.state.store.get_json("tidal_user_tokens", {})
    assert tok["access_token"] != "USER-SEED"


# ── secrecy + settings ─────────────────────────────────────────────────────

def test_status_never_leaks_tokens(hub_app):
    app, client = hub_app
    seed_user(app)
    for path in ("/api/tidal/status", "/api/settings"):
        raw = client.get(path).text
        assert "USER-SEED" not in raw and "REFRESH-1" not in raw
        assert "access_token" not in raw and "refresh_token" not in raw
    st = client.get("/api/tidal/status").json()
    assert st["configured"] and st["connected"]
    assert st["default_redirect_uri"] == REDIRECT
    assert st["country"] == "GB"


def test_unconfigured_everything_says_409(tmp_path, fake):
    app, client = make_app(tmp_path, fake, configured=False)
    st = client.get("/api/tidal/status").json()
    assert st["configured"] is False
    assert client.post("/api/tidal/login", json={}).status_code == 409
    assert client.get("/api/tidal/search",
                      params={"q": "halo"}).status_code == 409


def test_country_setting_roundtrip(hub_app):
    app, client = hub_app
    r = client.put("/api/settings", json={"tidal": {"country": "us"}})
    assert r.status_code == 200
    assert r.json()["tidal"]["country"] == "US"
    assert r.json()["tidal_status"]["country"] == "US"
    shot_seen = client.get("/api/tidal/search", params={"q": "halo"})
    assert shot_seen.status_code == 200
    r = client.put("/api/settings", json={"tidal": {"country": "England"}})
    assert r.status_code == 422
    r = client.post("/api/settings/reset", json={"tidal": True})
    assert r.json()["tidal"]["country"] == "GB"


def test_settings_never_store_secrets(hub_app):
    app, client = hub_app
    r = client.put("/api/settings",
                   json={"tidal": {"client_secret": "sneaky",
                                   "country": "GB"}})
    assert r.status_code == 200
    assert "sneaky" not in r.text
    assert app.state.store.get_json("tidal", {}).get("client_secret") is None


# ── tools ──────────────────────────────────────────────────────────────────

def test_tools_offered_only_when_configured(tmp_path, fake):
    app, client = make_app(tmp_path, fake, configured=False)
    specs = specs_by_name(app.state.tidal_hub)
    assert set(specs) == {"tidal_search", "tidal_play"}
    assert all(not s.available for s in specs.values())
    rows = {t["name"]: t for t in client.get("/api/tools").json()["tools"]}
    assert rows["tidal_search"]["available"] is False
    app2, client2 = make_app(tmp_path, fake, configured=True,
                             name="hubdata2")
    specs = specs_by_name(app2.state.tidal_hub)
    assert all(s.available for s in specs.values())
    rows = {t["name"]: t for t in client2.get("/api/tools").json()["tools"]}
    assert rows["tidal_play"]["available"] is True
    # hub tools default to always; the approval gate rides on the
    # tidal_play_local CLIENT tool (dispatch asks unless the owner set
    # permissions show__tidal_play_local=always — see hand-off tests)
    assert rows["tidal_play"]["permission"] == "always"


def test_tidal_search_tool_no_url_in_spoken_line(hub_app):
    app, client = hub_app
    spec = specs_by_name(app.state.tidal_hub)["tidal_search"]
    out = spec.run({"query": "beyonce girl"})
    assert "http" not in out["line"]
    assert "I'M THAT GIRL" in out["line"]
    assert out["results"][0]["url"].startswith("https://")


def test_tidal_play_offline_player(hub_app):
    app, client = hub_app
    spec = specs_by_name(app.state.tidal_hub)["tidal_play"]
    out = spec.run({"query_or_id": "halo"},
                   ctx_for(FakeChannel(specs=[])))
    assert out["playing"] is False and out["player_online"] is False
    assert "No TIDAL player is online" in out["line"]
    assert "http" not in out["line"]
    assert out["link"] == f"https://tidal.com/tracks/122190815"
    assert out["url"] == out["link"]


def test_tidal_play_hands_off_to_client_tool(hub_app):
    app, client = hub_app
    channel = FakeChannel(specs=[play_local_spec("always")])
    spec = specs_by_name(app.state.tidal_hub, {}, channel)["tidal_play"]
    out = spec.run({"query_or_id": "halo"}, ctx_for(channel))
    assert out["playing"] is True and "http" not in out["line"]
    d = channel.dispatched[0]
    assert d["spec"].display == "tidal_play_local"
    assert set(d["args"]) == {"kind", "id", "url", "title", "artist"}
    assert d["args"]["kind"] == "track"
    assert d["args"]["id"] == "122190815"
    assert d["args"]["title"].startswith("Halo")
    assert "Beyonc\u00e9" in d["args"]["artist"]
    assert d["needs_approval"] is False       # permission_default always
    # default (no owner rule): risk act → the client asks its user
    channel2 = FakeChannel(specs=[play_local_spec("")])
    spec2 = specs_by_name(app.state.tidal_hub, {}, channel2)["tidal_play"]
    spec2.run({"query_or_id": "halo"}, ctx_for(channel2))
    assert channel2.dispatched[0]["needs_approval"] is True


def test_tidal_play_client_failure_says_so(hub_app):
    app, client = hub_app
    channel = FakeChannel(specs=[play_local_spec("always")],
                          dispatch_out={"ok": False, "error": "app not found"})
    spec = specs_by_name(app.state.tidal_hub, {}, channel)["tidal_play"]
    out = spec.run({"query_or_id": GIRL_ID}, ctx_for(channel))
    assert out["playing"] is False and out["player_online"] is True
    assert "did not start" in out["line"] and "http" not in out["line"]


def test_tidal_play_accepts_playlist_uuid(hub_app):
    app, client = hub_app
    channel = FakeChannel(specs=[play_local_spec("always")])
    spec = specs_by_name(app.state.tidal_hub, {}, channel)["tidal_play"]
    out = spec.run({"query_or_id": PL_ID}, ctx_for(channel))
    assert out["playing"] is True
    assert channel.dispatched[0]["args"]["kind"] == "playlist"
    assert channel.dispatched[0]["args"]["id"] == PL_ID


# ── round T3: WHICH device plays (docs/ANDROID.md 'Which device plays') ────

def _two_clients(show_recent=True):
    pc = play_local_spec("always", client_id="pc-1")
    show = play_local_spec("always", client_id="show-1")
    records = [
        {"client_id": "pc-1", "name": "Riko PC", "kind": "desktop",
         "seconds_since_seen": 30.0},
        {"client_id": "show-1", "name": "Kitchen Show", "kind": "android",
         "seconds_since_seen": 5.0 if show_recent else 90.0},
    ]
    return pc, show, records


def _play_with(hub, specs, records=(), source="", args=None):
    channel = FakeChannel(specs=specs, records=records)
    spec = specs_by_name(hub, {}, channel)["tidal_play"]
    ctx = ctx_for(channel)
    if source:
        ctx["source"] = source
    out = spec.run(args or {"query_or_id": "halo"}, ctx)
    return channel, out


def test_tidal_play_targets_the_turns_own_client(hub_app):
    app, _client = hub_app
    pc, show, records = _two_clients()
    # source == the client_id of the device the chat came from; the Show
    # is more recently active, the turn's device still wins
    channel, out = _play_with(app.state.tidal_hub, [show, pc], records,
                              source="pc-1")
    assert channel.dispatched[0]["spec"].client_id == "pc-1"
    assert out["playing"] is True
    assert "Riko PC" in out["line"]           # the result names the device
    assert "http" not in out["line"]
    assert out["device"] == "Riko PC"
    # source == the client KIND matches the same way (desktop chat)
    channel2, _ = _play_with(app.state.tidal_hub, [show, pc], records,
                             source="desktop")
    assert channel2.dispatched[0]["spec"].client_id == "pc-1"
    channel3, _ = _play_with(app.state.tidal_hub, [show, pc], records,
                             source="android")
    assert channel3.dispatched[0]["spec"].client_id == "show-1"


def test_tidal_play_targets_the_named_device(hub_app):
    app, _client = hub_app
    pc, show, records = _two_clients()
    channel, out = _play_with(
        app.state.tidal_hub, [pc, show], records,
        args={"query_or_id": "halo", "device": "my PC"})
    assert channel.dispatched[0]["spec"].client_id == "pc-1"
    assert "Riko PC" in out["line"]
    channel2, _ = _play_with(
        app.state.tidal_hub, [pc, show], records,
        args={"query_or_id": "halo", "device": "on the Show"})
    assert channel2.dispatched[0]["spec"].client_id == "show-1"
    # the turn's own device still outranks a nameless request
    channel3, _ = _play_with(app.state.tidal_hub, [pc, show], records,
                             source="show-1")
    assert channel3.dispatched[0]["spec"].client_id == "show-1"
    # round MA1b: a NAMED device outranks the asking client, both ways
    channel4, out4 = _play_with(
        app.state.tidal_hub, [pc, show], records, source="pc-1",
        args={"query_or_id": "halo", "device": "on the Show"})
    assert channel4.dispatched[0]["spec"].client_id == "show-1"
    assert "Kitchen Show" in out4["line"]
    channel5, _ = _play_with(
        app.state.tidal_hub, [pc, show], records, source="show-1",
        args={"query_or_id": "halo", "device": "my PC"})
    assert channel5.dispatched[0]["spec"].client_id == "pc-1"
    # a named device that matches nobody falls back to the asking client
    channel6, _ = _play_with(
        app.state.tidal_hub, [pc, show], records, source="pc-1",
        args={"query_or_id": "halo", "device": "the TV"})
    assert channel6.dispatched[0]["spec"].client_id == "pc-1"


def test_tidal_play_falls_back_to_most_recent_then_first(hub_app):
    app, _client = hub_app
    pc, show, records = _two_clients()
    channel, out = _play_with(app.state.tidal_hub, [pc, show], records)
    assert channel.dispatched[0]["spec"].client_id == "show-1"  # most active
    pc2, show2, records2 = _two_clients(show_recent=False)
    channel2, _ = _play_with(app.state.tidal_hub, [pc2, show2], records2)
    assert channel2.dispatched[0]["spec"].client_id == "pc-1"
    # a channel without online_clients (old double): registration order wins
    channel3, out3 = _play_with(app.state.tidal_hub, [pc, show])
    assert channel3.dispatched[0]["spec"].client_id == "pc-1"
    assert out3["playing"] is True
    # a named device that is OFFLINE falls through the chain, it never fails
    channel4, out4 = _play_with(
        app.state.tidal_hub, [pc, show], records,
        args={"query_or_id": "halo", "device": "the TV"})
    assert channel4.dispatched[0]["spec"].client_id == "show-1"
    assert out4["playing"] is True


def test_tidal_play_spec_offers_the_device_argument(hub_app):
    app, _client = hub_app
    spec = specs_by_name(app.state.tidal_hub)["tidal_play"]
    props = spec.parameters["properties"]
    assert "device" in props and spec.parameters["required"] == ["query_or_id"]
    assert "device" in spec.description.lower()


# ── round T2: per-device music default (owner 2026-12-01: "make TIDAL the
#    default, on the Show, for music") — registration prefs + the one-line
#    VOLATILE prompt hint (docs/API.md "Client tool channel") ───────────────

def test_register_prefs_round_trip_and_sanitizing(tmp_path):
    from hub.clients import ClientHub  # here for the whitelist, not the import
    del ClientHub
    app = create_app(tmp_path / "hubprefs")
    c = TestClient(app)
    r = c.post("/api/clients/show1/register", json={
        "name": "Echo Show", "kind": "android",
        "tools": [{"name": "tidal_play_local", "risk": "act",
                   "permission_default": "always"}],
        "prefs": {"music_default": "tidal", "unknown_key": 42}})
    assert r.status_code in (200, 201), r.text
    row = next(x for x in c.get("/api/clients").json()["clients"]
               if x["client_id"] == "show1")
    assert row["prefs"] == {"music_default": "tidal"}
    # an unknown service value is dropped, never a failed registration
    c.post("/api/clients/show1/register", json={
        "name": "Echo Show", "kind": "android", "tools": [],
        "prefs": {"music_default": "apple-music"}})
    row = next(x for x in c.get("/api/clients").json()["clients"]
               if x["client_id"] == "show1")
    assert row["prefs"] == {}
    # a non-dict prefs object is tolerated too
    r = c.post("/api/clients/show1/register", json={
        "name": "Echo Show", "kind": "android", "tools": [],
        "prefs": "tidal"})
    assert r.status_code in (200, 201), r.text
    # no prefs at all = {} (a client that never speaks of prefs)
    c.post("/api/clients/show1/register", json={
        "name": "Echo Show", "kind": "android", "tools": []})
    row = next(x for x in c.get("/api/clients").json()["clients"]
               if x["client_id"] == "show1")
    assert row["prefs"] == {}


def test_client_prefs_matches_kind_and_client_id():
    from hub.clients import ClientHub
    ch = ClientHub()
    ch.register("show1", "Echo Show", "android", [],
                prefs={"music_default": "tidal"})
    assert ch.client_prefs("android") == {"music_default": "tidal"}
    assert ch.client_prefs("SHOW1") == {"music_default": "tidal"}
    assert ch.client_prefs("desktop") == {}    # another device's turn
    assert ch.client_prefs("") == {}           # source-less turn
    assert ch.client_prefs("web") == {}        # unmatched source


def test_music_default_prompt_only_when_tidal_is_playable():
    from hub.tools.registry import music_default_prompt
    tidal = {"music_default": "tidal"}
    both = ["spotify_play", "tidal_play", "android__tidal_play_local"]
    line = music_default_prompt(tidal, both)
    assert "TIDAL" in line and "Spotify" in line
    assert "http" not in line
    assert music_default_prompt({}, both) == ""
    assert music_default_prompt({"music_default": "spotify"}, both) == ""
    assert music_default_prompt(tidal, None) == ""
    # tidal_play gated out of the turn (no music ask): no hint either
    assert music_default_prompt(
        tidal, ["android__tidal_play_local", "get_time"]) == ""
    # no online TIDAL player: pointing at TIDAL would strand the turn
    assert music_default_prompt(tidal, ["tidal_play", "spotify_play"]) == ""
    # the desktop's player counts for a desktop-sourced turn
    assert "TIDAL" in music_default_prompt(
        tidal, ["tidal_play", "desktop__tidal_play_local"])
