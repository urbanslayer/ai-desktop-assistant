"""Round MA1c (docs/API.md "Wrong-tool redirect"): spotify_* calls that
name the Show — or come FROM the Show while its default is TIDAL — are
redirected hub-side to Music Assistant instead of failing on Spotify's
device lookup.

The live bug (2026-12-02): "Play the song Chill Buster lofi hip hop mix by
DJ Cutman on the Show please." (source web) → the model called
`spotify_play {query, device: "the Show"}`, which failed with "no Spotify
Connect device named “the show” is online right now". These tests replay
that exact call against the real SpotifyHub (fake Spotify) and the
contract-built fake HA + Music Assistant.
"""
import json
import time

import pytest
from fastapi.testclient import TestClient

from fake_ha_music_assistant import (FAKE_TOKEN, TRACK_URI,
                                     FakeHAMusicAssistant)
from fake_spotify import DEVICE_ECHO, DEVICE_RIKO, FakeSpotify, \
    playing_snapshot
from hub import music_assistant as mam
from hub.server import create_app
from hub.spotify import SpotifyError, SpotifyNoDevice
from hub.tools import spotify_tools
from hub.tools.spotify_tools import build_spotify_specs
from hub.tools.tidal_tools import build_tidal_specs
from test_hub_tools import ScriptedLLM

LIVE_QUERY = "Chill Buster lofi hip hop mix DJ Cutman"
CHILL = {"kind": "track", "id": "102094077",
         "url": "https://tidal.com/tracks/102094077",
         "title": "Chill Buster", "artists": "DJ Cutman"}
# round MA1d: Music Assistant searches first and matches the real hit, so
# its own instance URI is what plays (the TIDAL catalogue isn't asked)
CHILL_URI = TRACK_URI
CHILL_MA_LINE = ('Playing “Chill Buster [From "Deltarune"]” by DJ Cutman '
                 'on Riko Show (TIDAL via Music Assistant).')
LIVING_ECHO = dict(DEVICE_ECHO, id="dev-living", name="Living Room Echo",
                   is_active=False)
FULL_SCOPES = ("user-read-playback-state user-modify-playback-state "
               "user-read-currently-playing user-library-modify "
               "playlist-read-private playlist-read-collaborative "
               "user-library-read")

# the live registration (anonymised id): the Show's app, kind android,
# named 'Echo Show', with its Music Assistant player 'Riko Show'
SHOW_REC = {"client_id": "show1", "name": "Echo Show", "kind": "android",
            "seconds_since_seen": 2.0, "prefs": {"music_default": "tidal"}}
PC_REC = {"client_id": "pc1", "name": "Riko PC", "kind": "desktop",
          "seconds_since_seen": 20.0, "prefs": {}}


@pytest.fixture(autouse=True)
def _no_env_ha(monkeypatch):
    monkeypatch.delenv("RIKO_HA_URL", raising=False)
    monkeypatch.delenv("RIKO_HA_TOKEN", raising=False)


@pytest.fixture
def ha():
    srv = FakeHAMusicAssistant()
    srv.catalog[CHILL_URI] = {"media_title": "Chill Buster",
                              "media_artist": "DJ Cutman",
                              "media_album_name": "Chill Buster"}
    yield srv
    srv.stop()


@pytest.fixture
def spot():
    srv = FakeSpotify()
    srv.devices = [dict(DEVICE_RIKO), LIVING_ECHO]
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


class StubTidal:
    def __init__(self, row=None):
        self.row = dict(row or CHILL)
        self.calls = []

    def configured(self):
        return True

    def resolve_play(self, text, kind=""):
        self.calls.append((text, kind))
        return dict(self.row)


