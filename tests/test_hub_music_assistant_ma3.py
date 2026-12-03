"""Round MA3 hub (docs/MUSIC_ASSISTANT.md "MA3 hub"): favourite playlists
+ cover proxy, play-a-playlist with shuffle, MA players with now-playing +
art proxy, queue transfer and control.

The fake HA is rebuilt from the REAL captures (tests/fake_ha_music_
assistant.py "Round MA3"). Security proofs: the token only ever reaches
the HA fake; the CDN stand-in sees no Authorization header; a foreign host
sees no request at all; non-listed playlists / non-MA entities 404 on the
data AND the proxy routes.
"""
import pytest
from fastapi.testclient import TestClient

from fake_ha_music_assistant import (ENTRY_ID, FAKE_TOKEN, JPEG,
                                     FakeHAMusicAssistant, FakeImageHost, ForeignHost,
                                     favourite_playlists)
from hub import music_assistant_panel as pan
from hub.server import create_app

H = {"Authorization": "Bearer hubkey"}
SHOW = "media_player.riko_show"
STICK = "media_player.streaming_stick_2"
SHOW_REG = {"name": "Kitchen Show", "kind": "android", "tools": [],
            "music_player": {"kind": "sendspin", "name": "Riko Show"}}


@pytest.fixture(autouse=True)
def _no_env_ha(monkeypatch):
    monkeypatch.delenv("RIKO_HA_URL", raising=False)
    monkeypatch.delenv("RIKO_HA_TOKEN", raising=False)


@pytest.fixture
def env(tmp_path):
    ha, cdn, foreign = FakeHAMusicAssistant(), FakeImageHost(), ForeignHost()
    ha.library["playlist"] = favourite_playlists(cdn.url) + [
        # a favourite whose cover sits on a foreign host: listed, no image
        {"media_type": "playlist", "uri": "library://playlist/50",
         "name": "Elsewhere", "version": "",
         "image": f"{foreign.url}/images/x/1080x1080.jpg",
         "favorite": True, "explicit": None},
        # in the library, NOT a favourite
        {"media_type": "playlist", "uri": "library://playlist/99",
         "name": "Secret Mix", "version": "",
         "image": f"{cdn.url}/images/s/1080x1080.jpg",
         "favorite": False, "explicit": None}]
    show = ha.find(SHOW)["attributes"]
    show["entity_picture_local"] = (f"/api/media_player_proxy/{SHOW}"
                                    "?token=mediatok&cache=abc")
    show["entity_picture"] = f"{foreign.url}/imageproxy/abc?size=512&fmt=jpg"
    app = create_app(tmp_path / "hub", api_key="hubkey",
                     mcp_defaults={"ha_url": ha.url, "ha_token": FAKE_TOKEN})
    app.state.music_assistant.sleep = lambda s: None
    app.state.ma_panel.cdn_origin = cdn.url
    c = TestClient(app)
    assert c.post("/api/clients/show-1/register", json=SHOW_REG,
                  headers=H).status_code == 200
    yield {"ha": ha, "cdn": cdn, "foreign": foreign, "app": app, "c": c,
           "dir": tmp_path / "hub"}
    for s in (ha, cdn, foreign):
        s.stop()


def svc(ha, service=None):
    return [s for s in ha.services if service is None
            or s["service"] == service]


def assert_token_safe(env, *responses):
    """The token went to the HA fake only; never to the CDN/foreign host,
    never into a response."""
    assert all(not r["auth"] for r in env["cdn"].requests)
    assert env["foreign"].requests == []
    for r in responses:
        assert FAKE_TOKEN not in r.text


