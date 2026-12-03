"""Round MA4, hub side (docs/MUSIC_ASSISTANT.md "Round MA4", docs/API.md
"Music Assistant client player").

The PC registers the Music Assistant desktop companion's player as its
`music_player` (made-up name "Desk PC" / media_player.desk_pc here) next to
its `tidal_play_local` (TIDAL Hi-Fi). These tests pin:

* tidal_play from the PC plays through MA while the PC's HA entity is
  usable; TIDAL Hi-Fi is the fallback when the entity is unavailable /
  missing, MA isn't in HA, or HA is unreachable;
* "play X on my PC" from the SHOW targets the PC's MA player;
* the MA1c spotify_* redirect for 'my PC' / the companion's player name
  (round MA6a: explicit "on Spotify" plays there too, through MA — the
  PC's own 'Riko' Spotify player is retired);
* the Show's own routing unchanged;
* GET /api/music-assistant/client-player (+ registration passthrough).
"""
import time

import pytest
from fastapi.testclient import TestClient

from fake_ha_music_assistant import FAKE_TOKEN, FakeHAMusicAssistant
from fake_spotify import DEVICE_RIKO, FakeSpotify
from hub import music_assistant as mam
from hub.server import create_app
from hub.tools.spotify_tools import build_spotify_specs
from test_hub_music_assistant import (HALO, FakeChannel, StubTidal,
                                      local_spec, run_play)

PC_EID = "media_player.desk_pc"
PC_NAME = "Desk PC"
SHOW = {"client_id": "show-1", "name": "Kitchen Show", "kind": "android",
        "seconds_since_seen": 5.0}
PC = {"client_id": "pc-1", "name": "Riko desktop", "kind": "desktop",
      "seconds_since_seen": 30.0}
FULL_SCOPES = ("user-read-playback-state user-modify-playback-state "
               "user-read-currently-playing user-library-modify "
               "playlist-read-private playlist-read-collaborative "
               "user-library-read")


@pytest.fixture(autouse=True)
def _no_env_ha(monkeypatch):
    monkeypatch.delenv("RIKO_HA_URL", raising=False)
    monkeypatch.delenv("RIKO_HA_TOKEN", raising=False)


@pytest.fixture
def ha():
    srv = FakeHAMusicAssistant()
    srv.add_player(PC_EID, PC_NAME)
    yield srv
    srv.stop()


def make_ma(ha_url):
    ma = mam.MusicAssistant(ha_url, FAKE_TOKEN, sleep=lambda s: None)
    ma.note_registration("show-1", {"kind": "sendspin", "name": "Riko Show"},
                         "Kitchen Show", "android")
    ma.note_registration("pc-1", {"kind": "sendspin", "name": PC_NAME},
                         "Riko desktop", "desktop")
    return ma


def plays(ha):
    return [s for s in ha.services if s["service"] == "play_media"]


def pc_channel(records=(PC, SHOW)):
    return FakeChannel(specs=[local_spec("pc-1")], records=list(records))


# ── tidal_play: MA wins while available, Hi-Fi is the fallback ─────────────
def test_pc_tidal_play_goes_through_music_assistant(ha):
    channel = pc_channel()
    out = run_play(make_ma(ha.url), StubTidal(), channel, source="pc-1")
    assert [p["data"]["entity_id"] for p in plays(ha)] == [PC_EID]
    assert plays(ha)[0]["data"]["media_id"] == "tidal://track/122190815"
    assert channel.dispatched == []
    assert out["via"] == "music_assistant" and out["playing"] is True
    assert out["line"] == "Playing “Halo” by Beyoncé on Desk PC."


def test_pc_player_unavailable_falls_back_to_tidal_hifi(ha):
    ha.set_unavailable(PC_EID)
    channel = pc_channel()
    out = run_play(make_ma(ha.url), StubTidal(), channel, source="pc-1")
    assert plays(ha) == []                     # nothing sent to MA
    assert channel.dispatched[0]["spec"].client_id == "pc-1"
    assert channel.dispatched[0]["args"]["id"] == HALO["id"]
    assert out["playing"] is True and out["via"] == "tidal_hifi"
    assert out["fallback_from"] == "music_assistant"
    assert "TIDAL Hi-Fi" in out["line"] and "Riko desktop" in out["line"]
    assert "companion on the PC" in out["line"]