class Channel:
    """The client channel surface the spotify/tidal tools read."""

    def __init__(self, records=(SHOW_REC, PC_REC), specs=()):
        self.records = [dict(r) for r in records]
        self.specs = list(specs)
        self.dispatched = []

    def online_clients(self):
        return [dict(r) for r in self.records]

    def online_tool_specs(self):
        return list(self.specs)

    def client_prefs(self, source):
        src = str(source or "").lower()
        for r in self.records:
            if src and (r["kind"] == src or r["client_id"].lower() == src):
                return dict(r.get("prefs") or {})
        return {}

    def dispatch(self, spec, args, needs_approval=False, summary="",
                 wait_seconds=0):
        self.dispatched.append({"spec": spec, "args": args})
        return {"ok": True, "result": {}}


def make_ma(ha):
    ma = mam.MusicAssistant(ha.url, FAKE_TOKEN, sleep=lambda s: None)
    ma.note_registration("show1", {"kind": "sendspin", "name": "Riko Show"},
                         "Echo Show", "android")
    return ma


def specs(hub, ma, tidal=None):
    return {s.name: s for s in build_spotify_specs(
        hub, {}, music_assistant=ma, tidal=tidal or StubTidal())}


def ctx(source="web", user_text="", records=(SHOW_REC, PC_REC)):
    return {"clients": Channel(records), "source": source,
            "user_text": user_text, "persona": "riko"}


def plays(ha):
    return [s for s in ha.services if s["service"] == "play_media"]


def spotify_hits(spot):
    return [r for r in spot.log
            if r["path"].startswith("/v1/me/player")]


# ── the exact live call ───────────────────────────────────────────────────
def test_live_call_spotify_play_the_show_plays_through_ma(
        ha, spot, spotify_hub):
    tidal = StubTidal()
    out = specs(spotify_hub, make_ma(ha), tidal)["spotify_play"].run(
        {"query": LIVE_QUERY, "device": "the Show"},
        ctx("web", "Play the song Chill Buster lofi hip hop mix by DJ "
                   "Cutman on the Show please."))
    assert isinstance(out, dict)
    assert [(p["domain"], p["data"]) for p in plays(ha)] == [
        ("music_assistant", {"entity_id": "media_player.riko_show",
                             "media_id": CHILL_URI, "media_type": "track",
                             "enqueue": "replace"})]
    assert out["playing"] is True
    assert out["line"] == CHILL_MA_LINE
    assert out["device"] == "Riko Show" and out["via"] == "music_assistant"
    assert out["redirected_from"] == "spotify"
    assert tidal.calls == [] and out["search"] == "ma_search"
    # the redirect happens BEFORE any Spotify device lookup or play
    assert spotify_hits(spot) == []


def test_named_variants_all_reach_the_show(ha, spot, spotify_hub):
    ma = make_ma(ha)
    for words in ("the Show", "Echo Show", "Riko Show", "on the show",
                  "my echo show"):
        ha.services.clear()
        out = specs(spotify_hub, ma)["spotify_play"].run(
            {"query": "chill buster", "device": words}, ctx())
        assert out["device"] == "Riko Show", words
        assert len(plays(ha)) == 1, words
    assert spotify_hits(spot) == []


def test_named_show_while_its_app_is_offline(ha, spot, spotify_hub):
    # the remembered player still plays (MA1 rule); the PC asked
    out = specs(spotify_hub, make_ma(ha))["spotify_play"].run(
        {"query": LIVE_QUERY, "device": "the Show"},
        ctx("desktop", records=(PC_REC,)))
    assert out["playing"] is True and "Riko Show" in out["line"]


def test_offline_ma_player_is_a_plain_line_never_spotify(ha, spot,
                                                         spotify_hub):
    ha.set_unavailable("media_player.riko_show")
    out = specs(spotify_hub, make_ma(ha))["spotify_play"].run(
        {"query": LIVE_QUERY, "device": "the Show"}, ctx())
    assert out["playing"] is False
    assert out["line"].startswith("Riko Show is offline in Music Assistant")
    assert plays(ha) == [] and spotify_hits(spot) == []