# ── pure helpers ──────────────────────────────────────────────────────────
def test_helpers():
    assert pan.playlist_id_for("library://playlist/13") == "13"
    hid = pan.playlist_id_for("tidal--x://playlist/abc")
    assert hid.startswith("h") and len(hid) == 11
    assert pan.PLAYLIST_ID_RE.match(hid)
    real = ("https://resources.tidal.com/images/15f9bc95/d839/4598/9921/"
            "3f52424cddf4/1080x1080.jpg")
    assert pan.smaller_cdn_url(real).endswith("/320x320.jpg")
    assert pan.smaller_cdn_url(real.replace("1080x1080", "160x160")) \
        .endswith("/160x160.jpg")
    assert pan.smaller_cdn_url(real.replace("1080x1080", "1080x720")) \
        .endswith("/1080x720.jpg")
    cdn = pan.TIDAL_CDN
    assert pan.same_origin(real, cdn)
    for bad in ("http://resources.tidal.com/x.jpg",
                "https://resources.tidal.com.example.com/x.jpg",
                "https://user@resources.tidal.com/x.jpg",
                "https://resources.tidal.com:444/x.jpg",
                "//resources.tidal.com/x.jpg", "", None):
        assert not pan.same_origin(bad, cdn), bad
    assert pan.safe_relative("/api/media_player_proxy/media_player.a?x=1")
    for bad in ("api/x", "//192.0.2.5/api/x", "/api/../x", "/api/x\\y",
                "/api/a@b", "/local/x", "http://192.0.2.10:8095/imageproxy/a"):
        assert pan.safe_relative(bad) is None, bad
    p = pan.MaPanel(None)
    assert p.cover_source(real) == ("cdn", real)
    assert p.cover_source("http://192.0.2.10:8095/imageproxy/a") is None
    # player art: entity_picture_local first, absolute MA url only on MA's
    # own advertised origin
    attrs = {"entity_picture_local": "/api/media_player_proxy/m.a?t=1",
             "entity_picture": "http://192.0.2.10:8095/imageproxy/h?size=512"}
    assert p.art_source(attrs) == ("ha", attrs["entity_picture_local"])
    only_abs = {"entity_picture": attrs["entity_picture"]}
    assert p.art_source(only_abs) is None
    p.ma_origin = "http://192.0.2.10:8095"
    assert p.art_source(only_abs) == ("ma", attrs["entity_picture"])
    assert p.art_source({"entity_picture":
                         "http://192.0.2.11:8095/imageproxy/h"}) is None


# ── auth ──────────────────────────────────────────────────────────────────
def test_every_route_needs_the_hub_key(env):
    c = env["c"]
    for path in ("/api/music-assistant/playlists",
                 "/api/music-assistant/playlists/13/image",
                 "/api/music-assistant/players",
                 f"/api/music-assistant/players/{SHOW}/art"):
        assert c.get(path).status_code == 401, path
    for path in ("/api/music-assistant/play", "/api/music-assistant/transfer",
                 "/api/music-assistant/control"):
        assert c.post(path, json={}).status_code == 401, path
    assert svc(env["ha"]) == []


# ── playlists + cover proxy ───────────────────────────────────────────────
def test_favourite_playlists_list_and_cache(env):
    c, ha = env["c"], env["ha"]
    r = c.get("/api/music-assistant/playlists?favorite=1", headers=H)
    assert r.status_code == 200
    pls = r.json()["playlists"]
    assert len(pls) == 8                       # 7 real + "Elsewhere"
    assert pls[0] == {"id": "13", "uri": "library://playlist/13",
                      "name": "Anime", "has_image": True}
    assert all(set(p) == {"id", "uri", "name", "has_image"} for p in pls)
    by = {p["name"]: p for p in pls}
    assert by["Elsewhere"]["has_image"] is False      # foreign cover host
    assert "Secret Mix" not in by                      # not a favourite
    calls = svc(ha, "get_library")
    assert len(calls) == 1
    assert calls[0]["data"] == {"config_entry_id": ENTRY_ID,
                                "media_type": "playlist", "favorite": True,
                                "limit": 50}
    assert calls[0]["query"] == "return_response"
    # cached (~2 min): no second get_library
    c.get("/api/music-assistant/playlists", headers=H)
    assert len(svc(ha, "get_library")) == 1
    # the whole library on request
    allp = c.get("/api/music-assistant/playlists?favorite=0",
                 headers=H).json()["playlists"]
    assert "Secret Mix" in {p["name"] for p in allp}
    assert "favorite" not in svc(ha, "get_library")[-1]["data"]
    assert_token_safe(env, r)