def test_pc_player_not_in_ha_falls_back_to_tidal_hifi(ha):
    ha.remove_player(PC_EID)
    channel = pc_channel()
    out = run_play(make_ma(ha.url), StubTidal(), channel, source="pc-1")
    assert plays(ha) == [] and channel.dispatched
    assert out["via"] == "tidal_hifi"


def test_ma_not_installed_falls_back_to_tidal_hifi(ha):
    ha.installed = False
    channel = pc_channel()
    out = run_play(make_ma(ha.url), StubTidal(), channel, source="pc-1")
    assert plays(ha) == [] and channel.dispatched
    assert out["playing"] is True and "Riko desktop" in out["line"]


def test_ha_unreachable_falls_back_to_tidal_hifi():
    # nothing listens on this loopback port: HA is down
    ma = make_ma("http://127.0.0.1:9")
    channel = pc_channel()
    out = run_play(ma, StubTidal(), channel, source="pc-1")
    assert channel.dispatched and channel.dispatched[0]["spec"].client_id \
        == "pc-1"
    assert out["playing"] is True


def test_show_asking_for_my_pc_plays_on_the_pc_ma_player(ha):
    channel = pc_channel()
    for words in ("my PC", "the computer", "this PC", "my desktop",
                  "Desk PC"):
        ha.services.clear()
        out = run_play(make_ma(ha.url), StubTidal(), channel,
                       source="show-1",
                       args={"query_or_id": "halo", "device": words})
        assert [p["data"]["entity_id"] for p in plays(ha)] == [PC_EID], words
        assert out["device"] == PC_NAME, words
    assert channel.dispatched == []


def test_show_asking_for_my_pc_while_its_player_is_offline(ha):
    ha.set_unavailable(PC_EID)
    channel = pc_channel()
    out = run_play(make_ma(ha.url), StubTidal(), channel, source="show-1",
                   args={"query_or_id": "halo", "device": "my PC"})
    assert plays(ha) == []
    assert channel.dispatched[0]["spec"].client_id == "pc-1"
    assert out["via"] == "tidal_hifi"


def test_show_routing_unchanged(ha):
    channel = pc_channel()
    out = run_play(make_ma(ha.url), StubTidal(), channel, source="show-1")
    assert [p["data"]["entity_id"] for p in plays(ha)] == [
        "media_player.riko_show"]
    assert out["device"] == "Riko Show" and channel.dispatched == []
    # the PC asking for the Show still plays on the Show
    ha.services.clear()
    run_play(make_ma(ha.url), StubTidal(), channel, source="pc-1",
             args={"query_or_id": "halo", "device": "the Show"})
    assert [p["data"]["entity_id"] for p in plays(ha)] == [
        "media_player.riko_show"]


def test_pc_without_companion_registration_keeps_hifi(ha):
    ma = mam.MusicAssistant(ha.url, FAKE_TOKEN, sleep=lambda s: None)
    ma.note_registration("show-1", {"kind": "sendspin", "name": "Riko Show"},
                         "Kitchen Show", "android")
    channel = pc_channel()
    out = run_play(ma, StubTidal(), channel, source="pc-1")
    assert plays(ha) == [] and channel.dispatched
    assert out["playing"] is True


# ── matchers ──────────────────────────────────────────────────────────────
def test_named_client_pc_words():
    mem = {"show-1": {"player": "Riko Show", "name": "Kitchen Show",
                      "kind": "android"},
           "pc-1": {"player": PC_NAME, "name": "Riko desktop",
                    "kind": "desktop"}}
    for words in ("my PC", "this PC", "the computer", "my desktop", "pc"):
        assert mam.named_client(mem, words) == "pc-1", words
    assert mam.named_client(mem, "Desk PC") == "pc-1"
    assert mam.named_client(mem, "the Show") == "show-1"
    assert mam.named_client(mem, "my phone") is None
    assert mam.names_pc("this computer") and not mam.names_pc("the Show")
    assert mam.is_pc(mem["pc-1"]) and not mam.is_pc(mem["show-1"])