# ── real Spotify devices keep Spotify ─────────────────────────────────────
def test_real_spotify_device_name_still_uses_spotify(ha, spot, spotify_hub):
    ma = make_ma(ha)
    out = specs(spotify_hub, ma)["spotify_play"].run(
        {"query": "bohemian rhapsody", "device": "Living Room Echo"}, ctx())
    assert isinstance(out, str)
    assert "Spotify device “Living Room Echo”" in out
    play = spot.last("PUT", "/v1/me/player/play")
    assert play["query"]["device_id"] == "dev-living"
    assert plays(ha) == []
    # the desktop player too
    out = specs(spotify_hub, ma)["spotify_play"].run(
        {"query": "bohemian rhapsody", "device": "Riko"}, ctx())
    assert "Spotify device “Riko”" in out and plays(ha) == []


def test_unknown_non_ma_device_still_fails_on_spotify(ha, spot, spotify_hub):
    with pytest.raises(SpotifyNoDevice, match="Living Room Echo"):
        specs(spotify_hub, make_ma(ha))["spotify_play"].run(
            {"query": "bohemian rhapsody", "device": "my phone"}, ctx())
    assert plays(ha) == []


def test_spotify_no_device_falls_back_to_a_matching_ma_name(ha, spot,
                                                           spotify_hub):
    ma = make_ma(ha)
    # not every word names the Show ('kitchen') → Spotify first; Spotify
    # has no such device → the loose match redirects instead of failing
    out = specs(spotify_hub, ma)["spotify_play"].run(
        {"query": LIVE_QUERY, "device": "the kitchen show"}, ctx())
    assert out["device"] == "Riko Show" and out["playing"] is True
    assert any(r["path"] == "/v1/me/player/devices" for r in spot.log)
    assert not spot.hits("PUT", "/v1/me/player/play")
    # an MA player nobody registered, named by its MA name
    ha.catalog[CHILL_URI] = {"media_title": "Chill Buster",
                             "media_artist": "DJ Cutman"}
    ha.services.clear()
    out = specs(spotify_hub, ma)["spotify_play"].run(
        {"query": LIVE_QUERY, "device": "Streaming Stick"}, ctx())
    assert [p["data"]["entity_id"] for p in plays(ha)] == [
        "media_player.streaming_stick_2"]
    assert "on Streaming Stick (TIDAL via Music Assistant)" in out["line"]


def test_without_ma_the_spotify_error_is_unchanged(spot, spotify_hub):
    spec = {s.name: s for s in build_spotify_specs(spotify_hub, {})}[
        "spotify_play"]
    with pytest.raises(SpotifyError, match="no Spotify Connect device"):
        spec.run({"query": LIVE_QUERY, "device": "the Show"}, ctx())


# ── requests FROM the Show (music_default tidal) ──────────────────────────
def test_show_turn_without_a_device_goes_to_ma(ha, spot, spotify_hub):
    out = specs(spotify_hub, make_ma(ha))["spotify_play"].run(
        {"query": LIVE_QUERY}, ctx("android", "play chill buster please"))
    assert out["device"] == "Riko Show" and len(plays(ha)) == 1
    assert spotify_hits(spot) == []
    # by client id too
    ha.services.clear()
    out = specs(spotify_hub, make_ma(ha))["spotify_play"].run(
        {"query": LIVE_QUERY}, ctx("show1", "play chill buster"))
    assert out["device"] == "Riko Show" and len(plays(ha)) == 1


def test_show_turn_that_names_spotify_plays_through_ma(ha, spot,
                                                       spotify_hub):
    # round MA6a: the Show's MA player plays Spotify too (Spotify items
    # preferred; ranking pinned in tests/test_ma6_provider_preference.py)
    ma = make_ma(ha)
    out = specs(spotify_hub, ma)["spotify_play"].run(
        {"query": "chill buster"},
        ctx("android", "Play Chill Buster on Spotify"))
    assert isinstance(out, dict) and out["device"] == "Riko Show"
    assert len(plays(ha)) == 1 and spotify_hits(spot) == []