def test_playlist_cover_proxy_cdn_without_token(env):
    c, cdn = env["c"], env["cdn"]
    c.get("/api/music-assistant/playlists", headers=H)
    r = c.get("/api/music-assistant/playlists/13/image", headers=H)
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.content == JPEG
    assert len(cdn.requests) == 1
    assert cdn.requests[0]["path"].endswith("/320x320.jpg")   # smaller ask
    assert cdn.requests[0]["auth"] == "" and cdn.requests[0]["cookie"] == ""
    # short cache: no second CDN fetch
    assert c.get("/api/music-assistant/playlists/13/image",
                 headers=H).status_code == 200
    assert len(cdn.requests) == 1
    # the 320 variant missing → the original size
    pid = "21"
    small = [p for p in favourite_playlists(cdn.url) if p["uri"].endswith(
        "/" + pid)][0]["image"].replace(cdn.url, "")
    cdn.responses[small.replace("1080x1080", "320x320")] = (
        404, "text/plain", b"nope", {})
    r = c.get(f"/api/music-assistant/playlists/{pid}/image", headers=H)
    assert r.status_code == 200
    assert [q["path"] for q in cdn.requests[-2:]] == [
        small.replace("1080x1080", "320x320"), small]
    assert_token_safe(env, r)


def test_cover_proxy_allowlist(env):
    c, ha = env["c"], env["ha"]
    c.get("/api/music-assistant/playlists", headers=H)
    for pid in ("99",       # in the library but not in the favourites list
                "50",       # listed, but its cover is on a foreign host
                "12345",    # unknown
                "..", "h0123", "13x"):
        r = c.get(f"/api/music-assistant/playlists/{pid}/image", headers=H)
        assert r.status_code == 404, pid
    n = len(ha.requests)
    # an HA-relative cover goes to HA (with the token) and nowhere else
    ha.library["playlist"][1]["image"] = "/api/media_player_proxy/x?t=1"
    env["app"].state.ma_panel._lists.clear()
    c.get("/api/music-assistant/playlists", headers=H)
    r = c.get("/api/music-assistant/playlists/21/image", headers=H)
    # the fake HA 404s that unknown entity → 404 here, but the request
    # went to HA only, with HA's token
    assert r.status_code == 404
    assert ha.requests[-1]["path"].startswith("/api/media_player_proxy/x")
    assert ha.requests[-1]["auth"] == f"Bearer {FAKE_TOKEN}"
    assert len(ha.requests) > n
    assert_token_safe(env, r)


@pytest.mark.parametrize("resp", [
    (302, "image/jpeg", b"", {"Location": "FOREIGN/steal"}),
    (200, "image/jpeg", b"x" * (pan.MAX_IMAGE_BYTES + 1), {}),
    (200, "text/html", b"<html></html>", {}),
    (200, "image/svg+xml", b"<svg/>", {}),
    (500, "image/jpeg", b"", {}),
])
def test_cover_proxy_refuses_redirects_big_and_non_images(env, resp):
    c, cdn = env["c"], env["cdn"]
    status, ctype, body, extra = resp
    extra = {k: v.replace("FOREIGN", env["foreign"].url)
             for k, v in extra.items()}
    path = favourite_playlists(cdn.url)[0]["image"].replace(
        cdn.url, "").replace("1080x1080", "320x320")
    cdn.responses[path] = (status, ctype, body, extra)
    c.get("/api/music-assistant/playlists", headers=H)
    r = c.get("/api/music-assistant/playlists/13/image", headers=H)
    assert r.status_code == 502
    assert len(cdn.requests) == 1
    assert_token_safe(env, r)