# ── the spotify_* redirect (MA1c) for the PC ───────────────────────────────
@pytest.fixture
def spot():
    srv = FakeSpotify()
    srv.devices = [dict(DEVICE_RIKO)]
    yield srv
    srv.stop()


@pytest.fixture
def spotify_hub(tmp_path, spot):
    app = create_app(tmp_path / "hubspot", spotify_defaults={
        "accounts_url": spot.base, "api_url": spot.base + "/v1"})
    c = TestClient(app)
    assert c.put("/api/settings", json={"spotify": {
        "enabled": True, "client_id": "cid", "device_name": "Riko"}}
    ).status_code == 200
    app.state.store.set_json("spotify_tokens", {
        "access_token": "ACCESS-SEED", "refresh_token": "R1",
        "expires_at": time.time() + 3600, "scope": FULL_SCOPES})
    return app.state.spotify


class Channel(FakeChannel):
    def client_prefs(self, source):
        return {}


def sp_specs(hub, ma):
    return {s.name: s for s in build_spotify_specs(
        hub, {}, music_assistant=ma, tidal=StubTidal())}


def sctx(source="show-1", user_text=""):
    return {"clients": Channel(records=[PC, SHOW]), "source": source,
            "user_text": user_text, "persona": "riko"}


def spotify_plays(spot):
    return spot.hits("PUT", "/v1/me/player/play")      # a count


def test_spotify_play_on_my_pc_redirects_to_the_pc_ma_player(ha, spot,
                                                             spotify_hub):
    sp = sp_specs(spotify_hub, make_ma(ha.url))
    for words in ("my PC", "this PC", PC_NAME):
        ha.services.clear()
        out = sp["spotify_play"].run({"query": "halo", "device": words},
                                     sctx("show-1", f"play halo on {words}"))
        assert isinstance(out, dict), words
        assert [p["data"]["entity_id"] for p in plays(ha)] == [PC_EID]
        assert out["redirected_from"] == "spotify"
    assert spotify_plays(spot) == 0


def test_explicit_spotify_on_my_pc_plays_through_ma(ha, spot, spotify_hub):
    # round MA6a: the PC has no Spotify player of its own any more — an
    # explicit "on Spotify on my PC" plays on the PC's MA player (Spotify
    # items preferred; provider ranking is pinned in tests/test_ma6_*.py)
    sp = sp_specs(spotify_hub, make_ma(ha.url))
    out = sp["spotify_play"].run(
        {"query": "bohemian rhapsody", "device": "my PC"},
        sctx("pc-1", "play bohemian rhapsody on Spotify on my PC"))
    assert isinstance(out, dict) and out["redirected_from"] == "spotify"
    assert [p["data"]["entity_id"] for p in plays(ha)] == [PC_EID]
    assert spotify_plays(spot) == 0


def test_spotify_riko_device_untouched(ha, spot, spotify_hub):
    # a real Connect device still called "Riko" stays on Spotify
    sp = sp_specs(spotify_hub, make_ma(ha.url))
    out = sp["spotify_play"].run({"query": "bohemian rhapsody",
                                  "device": "Riko"}, sctx("pc-1"))
    assert "Spotify device “Riko”" in out and plays(ha) == []


def test_spotify_redirect_with_an_offline_pc_player_is_a_plain_line(
        ha, spot, spotify_hub):
    ha.set_unavailable(PC_EID)
    sp = sp_specs(spotify_hub, make_ma(ha.url))
    out = sp["spotify_play"].run({"query": "bohemian rhapsody",
                                  "device": "my PC"}, sctx("show-1"))
    # round MA6a: no PC Spotify player to fall back to — nothing is sent
    assert isinstance(out, dict) and out["playing"] is False
    assert "companion on the PC" in out["line"]
    assert plays(ha) == [] and spotify_plays(spot) == 0