def test_other_clients_and_prefs(ha, spot, spotify_hub):
    ma = make_ma(ha)
    # the desktop's turn (no MA player registered for it here): Spotify
    out = specs(spotify_hub, ma)["spotify_play"].run(
        {"query": "bohemian rhapsody"}, ctx("desktop", "play queen"))
    assert isinstance(out, str)
    # web chat (no device): Spotify as before
    out = specs(spotify_hub, ma)["spotify_play"].run(
        {"query": "bohemian rhapsody"}, ctx("web", "play queen"))
    assert isinstance(out, str)
    assert plays(ha) == []
    # a Show whose default says 'spotify' (MA6a: collapses to Music
    # Assistant) plays on its own MA player
    show_spotify = dict(SHOW_REC, prefs={"music_default": "spotify"})
    out = specs(spotify_hub, ma)["spotify_play"].run(
        {"query": "chill buster"},
        ctx("android", "play chill buster", records=(show_spotify,)))
    assert isinstance(out, dict) and out["device"] == "Riko Show"


# ── control / transfer ────────────────────────────────────────────────────
def test_control_named_show_routes_to_ma_and_never_spotify(ha, spot,
                                                          spotify_hub):
    ma = make_ma(ha)
    sp = specs(spotify_hub, ma)
    # idle player: a plain line, Spotify untouched
    line = sp["spotify_control"].run({"action": "pause", "device": "the Show"},
                                     ctx())
    assert line == ("Nothing to pause on Riko Show right now (Music "
                    "Assistant player is idle).")
    assert spotify_hits(spot) == []
    # volume works on an idle player
    assert sp["spotify_control"].run(
        {"action": "volume", "value": 30, "device": "the Show"}, ctx()) == \
        "Volume on Riko Show set to 30%."
    sp["spotify_play"].run({"query": LIVE_QUERY, "device": "the Show"}, ctx())
    assert sp["spotify_control"].run(
        {"action": "pause", "device": "Echo Show"}, ctx()) == \
        "Paused Riko Show."
    assert not spot.hits("PUT", "/v1/me/player/pause")


def test_control_on_a_real_spotify_device_uses_spotify(ha, spot,
                                                       spotify_hub):
    ma = make_ma(ha)
    sp = specs(spotify_hub, ma)
    sp["spotify_play"].run({"query": LIVE_QUERY, "device": "the Show"}, ctx())
    line = sp["spotify_control"].run(
        {"action": "pause", "device": "Living Room Echo"}, ctx())
    assert line == "Spotify paused."
    assert not [s for s in ha.services if s["service"] == "media_pause"]


def test_transfer_to_the_show_plays_the_track_from_tidal(ha, spot,
                                                         spotify_hub):
    spot.now = playing_snapshot(name="Chill Buster")
    spot.now["item"]["artists"] = [{"name": "DJ Cutman"}]
    tidal = StubTidal()
    sp = specs(spotify_hub, make_ma(ha), tidal)
    assert sp["spotify_transfer"].needs_ctx is True
    out = sp["spotify_transfer"].run({"device": "the Show"}, ctx())
    assert out["playing"] is True
    assert out["line"] == CHILL_MA_LINE + " Spotify paused."
    assert tidal.calls == []
    assert spot.hits("PUT", "/v1/me/player/pause") == 1
    assert not any(r["method"] == "PUT" and r["path"] == "/v1/me/player"
                   for r in spot.log)


def test_transfer_to_a_spotify_device_is_unchanged(ha, spot, spotify_hub):
    out = specs(spotify_hub, make_ma(ha))["spotify_transfer"].run(
        {"device": "Living Room Echo"}, ctx())
    assert out == "Spotify playback moved to “Living Room Echo”."
    assert plays(ha) == []


