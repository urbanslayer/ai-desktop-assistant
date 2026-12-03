"""Round MA6a, Spotify requests for Music Assistant players
(docs/MUSIC_ASSISTANT.md "MA6").

* spotify_play/control/transfer aimed at ANY Music Assistant player (the
  Show, the PC's MA companion, an MA player nobody registered) go through
  Music Assistant — Spotify items preferred when the owner said Spotify;
* a spotify_play with NO device from a client whose registered MA player is
  usable plays there (whatever its music_default says);
* real Spotify Connect devices (the Echos) keep the Web API, untouched;
* the desktop's 'Riko' Spotify player is gone: a deviceless Spotify call
  with no MA client falls back to the ACTIVE Connect device.
Made-up names/ids; the real SpotifyHub runs against the fake Spotify, the
MA client against the contract fake HA.
"""
import time

import pytest
from fastapi.testclient import TestClient

from fake_ha_music_assistant import FAKE_TOKEN, FakeHAMusicAssistant
from fake_spotify import DEVICE_ECHO, FakeSpotify, playing_snapshot
from hub import music_assistant as mam
from hub.server import create_app
from hub.tools.spotify_tools import build_spotify_specs
from test_ma6_provider_preference import (SP_URI, TD_URI,
                                          brightside_response)

PC_EID, PC_NAME = "media_player.desk_pc", "Desk PC"
SHOW = {"client_id": "show1", "name": "Echo Show", "kind": "android",
        "seconds_since_seen": 2.0, "prefs": {"music_default": "spotify"}}
PC = {"client_id": "pc1", "name": "Riko desktop", "kind": "desktop",
      "seconds_since_seen": 5.0, "prefs": {}}
ECHO = dict(DEVICE_ECHO, id="dev-living", name="Living Room Echo",
            is_active=True)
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
    for key in ("mrbrightside", "mrbrightsidethekillers"):
        srv.search_by_name[key] = brightside_response()
    for uri in (SP_URI, TD_URI):
        srv.catalog[uri] = {"media_title": "Mr. Brightside",
                            "media_artist": "The Killers",
                            "media_album_name": "Hot Fuss"}
    yield srv
    srv.stop()


@pytest.fixture
def spot():
    srv = FakeSpotify()
    srv.devices = [dict(ECHO)]           # no 'Riko' desktop player any more
    yield srv
    srv.stop()


@pytest.fixture
def spotify_hub(tmp_path, spot):
    app = create_app(tmp_path / "hubspot", spotify_defaults={
        "accounts_url": spot.base, "api_url": spot.base + "/v1"})
    c = TestClient(app)
    assert c.put("/api/settings", json={"spotify": {
        "enabled": True, "client_id": "cid"}}).status_code == 200
    app.state.store.set_json("spotify_tokens", {
        "access_token": "ACCESS-SEED", "refresh_token": "R1",
        "expires_at": time.time() + 3600, "scope": FULL_SCOPES})
    return app.state.spotify


class Channel:
    def __init__(self, records=(SHOW, PC)):
        self.records = [dict(r) for r in records]

    def online_clients(self):
        return [dict(r) for r in self.records]

    def online_tool_specs(self):
        return []

    def client_prefs(self, source):
        for r in self.records:
            if str(source).lower() in (r["kind"], r["client_id"]):
                return dict(r.get("prefs") or {})
        return {}


class NoTidal:
    def configured(self):
        return False

    def resolve_play(self, q, kind=""):
        raise AssertionError("MA matched — the TIDAL catalogue isn't asked")


def make_ma(ha):
    ma = mam.MusicAssistant(ha.url, FAKE_TOKEN, sleep=lambda s: None)
    ma.note_registration("show1", {"kind": "sendspin", "name": "Riko Show"},
                         "Echo Show", "android")
    ma.note_registration("pc1", {"kind": "sendspin", "name": PC_NAME},
                         "Riko desktop", "desktop")
    return ma


def tools(hub, ma):
    return {s.name: s for s in build_spotify_specs(
        hub, {}, music_assistant=ma, tidal=NoTidal())}