def test_control_on_my_pc_always_targets_the_pc_ma_player(
        ha, spot, spotify_hub):
    ma = make_ma(ha.url)
    sp = sp_specs(spotify_hub, ma)
    # idle: a plain MA line, never Spotify (MA6a: no PC Spotify player)
    line = sp["spotify_control"].run({"action": "pause", "device": "my PC"},
                                     sctx("show-1"))
    assert line == (f"Nothing to pause on {PC_NAME} right now (Music "
                    f"Assistant player is idle).")
    assert not spot.hits("PUT", "/v1/me/player/pause")
    # playing through MA: the PC's MA player pauses, Spotify untouched
    ha.find(PC_EID)["state"] = "playing"
    line = sp["spotify_control"].run({"action": "pause", "device": "my PC"},
                                     sctx("show-1"))
    assert line == f"Paused {PC_NAME}."
    assert not spot.hits("PUT", "/v1/me/player/pause")


# ── GET /api/music-assistant/client-player + registration ─────────────────
@pytest.fixture
def hub_app(tmp_path, ha, monkeypatch):
    monkeypatch.setenv("RIKO_HA_URL", ha.url)
    monkeypatch.setenv("RIKO_HA_TOKEN", FAKE_TOKEN)
    return create_app(tmp_path / "hub")


def test_client_player_route_and_registration(hub_app, ha):
    c = TestClient(hub_app)
    assert c.post("/api/clients/pc-1/register", json={
        "name": "Riko desktop", "kind": "desktop", "tools": [],
        "music_player": {"kind": "sendspin", "name": PC_NAME}}
    ).status_code == 200
    body = c.get("/api/music-assistant/client-player",
                 params={"client_id": "pc-1"}).json()
    assert body["registered"] is True and body["known"] is True
    assert body["entity_id"] == PC_EID and body["player"] == PC_NAME
    assert body["state"] == "idle" and body["playing"] is False
    # playing, title from HA
    row = ha.find(PC_EID)
    row["state"] = "playing"
    row["attributes"].update(media_title="Halo", media_artist="Beyoncé")
    time.sleep(mam.SNAPSHOT_TTL_S + 0.1)
    body = c.get("/api/music-assistant/client-player",
                 params={"client_id": "pc-1"}).json()
    assert body["playing"] is True and body["title"] == "Halo"
    # an unregistered client
    other = c.get("/api/music-assistant/client-player",
                  params={"client_id": "nobody"}).json()
    assert other["registered"] is False and other["known"] is False
    # re-register WITHOUT the companion: the hub forgets the player
    assert c.post("/api/clients/pc-1/register", json={
        "name": "Riko desktop", "kind": "desktop", "tools": []}
    ).status_code == 200
    gone = c.get("/api/music-assistant/client-player",
                 params={"client_id": "pc-1"}).json()
    assert gone["registered"] is False


def test_client_player_unknown_when_ma_missing(hub_app, ha):
    ha.installed = False
    c = TestClient(hub_app)
    c.post("/api/clients/pc-1/register", json={
        "name": "Riko desktop", "kind": "desktop", "tools": [],
        "music_player": {"kind": "sendspin", "name": PC_NAME}})
    body = c.get("/api/music-assistant/client-player",
                 params={"client_id": "pc-1"}).json()
    assert body["registered"] is True
    assert body["known"] is False and body["playing"] is False


def test_client_player_needs_the_hub_key(tmp_path, ha):
    c = TestClient(create_app(tmp_path / "hubk", api_key="hubkey",
                              mcp_defaults={"ha_url": ha.url,
                                            "ha_token": FAKE_TOKEN}))
    assert c.get("/api/music-assistant/client-player",
                 params={"client_id": "pc-1"}).status_code == 401
    assert c.get("/api/music-assistant/client-player",
                 params={"client_id": "pc-1"},
                 headers={"Authorization": "Bearer hubkey"}
                 ).status_code == 200


def test_snapshot_cache_limits_ha_calls(ha):
    ma = make_ma(ha.url)
    ma.player_snapshot(PC_NAME)
    n = len(ha.requests)
    for _ in range(5):
        assert ma.player_snapshot(PC_NAME)["known"] is True
    assert len(ha.requests) == n             # served from the ~1.5 s cache