# ── desktop TIDAL hand-off unaffected ─────────────────────────────────────
def test_desktop_tidal_play_local_unaffected(ha):
    from types import SimpleNamespace
    pc_spec = SimpleNamespace(name="desktop__tidal_play_local",
                              display="tidal_play_local", risk="act",
                              client_id="pc1", permission_override="",
                              permission_default="always")
    channel = Channel(specs=[pc_spec])
    spec = {s.name: s for s in build_tidal_specs(
        StubTidal(), {}, channel, music_assistant=make_ma(ha))}["tidal_play"]
    out = spec.run({"query_or_id": "chill buster", "device": "my PC"},
                   {"clients": channel, "source": "desktop"})
    assert out["playing"] is True and out["device"] == "Riko PC"
    assert channel.dispatched and plays(ha) == []


# ── matcher + description ─────────────────────────────────────────────────
def test_named_client_is_strict_on_words():
    mem = {"show1": {"player": "Riko Show", "name": "Echo Show",
                     "kind": "android"}}
    for yes in ("the Show", "Echo Show", "riko show", "the echo show"):
        assert mam.named_client(mem, yes) == "show1", yes
    for no in ("Living Room Echo", "my phone", "the speaker", "Hallway Dot",
               "", "the"):
        assert mam.named_client(mem, no) is None, no
    assert mam.named_client(mem, "kitchen echo", loose=True) == "show1"
    assert mam.named_client(mem, "my phone", loose=True) is None
    # 'Riko' (the desktop's Spotify player) is word-matched here; the
    # spotify tools exclude the Spotify device_name before asking (see
    # test_real_spotify_device_name_still_uses_spotify)


def test_spotify_play_description_points_the_show_at_tidal():
    desc = spotify_tools.DESCRIPTIONS["spotify_play"]
    assert "Music Assistant" in desc and "tidal_play" in desc
    assert len(desc) < 720


# ── through a real chat turn ──────────────────────────────────────────────
def test_live_turn_through_the_chat_route(tmp_path, ha, spot):
    llm = ScriptedLLM([
        {"content": "", "tool_calls": [{
            "id": "c1", "name": "spotify_play",
            "arguments": json.dumps({"query": LIVE_QUERY,
                                     "device": "the Show"})}]},
        {"content": "It's playing on the Show now."}])
    try:
        app = create_app(
            tmp_path / "hubchat",
            llm_defaults={"base_url": llm.base_url, "model": "auto",
                          "max_tokens": 1024},
            tools_defaults={"enabled": True,
                            "searxng_url": "http://127.0.0.1:9"},
            tidal_defaults={"client_id": "CID", "client_secret": "SECRET"},
            spotify_defaults={"accounts_url": spot.base,
                              "api_url": spot.base + "/v1"},
            mcp_defaults={"ha_url": ha.url, "ha_token": FAKE_TOKEN})
        c = TestClient(app)
        assert c.put("/api/settings", json={"spotify": {
            "enabled": True, "client_id": "cid", "device_name": "Riko"}}
        ).status_code == 200
        app.state.store.set_json("spotify_tokens", {
            "access_token": "ACCESS-SEED", "refresh_token": "R1",
            "expires_at": time.time() + 3600, "scope": FULL_SCOPES})
        app.state.music_assistant.sleep = lambda s: None
        app.state.tidal_hub.resolve_play = StubTidal().resolve_play
        r = c.post("/api/clients/show1/register", json={
            "name": "Echo Show", "kind": "android", "tools": [],
            "prefs": {"music_default": "tidal"},
            "music_player": {"kind": "sendspin", "name": "Riko Show"}})
        assert r.status_code == 200, r.text
        r = c.post("/api/chat", json={
            "persona": "riko", "source": "web",
            "text": "Play the song Chill Buster lofi hip hop mix by DJ "
                    "Cutman on the Show please."})
        assert r.status_code == 200, r.text
        assert [p["data"]["entity_id"] for p in plays(ha)] == [
            "media_player.riko_show"]
        assert plays(ha)[0]["data"]["media_id"] == CHILL_URI
        tool_msgs = [m for m in llm.chat_requests[-1]["messages"]
                     if m.get("role") == "tool"]
        assert tool_msgs and "on Riko Show (TIDAL via Music Assistant)" \
            in tool_msgs[-1]["content"]
        assert spotify_hits(spot) == []
    finally:
        llm.stop()