def ctx(source="web", user_text=""):
    return {"clients": Channel(), "source": source, "user_text": user_text,
            "persona": "riko"}


def plays(ha):
    return [(s["data"]["entity_id"], s["data"]["media_id"])
            for s in ha.services if s["service"] == "play_media"]


def player_calls(spot):
    return [r for r in spot.log if r["path"].startswith("/v1/me/player")]


# ── named MA players ───────────────────────────────────────────────────────
def test_show_named_plain_request_prefers_tidal(ha, spot, spotify_hub):
    out = tools(spotify_hub, make_ma(ha))["spotify_play"].run(
        {"query": "Mr. Brightside", "device": "the Show"},
        ctx("web", "play mr brightside on the show"))
    assert plays(ha) == [("media_player.riko_show", TD_URI)]
    assert "(TIDAL via Music Assistant)" in out["line"]
    assert player_calls(spot) == []


def test_show_named_on_spotify_prefers_spotify(ha, spot, spotify_hub):
    out = tools(spotify_hub, make_ma(ha))["spotify_play"].run(
        {"query": "Mr. Brightside", "device": "the Show"},
        ctx("web", "play mr brightside on spotify on the show"))
    assert plays(ha) == [("media_player.riko_show", SP_URI)]
    assert out["line"].endswith("on Riko Show (Spotify via Music "
                                "Assistant).")
    assert out["provider"] == "spotify" and player_calls(spot) == []


def test_pc_named_on_spotify_plays_on_the_pc_ma_player(ha, spot,
                                                       spotify_hub):
    out = tools(spotify_hub, make_ma(ha))["spotify_play"].run(
        {"query": "Mr. Brightside", "device": "my PC"},
        ctx("show1", "play mr brightside on spotify on my pc"))
    assert plays(ha) == [(PC_EID, SP_URI)] and out["playing"] is True
    assert player_calls(spot) == []


def test_unregistered_ma_player_named_goes_through_ma_first(ha, spot,
                                                            spotify_hub):
    out = tools(spotify_hub, make_ma(ha))["spotify_play"].run(
        {"query": "Mr. Brightside", "device": "Streaming Stick"},
        ctx("web", "play mr brightside on spotify on the streaming stick"))
    assert plays(ha) == [("media_player.streaming_stick_2", SP_URI)]
    assert out["redirected_from"] == "spotify"
    # straight to MA: no Spotify device lookup, no Spotify play
    assert spot.log == [] or player_calls(spot) == []


# ── no device: the asking client's own usable MA player ───────────────────
def test_no_device_from_the_pc_plays_on_its_ma_player(ha, spot, spotify_hub):
    sp = tools(spotify_hub, make_ma(ha))
    sp["spotify_play"].run({"query": "Mr. Brightside"},
                           ctx("pc1", "play mr brightside"))
    assert plays(ha) == [(PC_EID, TD_URI)]                 # plain → TIDAL
    ha.services.clear()
    sp["spotify_play"].run({"query": "Mr. Brightside"},
                           ctx("desktop", "play mr brightside on spotify"))
    assert plays(ha) == [(PC_EID, SP_URI)]                 # said → Spotify
    assert player_calls(spot) == []


def test_no_device_from_a_show_with_spotify_default_plays_on_ma(
        ha, spot, spotify_hub):
    # music_default 'spotify' collapses to Music Assistant (MA6a)
    tools(spotify_hub, make_ma(ha))["spotify_play"].run(
        {"query": "Mr. Brightside"}, ctx("android", "play mr brightside"))
    assert plays(ha) == [("media_player.riko_show", TD_URI)]
    assert player_calls(spot) == []


def test_no_device_with_an_unusable_ma_player_keeps_spotify(ha, spot,
                                                            spotify_hub):
    ha.set_unavailable(PC_EID)
    out = tools(spotify_hub, make_ma(ha))["spotify_play"].run(
        {"query": "bohemian rhapsody"}, ctx("pc1", "play queen"))
    # no Riko device any more: the ACTIVE Connect device plays it
    assert isinstance(out, str) and "Living Room Echo" in out
    assert plays(ha) == []