# ── play ──────────────────────────────────────────────────────────────────
def test_play_favourite_with_shuffle(env):
    c, ha = env["c"], env["ha"]
    r = c.post("/api/music-assistant/play", headers=H,
               json={"playlist_id": "13", "shuffle": True,
                     "client_id": "show-1"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["playing"] is True
    assert body["shuffle"] is True
    assert body["line"] == "Playing your playlist “Anime” on Riko Show, " \
                           "shuffled."
    assert body["entity_id"] == SHOW and body["uri"] == \
        "library://playlist/13"
    names = [s["service"] for s in ha.services
             if s["service"] in ("shuffle_set", "play_media")]
    assert names == ["shuffle_set", "play_media"]    # shuffle BEFORE play
    assert svc(ha, "shuffle_set")[0]["data"] == {"entity_id": SHOW,
                                                 "shuffle": True}
    assert svc(ha, "play_media")[0]["data"] == {
        "entity_id": SHOW, "media_id": "library://playlist/13",
        "media_type": "playlist", "enqueue": "replace"}
    # the switch off plays in order (explicit shuffle_set false)
    r = c.post("/api/music-assistant/play", headers=H,
               json={"uri": "library://playlist/13", "shuffle": False,
                     "client_id": "show-1"}).json()
    assert r["shuffle"] is True and r["line"].endswith(", in order.")
    assert svc(ha, "shuffle_set")[-1]["data"]["shuffle"] is False
    # not confirmed → honest line
    ha.modes_ok = False
    r = c.post("/api/music-assistant/play", headers=H,
               json={"playlist_id": "13", "shuffle": True,
                     "client_id": "show-1"}).json()
    assert r["shuffle"] is False and "(shuffled not confirmed)" not in \
        r["line"] and "shuffle not confirmed" in r["line"]


def test_play_unconfirmed_is_honest(env):
    env["ha"].plays = False
    r = env["c"].post("/api/music-assistant/play", headers=H,
                      json={"playlist_id": "13", "client_id": "show-1"})
    body = r.json()
    assert r.status_code == 200 and body["ok"] is False
    assert body["line"] == ("Sent to Music Assistant, not confirmed playing "
                            "yet (your playlist “Anime” on Riko Show).")


def test_play_refuses_unlisted_and_resolves_the_client(env):
    c, ha = env["c"], env["ha"]
    for bad in ({"uri": "tidal--UJYC8JRi://track/102094077"},
                {"uri": "library://playlist/777"},
                {"playlist_id": "777"}, {"playlist_id": "../13"}):
        r = c.post("/api/music-assistant/play", headers=H,
                   json={**bad, "client_id": "show-1"})
        assert r.status_code == 404, bad
        assert "not in your Music Assistant" in r.json()["line"]
    assert svc(ha, "play_media") == []
    # a library (non-favourite) playlist is part of the listing → allowed
    r = c.post("/api/music-assistant/play", headers=H,
               json={"uri": "library://playlist/99", "client_id": "show-1"})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["shuffle"] is None     # switch not sent → untouched
    assert c.post("/api/music-assistant/play", headers=H,
                  json={}).status_code == 400
    assert c.post("/api/music-assistant/play", headers=H,
                  json={"playlist_id": "13", "shuffle": "yes",
                        "client_id": "show-1"}).status_code == 400
    # a client without an MA player
    r = c.post("/api/music-assistant/play", headers=H,
               json={"playlist_id": "13", "client_id": "pc-1"})
    assert r.status_code == 409
    # missing client_id with ONE remembered MA client → that one
    r = c.post("/api/music-assistant/play", headers=H,
               json={"playlist_id": "13"})
    assert r.status_code == 200 and r.json()["entity_id"] == SHOW
    # offline player: nothing sent, plain line
    ha.set_unavailable(SHOW)
    n = len(svc(ha, "play_media"))
    r = c.post("/api/music-assistant/play", headers=H,
               json={"playlist_id": "13", "client_id": "show-1"})
    assert r.status_code == 409 and "offline" in r.json()["line"]
    assert len(svc(ha, "play_media")) == n
    assert_token_safe(env, r)


# ── players + art proxy ───────────────────────────────────────────────────
def test_players_list_and_active(env):
    c = env["c"]
    r = c.get("/api/music-assistant/players?client_id=show-1", headers=H)
    assert r.status_code == 200
    body = r.json()
    ids = [p["entity_id"] for p in body["players"]]
    assert sorted(ids) == [SHOW, STICK]               # MA players only
    stick = next(p for p in body["players"] if p["entity_id"] == STICK)
    assert stick == {"entity_id": STICK, "name": "Streaming Stick",
                     "state": "playing", "title": "Old Song",
                     "artist": "Old Artist", "album": "", "has_art": False,
                     "shuffle": False, "repeat": "off", "volume": 20,
                     # DB1: lyrics timing fields (none in this capture)
                     "position_s": None, "position_updated_at": None,
                     "duration_s": None}
    show = next(p for p in body["players"] if p["entity_id"] == SHOW)
    assert show["has_art"] is True
    assert body["active"] is None
    c.post("/api/music-assistant/play", headers=H,
           json={"playlist_id": "13", "client_id": "show-1"})
    body = c.get("/api/music-assistant/players?client_id=show-1",
                 headers=H).json()
    assert body["active"] == SHOW
    show = next(p for p in body["players"] if p["entity_id"] == SHOW)
    assert show["state"] == "playing" and show["title"] == "Gurenge"
    # another client has no active player
    assert c.get("/api/music-assistant/players?client_id=pc-1",
                 headers=H).json()["active"] is None
    # survives a hub restart (store-backed)
    app2 = create_app(env["dir"], api_key="hubkey",
                      mcp_defaults={"ha_url": env["ha"].url,
                                    "ha_token": FAKE_TOKEN})
    assert app2.state.ma_panel.active_for("show-1") == SHOW
    assert_token_safe(env, r)


def test_player_art_proxy_allowlist(env):
    c, ha = env["c"], env["ha"]
    r = c.get(f"/api/music-assistant/players/{SHOW}/art", headers=H)
    assert r.status_code == 200 and r.content == JPEG
    assert r.headers["content-type"] == "image/jpeg"
    last = ha.requests[-1]
    assert last["path"].startswith(f"/api/media_player_proxy/{SHOW}")
    assert last["auth"] == f"Bearer {FAKE_TOKEN}"
    # non-MA entities: 404 and nothing fetched
    n = len(ha.requests)
    for eid in ("media_player.tv", "light.kitchen", "camera.front_door",
                "media_player.nope", "x"):
        r = c.get(f"/api/music-assistant/players/{eid}/art", headers=H)
        assert r.status_code == 404, eid
    assert not any("media_player_proxy" in q["path"]
                   for q in ha.requests[n:])
    # the stick has no art
    assert c.get(f"/api/music-assistant/players/{STICK}/art",
                 headers=H).status_code == 404
    # an absolute MA url only (no entity_picture_local), MA origin unknown:
    # never fetched
    ha.find(SHOW)["attributes"]["entity_picture_local"] = None
    env["app"].state.ma_panel._images.clear()
    r = c.get(f"/api/music-assistant/players/{SHOW}/art", headers=H)
    assert r.status_code == 404
    assert_token_safe(env, r)


def test_player_art_from_ma_origin_is_tokenless(env):
    c, ha = env["c"], env["ha"]
    ma_host = FakeImageHost()
    try:
        env["app"].state.ma_panel.ma_origin = ma_host.url
        attrs = ha.find(SHOW)["attributes"]
        attrs["entity_picture_local"] = None
        attrs["entity_picture"] = f"{ma_host.url}/imageproxy/h?size=512"
        r = c.get("/api/music-assistant/players", headers=H)
        show = next(p for p in r.json()["players"] if p["entity_id"] == SHOW)
        assert show["has_art"] is True
        r = c.get(f"/api/music-assistant/players/{SHOW}/art", headers=H)
        assert r.status_code == 200
        assert len(ma_host.requests) == 1 and ma_host.requests[0]["auth"] \
            == ""
    finally:
        ma_host.stop()
    assert_token_safe(env, r)


# ── transfer ──────────────────────────────────────────────────────────────
def test_transfer_from_the_clients_player(env):
    c, ha = env["c"], env["ha"]
    c.post("/api/music-assistant/play", headers=H,
           json={"playlist_id": "13", "client_id": "show-1"})
    ha.find(STICK)["state"] = "idle"
    r = c.post("/api/music-assistant/transfer", headers=H,
               json={"to_entity_id": STICK, "client_id": "show-1"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["line"] == "Moved the music from Riko Show to Streaming " \
                           "Stick."
    assert body["from_entity_id"] == SHOW and body["entity_id"] == STICK
    assert svc(ha, "transfer_queue")[0]["data"] == {
        "entity_id": STICK, "source_player": SHOW}
    players = c.get("/api/music-assistant/players?client_id=show-1",
                    headers=H).json()
    assert players["active"] == STICK
    stick = next(p for p in players["players"] if p["entity_id"] == STICK)
    assert stick["state"] == "playing" and stick["title"] == "Gurenge"
    # moving back: the default source is now the client's ACTIVE player
    r = c.post("/api/music-assistant/transfer", headers=H,
               json={"to_entity_id": SHOW, "client_id": "show-1"}).json()
    assert r["ok"] is True and r["from_entity_id"] == STICK
    assert_token_safe(env)


def test_transfer_defaults_and_refusals(env):
    c, ha = env["c"], env["ha"]
    # no client: the currently playing MA player (the stick) is the source
    r = c.post("/api/music-assistant/transfer", headers=H,
               json={"to_entity_id": SHOW}).json()
    assert r["ok"] is True and r["from_entity_id"] == STICK
    n = len(svc(ha, "transfer_queue"))
    for bad in ("media_player.tv", "light.kitchen", "media_player.nope", ""):
        assert c.post("/api/music-assistant/transfer", headers=H,
                      json={"to_entity_id": bad}).status_code == 404, bad
    assert c.post("/api/music-assistant/transfer", headers=H,
                  json={"to_entity_id": SHOW,
                        "from_entity_id": "media_player.tv"}
                  ).status_code == 404
    # nothing playing anywhere
    for eid in (SHOW, STICK):
        ha.find(eid)["state"] = "idle"
    r = c.post("/api/music-assistant/transfer", headers=H,
               json={"to_entity_id": STICK})
    assert r.status_code == 409 and "Nothing is playing" in r.json()["line"]
    # an offline target
    ha.set_unavailable(STICK)
    assert c.post("/api/music-assistant/transfer", headers=H,
                  json={"to_entity_id": STICK,
                        "from_entity_id": SHOW}).status_code == 409
    assert len(svc(ha, "transfer_queue")) == n
    assert_token_safe(env)


# ── control ───────────────────────────────────────────────────────────────
def test_control_actions_verified(env):
    c, ha = env["c"], env["ha"]

    def ctl(action, value=None, eid=STICK):
        body = {"entity_id": eid, "action": action}
        if value is not None:
            body["value"] = value
        return c.post("/api/music-assistant/control", headers=H, json=body)

    r = ctl("pause").json()
    assert r["ok"] and r["line"] == "Paused Streaming Stick."
    assert r["player"]["state"] == "paused"
    assert ctl("play").json()["line"] == "Streaming Stick is playing."
    assert ctl("toggle").json()["player"]["state"] == "paused"
    assert ctl("toggle").json()["player"]["state"] == "playing"
    r = ctl("next").json()
    assert r["ok"] and "“Next Song”" in r["line"]
    assert ctl("previous").json()["player"]["title"] == "Prev Song"
    r = ctl("shuffle").json()                # bare = toggle (was off)
    assert r["ok"] and r["player"]["shuffle"] is True
    assert ctl("shuffle", False).json()["player"]["shuffle"] is False
    assert ctl("repeat").json()["player"]["repeat"] == "all"   # cycles
    assert ctl("repeat", "one").json()["line"] == \
        "Repeat this track is on for Streaming Stick."
    r = ctl("volume", 35).json()
    assert r["ok"] and r["player"]["volume"] == 35
    assert svc(ha, "volume_set")[-1]["data"] == {"entity_id": STICK,
                                                 "volume_level": 0.35}
    assert [s["service"] for s in svc(ha)][:5] == [
        "media_pause", "media_play", "media_play_pause", "media_play_pause",
        "media_next_track"]
    n = len(svc(ha))
    assert ctl("volume", 150).status_code == 400
    assert ctl("volume").status_code == 400
    assert ctl("dance").status_code == 400
    assert ctl("repeat", "sideways").status_code == 400
    for eid in ("media_player.tv", "light.kitchen", "camera.x"):
        assert ctl("pause", eid=eid).status_code == 404, eid
    ha.set_unavailable(SHOW)
    assert ctl("play", eid=SHOW).status_code == 409
    assert len(svc(ha)) == n
    assert_token_safe(env, ctl("pause"))


def test_not_installed_and_not_configured(env, tmp_path):
    c, ha = env["c"], env["ha"]
    ha.installed = False
    env["app"].state.music_assistant._avail = None
    r = c.get("/api/music-assistant/playlists", headers=H)
    assert r.status_code == 409 and "isn't set up" in r.json()["line"]
    c2 = TestClient(create_app(tmp_path / "bare", api_key="hubkey"))
    r = c2.get("/api/music-assistant/players", headers=H)
    assert r.status_code == 409
    assert c2.get("/api/music-assistant/playlists/13/image",
                  headers=H).status_code == 409