def test_api_caller_without_owner_words_prefers_spotify(ha, spot,
                                                        spotify_hub):
    tools(spotify_hub, make_ma(ha))["spotify_play"].run(
        {"query": "Mr. Brightside", "device": "the Show"},
        {"clients": Channel(), "source": "web"})
    assert plays(ha) == [("media_player.riko_show", SP_URI)]


def test_pc_named_while_its_ma_player_is_offline_is_a_plain_line(
        ha, spot, spotify_hub):
    ha.set_unavailable(PC_EID)
    out = tools(spotify_hub, make_ma(ha))["spotify_play"].run(
        {"query": "Mr. Brightside", "device": "my PC"},
        ctx("show1", "play it on spotify on my pc"))
    assert out["playing"] is False and "companion on the PC" in out["line"]
    assert plays(ha) == [] and player_calls(spot) == []


# ── the Echo (a real Spotify Connect device) is untouched ─────────────────
def test_echo_keeps_the_spotify_web_api(ha, spot, spotify_hub):
    sp = tools(spotify_hub, make_ma(ha))
    out = sp["spotify_play"].run(
        {"query": "bohemian rhapsody", "device": "Living Room Echo"},
        ctx("pc1", "play bohemian rhapsody on the living room echo"))
    assert isinstance(out, str) and "Spotify device “Living Room Echo”" in out
    assert spot.last("PUT", "/v1/me/player/play")["query"]["device_id"] == \
        "dev-living"
    assert sp["spotify_control"].run(
        {"action": "pause", "device": "Living Room Echo"},
        ctx("pc1")) == "Spotify paused."
    assert sp["spotify_transfer"].run(
        {"device": "Living Room Echo"}, ctx("pc1")) == \
        "Spotify playback moved to “Living Room Echo”."
    assert plays(ha) == []
    assert not [s for s in ha.services if s["domain"] == "media_player"]


# ── control / transfer ─────────────────────────────────────────────────────
def test_control_an_unregistered_ma_player_by_name(ha, spot, spotify_hub):
    ha.find("media_player.streaming_stick_2")["state"] = "playing"
    line = tools(spotify_hub, make_ma(ha))["spotify_control"].run(
        {"action": "pause", "device": "Streaming Stick"}, ctx("pc1"))
    assert line == "Paused Streaming Stick."
    assert not spot.hits("PUT", "/v1/me/player/pause")


def test_transfer_to_the_show_plays_the_spotify_item(ha, spot, spotify_hub):
    spot.now = playing_snapshot(name="Mr. Brightside", device=ECHO)
    spot.now["item"]["artists"] = [{"name": "The Killers"}]
    out = tools(spotify_hub, make_ma(ha))["spotify_transfer"].run(
        {"device": "the Show"}, ctx("pc1", "move it to the show"))
    assert plays(ha) == [("media_player.riko_show", SP_URI)]
    assert out["playing"] is True and out["line"].endswith(
        "(Spotify via Music Assistant). Spotify paused.")
    assert spot.hits("PUT", "/v1/me/player/pause") == 1


def test_transfer_to_my_pc_goes_to_its_ma_player(ha, spot, spotify_hub):
    spot.now = playing_snapshot(name="Mr. Brightside", device=ECHO)
    spot.now["item"]["artists"] = [{"name": "The Killers"}]
    out = tools(spotify_hub, make_ma(ha))["spotify_transfer"].run(
        {"device": "my PC"}, ctx("show1"))
    assert plays(ha) == [(PC_EID, SP_URI)] and out["playing"] is True
    assert not any(r["method"] == "PUT" and r["path"] == "/v1/me/player"
                   for r in spot.log)


# ── music_default hint collapses to Music Assistant ───────────────────────
def test_music_default_spotify_collapses_to_the_ma_line():
    from hub.tools.registry import music_default_prompt
    names = ["tidal_play", "spotify_play"]
    for svc in ("tidal", "spotify"):
        line = music_default_prompt({"music_default": svc}, names,
                                    music_assistant=True)
        assert "through Music Assistant" in line and "Spotify" in line, svc
    # without an MA player the old rule stands (spotify = no line)
    assert music_default_prompt({"music_default": "spotify"}, names) == ""
