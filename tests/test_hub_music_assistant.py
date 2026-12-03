"""Round MA1, hub side (docs/MUSIC_ASSISTANT.md "Round MA1", docs/API.md
"Music Assistant").

Runs against tests/fake_ha_music_assistant.py — a fake of Home Assistant +
the Music Assistant integration rebuilt from a REAL capture (MA 2.10.15,
round MA1b: Python-repr template answers, unavailable players without
mass_player_type, instance-id search URIs, play_media answering 200 [] on
an unavailable player). Covers: the pinned TIDAL
media_id form, the exact play_media body, effect verification (playing +
title match vs "not confirmed"), routing (MA clients vs tidal_play_local
clients in the T3 order, the remembered player of an offline Show), the
not-installed / no-matching-player lines, the MA-search fallback, the
pause/next hook on spotify_control, registration passthrough, the status
route (+ hub key), and token safety (no request — let alone a token —
ever reaches a non-HA host; redirects are never followed).
"""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from fake_ha_music_assistant import (ENTRY_ID, FAKE_TOKEN, TRACK_URI,
                                     FakeHAMusicAssistant, ForeignHost)
from hub import music_assistant as mam
from hub.server import create_app
from hub.tools.spotify_tools import build_spotify_specs
from hub.tools.tidal_tools import build_tidal_specs

HALO = {"kind": "track", "id": "122190815",
        "url": "https://tidal.com/tracks/122190815", "title": "Halo",
        "artists": "Beyoncé"}


@pytest.fixture(autouse=True)
def _no_env_ha(monkeypatch):
    monkeypatch.delenv("RIKO_HA_URL", raising=False)
    monkeypatch.delenv("RIKO_HA_TOKEN", raising=False)


@pytest.fixture
def ha():
    srv = FakeHAMusicAssistant()
    yield srv
    srv.stop()


class TidalUpstream(Exception):
    """Same class NAME as hub/tidal.py's — the fallback classifies by name."""


class StubTidal:
    def __init__(self, row=None, error=None, configured=True):
        self.row = dict(row or HALO)
        self.error = error
        self._configured = configured
        self.calls = []

    def configured(self):
        return self._configured

    def resolve_play(self, text, kind=""):
        self.calls.append((text, kind))
        if self.error:
            raise self.error
        return dict(self.row)


class FakeChannel:
    def __init__(self, specs=(), records=(), dispatch_out=None):
        self._specs = list(specs)
        self._records = list(records)
        self.dispatch_out = dispatch_out or {"ok": True, "result": {}}
        self.dispatched = []

    def online_tool_specs(self):
        return list(self._specs)

    def online_clients(self):
        return list(self._records)

    def dispatch(self, spec, args, needs_approval=False, summary="",
                 wait_seconds=0):
        self.dispatched.append({"spec": spec, "args": args})
        return self.dispatch_out


def local_spec(client_id):
    return SimpleNamespace(name=f"{client_id.split('-')[0]}__tidal_play_local",
                           display="tidal_play_local", risk="act",
                           client_id=client_id, permission_override="",
                           permission_default="always")


SHOW = {"client_id": "show-1", "name": "Kitchen Show", "kind": "android",
        "seconds_since_seen": 5.0}
PC = {"client_id": "pc-1", "name": "Riko PC", "kind": "desktop",
      "seconds_since_seen": 30.0}


def make_ma(ha, sleeps=None, **kw):
    ma = mam.MusicAssistant(ha.url, FAKE_TOKEN,
                            sleep=(sleeps.append if sleeps is not None
                                   else (lambda s: None)), **kw)
    return ma


def register_show(ma, name="Riko Show"):
    ma.note_registration("show-1", {"kind": "sendspin", "name": name},
                         "Kitchen Show", "android")


def run_play(ma, tidal, channel, source="", args=None):
    spec = {s.name: s for s in build_tidal_specs(
        tidal, {}, channel, music_assistant=ma)}["tidal_play"]
    ctx = {"clients": channel, "persona": "riko"}
    if source:
        ctx["source"] = source
    return spec.run(args or {"query_or_id": "halo"}, ctx)


def ma_services(ha, service=None):
    return [s for s in ha.services if service is None
            or s["service"] == service]


# ── media_id form (pinned from MA server 2.10.15 helpers/uri.py) ──────────
def test_media_id_form_is_the_tidal_uri():
    assert mam.media_id_for("track", "122190815") == "tidal://track/122190815"
    assert mam.media_id_for("playlist", "1603d835-2107") \
        == "tidal://playlist/1603d835-2107"
    # the hub's own share link (tidal.com/tracks/<id>) would parse to MA's
    # BUILTIN stream provider, so it is never the media_id
    assert not mam.MEDIA_ID_FMT.startswith("https://")


# ── play through MA ───────────────────────────────────────────────────────
def test_show_play_sends_the_exact_play_media_body(ha):
    sleeps = []
    ma = make_ma(ha, sleeps)
    register_show(ma)
    out = run_play(ma, StubTidal(), FakeChannel(records=[SHOW, PC],
                                                specs=[local_spec("pc-1")]),
                   source="show-1")
    plays = ma_services(ha, "play_media")
    assert len(plays) == 1
    assert plays[0]["domain"] == "music_assistant"
    assert plays[0]["data"] == {"entity_id": "media_player.riko_show",
                                "media_id": "tidal://track/122190815",
                                "media_type": "track", "enqueue": "replace"}
    assert out["playing"] is True
    assert out["line"] == "Playing “Halo” by Beyoncé on Riko Show."
    assert "http" not in out["line"]
    assert out["device"] == "Riko Show" and out["via"] == "music_assistant"
    # the state is re-read after the (injectable) settle delay
    assert sleeps == [mam.PLAY_SETTLE_S] and mam.PLAY_SETTLE_S == 2.0
    assert any(r["path"] == "/api/states/media_player.riko_show"
               for r in ha.requests)


def test_not_confirmed_when_the_player_does_not_start(ha):
    ha.plays = False
    ma = make_ma(ha)
    register_show(ma)
    out = run_play(ma, StubTidal(), FakeChannel(records=[SHOW]),
                   source="show-1")
    assert out["playing"] is False
    assert out["line"].startswith(
        "Sent to Music Assistant, not confirmed playing yet")


def test_not_confirmed_when_a_different_title_plays(ha):
    ha.catalog["tidal://track/122190815"] = {"media_title": "Other Song"}
    ma = make_ma(ha)
    register_show(ma)
    out = run_play(ma, StubTidal(), FakeChannel(records=[SHOW]),
                   source="show-1")
    assert out["playing"] is False
    assert "not confirmed playing yet" in out["line"]


def test_player_name_match_is_case_and_space_insensitive(ha):
    ma = make_ma(ha)
    register_show(ma, name="  riko   SHOW ")
    out = run_play(ma, StubTidal(), FakeChannel(records=[SHOW]),
                   source="show-1")
    assert out["playing"] is True
    assert ma_services(ha, "play_media")[0]["data"]["entity_id"] \
        == "media_player.riko_show"


def test_no_matching_player_line(ha):
    ma = make_ma(ha)
    register_show(ma, name="Riko Den")
    out = run_play(ma, StubTidal(), FakeChannel(records=[SHOW]),
                   source="show-1")
    assert out["playing"] is False
    assert out["line"] == ("Music Assistant doesn't see the Show's player "
                           "yet — check Settings → Players in Music "
                           "Assistant.")
    assert not ma_services(ha, "play_media")


def test_not_installed_line_offers_the_link(ha):
    ha.installed = False
    ma = make_ma(ha)
    register_show(ma)
    out = run_play(ma, StubTidal(), FakeChannel(records=[SHOW]),
                   source="show-1")
    assert out["playing"] is False
    assert out["line"].startswith(mam.LINE_NOT_INSTALLED)
    assert "http" not in out["line"]
    assert out["link"] == HALO["url"]
    assert not ha.services


def test_album_and_artist_kinds(ha):
    ma = make_ma(ha)
    register_show(ma)
    album = {"kind": "album", "id": "77777", "url": "u", "title":
             "Some Album", "artists": "Some Band"}
    out = run_play(ma, StubTidal(album), FakeChannel(records=[SHOW]),
                   source="show-1")
    assert ma_services(ha, "play_media")[-1]["data"]["media_id"] \
        == "tidal://album/77777"
    assert ma_services(ha, "play_media")[-1]["data"]["media_type"] == "album"
    assert out["playing"] is True
    artist = {"kind": "artist", "id": "9", "url": "u", "title": "MA Artist",
              "artists": ""}
    ha.catalog["tidal://artist/9"] = {"media_title": "Hit",
                                      "media_artist": "MA Artist"}
    out = run_play(ma, StubTidal(artist), FakeChannel(records=[SHOW]),
                   source="show-1")
    body = ma_services(ha, "play_media")[-1]["data"]
    assert body["media_id"] == "tidal://artist/9"
    assert body["media_type"] == "artist"
    assert "radio_mode" not in body      # deprecated in MA 2.10.15
    assert out["playing"] is True


def test_ma_search_fallback_when_tidal_search_is_unavailable(ha):
    ma = make_ma(ha)
    register_show(ma)
    out = run_play(ma, StubTidal(error=TidalUpstream("TIDAL is down")),
                   FakeChannel(records=[SHOW]), source="show-1",
                   args={"query_or_id": "search hit"})
    search = ma_services(ha, "search")
    assert len(search) == 1 and search[0]["query"] == "return_response"
    assert search[0]["data"] == {"config_entry_id": ENTRY_ID,
                                 "name": "search hit",
                                 "media_type": ["track"], "limit": 5}
    # the entry comes from the config-entries route (real shape)
    assert any(r["path"] == "/api/config/config_entries/entry"
                            "?domain=music_assistant" for r in ha.requests)
    # MA's own URI (provider INSTANCE id) goes to play_media verbatim
    body = ma_services(ha, "play_media")[0]["data"]
    assert body["media_id"] == TRACK_URI
    assert TRACK_URI.startswith("tidal--") and body["media_type"] == "track"
    assert out["playing"] is True and "Chill Buster" in out["line"]
    assert "DJ Cutman" in out["line"] and out["search"] == "ma_search"


def test_search_entry_falls_back_to_the_template(ha):
    ha.entries_ok = False
    ma = make_ma(ha)
    register_show(ma)
    out = run_play(ma, StubTidal(error=TidalUpstream("TIDAL is down")),
                   FakeChannel(records=[SHOW]), source="show-1")
    assert ma_services(ha, "search")[0]["data"]["config_entry_id"] \
        == ENTRY_ID
    assert any("config_entry_id('media_player.riko_show')"
               in str((r["body"] or {}).get("template"))
               for r in ha.requests if r["path"] == "/api/template")
    assert out["playing"] is True


def test_tidal_found_nothing_is_not_a_fallback(ha):
    ma = make_ma(ha)
    register_show(ma)

    class TidalError(Exception):
        pass
    with pytest.raises(TidalError):
        run_play(ma, StubTidal(error=TidalError("TIDAL found nothing")),
                 FakeChannel(records=[SHOW]), source="show-1")
    # round MA1d: MA searched first (no real match for 'halo' there),
    # then the catalogue said nothing — nothing is played
    assert [s["service"] for s in ha.services] == ["search"]


# ── routing ───────────────────────────────────────────────────────────────
def test_desktop_tidal_play_local_unchanged(ha):
    ma = make_ma(ha)
    register_show(ma)
    channel = FakeChannel(specs=[local_spec("pc-1")], records=[SHOW, PC])
    out = run_play(ma, StubTidal(), channel, source="pc-1")
    assert channel.dispatched[0]["spec"].client_id == "pc-1"
    assert set(channel.dispatched[0]["args"]) == {"kind", "id", "url",
                                                  "title", "artist"}
    assert out["playing"] is True and "Riko PC" in out["line"]
    assert not ha.services


def test_no_ma_clients_means_no_ha_traffic(ha):
    ma = make_ma(ha)
    channel = FakeChannel(specs=[local_spec("pc-1")], records=[PC])
    out = run_play(ma, StubTidal(), channel, source="pc-1")
    assert out["playing"] is True
    assert ha.requests == []


def test_named_show_plays_through_ma_while_its_app_is_offline(ha):
    ma = make_ma(ha)
    register_show(ma)
    # only the PC is online; the owner names the Show (web chat: no source)
    channel = FakeChannel(specs=[local_spec("pc-1")], records=[PC])
    out = run_play(ma, StubTidal(), channel,
                   args={"query_or_id": "halo", "device": "the Show"})
    assert out["playing"] is True and "Riko Show" in out["line"]
    assert not channel.dispatched
    # nameless request with the Show offline → the online PC (most recent)
    out2 = run_play(ma, StubTidal(), channel)
    assert channel.dispatched and "Riko PC" in out2["line"]


def test_most_recent_client_wins_between_pc_and_show(ha):
    ma = make_ma(ha)
    register_show(ma)
    channel = FakeChannel(specs=[local_spec("pc-1")], records=[PC, SHOW])
    out = run_play(ma, StubTidal(), channel)
    assert out["via"] == "music_assistant"     # Show seen 5 s ago < 30 s
    pc_recent = dict(PC, seconds_since_seen=1.0)
    channel2 = FakeChannel(specs=[local_spec("pc-1")],
                           records=[pc_recent, SHOW])
    run_play(ma, StubTidal(), channel2)
    assert channel2.dispatched


def test_pick_target_order_unit():
    specs = [local_spec("pc-1")]
    records = {"pc-1": PC, "show-1": SHOW}
    mem = {"show-1": {"player": "Riko Show", "name": "Kitchen Show",
                      "kind": "android"}}
    assert mam.pick_target(specs, records, mem, source="android")[
        "client_id"] == "show-1"
    assert mam.pick_target(specs, records, mem, source="pc-1")[
        "client_id"] == "pc-1"
    t = mam.pick_target(specs, {"pc-1": PC}, mem, device="show")
    assert t["client_id"] == "show-1" and t["online"] is False
    assert mam.pick_target([], {}, mem) is None
    # MA1b: a NAMED device outranks the asking client, both ways
    t = mam.pick_target(specs, records, mem, source="pc-1", device="show")
    assert t["client_id"] == "show-1" and t["reason"] == "named"
    t = mam.pick_target(specs, records, mem, source="show-1", device="pc")
    assert t["client_id"] == "pc-1" and t["reason"] == "named"
    # a name that matches nothing falls through to the asking client
    t = mam.pick_target(specs, records, mem, source="pc-1", device="tv")
    assert t["client_id"] == "pc-1" and t["reason"] == "turn"


def test_named_show_wins_over_the_asking_pc(ha):
    ma = make_ma(ha)
    register_show(ma)
    channel = FakeChannel(specs=[local_spec("pc-1")], records=[PC, SHOW])
    out = run_play(ma, StubTidal(), channel, source="pc-1",
                   args={"query_or_id": "halo", "device": "on the Show"})
    assert out["via"] == "music_assistant" and out["playing"] is True
    assert not channel.dispatched
    # and "on my PC" asked at the Show hands off to the PC
    channel2 = FakeChannel(specs=[local_spec("pc-1")], records=[PC, SHOW])
    out2 = run_play(ma, StubTidal(), channel2, source="show-1",
                    args={"query_or_id": "halo", "device": "my PC"})
    assert channel2.dispatched[0]["spec"].client_id == "pc-1"
    assert "Riko PC" in out2["line"]


def test_tidal_play_offered_for_ma_alone(ha):
    ma = make_ma(ha)
    register_show(ma)
    tidal = StubTidal(configured=False)
    assert ma.available() is True               # primes the cache
    specs = {s.name: s for s in build_tidal_specs(tidal, {}, None,
                                                  music_assistant=ma)}
    assert specs["tidal_play"].available is True
    assert specs["tidal_search"].available is False
    no_ma = {s.name: s for s in build_tidal_specs(tidal, {}, None)}
    assert no_ma["tidal_play"].available is False


# ── pause / next on the Show (spotify_control hook) ───────────────────────
class StubSpotify:
    def __init__(self):
        self.controls = []

    def configured(self):
        return True

    def control(self, action, value=None):
        self.controls.append(action)
        return {"action": action}


def control(ma, spot, action, source, value=None, records=(SHOW, PC)):
    spec = {s.name: s for s in build_spotify_specs(
        spot, {}, music_assistant=ma)}["spotify_control"]
    assert spec.needs_ctx is True
    return spec.run({"action": action, "value": value},
                    {"clients": FakeChannel(records=list(records)),
                     "source": source})


def test_pause_and_next_on_the_show_go_through_ha(ha):
    ma = make_ma(ha)
    register_show(ma)
    spot = StubSpotify()
    run_play(ma, StubTidal(), FakeChannel(records=[SHOW]), source="show-1")
    assert control(ma, spot, "pause", "show-1") == "Paused Riko Show."
    assert ma_services(ha, "media_pause")[0]["data"] == {
        "entity_id": "media_player.riko_show"}
    assert control(ma, spot, "resume", "android") == \
        "Riko Show is playing again."
    line = control(ma, spot, "next", "show-1")
    assert line == "Skipped to the next track on Riko Show: “Next Song”."
    assert control(ma, spot, "volume", "show-1", 40) == \
        "Volume on Riko Show set to 40%."
    assert ma_services(ha, "volume_set")[0]["data"]["volume_level"] == 0.4
    assert spot.controls == []


def test_play_on_an_unavailable_player_sends_nothing(ha):
    ha.set_unavailable("media_player.riko_show")
    ma = make_ma(ha)
    register_show(ma)
    tidal = StubTidal()
    out = run_play(ma, tidal, FakeChannel(records=[SHOW]), source="show-1")
    assert out["playing"] is False
    assert out["line"] == ("Riko Show is offline in Music Assistant right "
                           "now (the Show app isn't connected).")
    assert not ma_services(ha, "play_media")
    assert tidal.calls == []
    # named from the PC while the Show app is closed: the same line
    channel = FakeChannel(specs=[local_spec("pc-1")], records=[PC])
    out = run_play(ma, StubTidal(), channel, source="pc-1",
                   args={"query_or_id": "halo", "device": "the Show"})
    assert out["line"].startswith("Riko Show is offline in Music Assistant")
    assert not channel.dispatched and not ma_services(ha, "play_media")


def test_named_device_control_from_the_pc(ha):
    ma = make_ma(ha)
    register_show(ma)
    spot = StubSpotify()
    run_play(ma, StubTidal(), FakeChannel(records=[SHOW]), source="show-1")
    spec = {s.name: s for s in build_spotify_specs(
        spot, {}, music_assistant=ma)}["spotify_control"]
    assert "device" in spec.parameters["properties"]
    ctx = {"clients": FakeChannel(records=[SHOW, PC]), "source": "pc-1"}
    assert spec.run({"action": "pause", "device": "the Show"}, ctx) == \
        "Paused Riko Show."
    assert ma_services(ha, "media_pause")[0]["data"] == {
        "entity_id": "media_player.riko_show"}
    # the Show app offline: a named device still routes (remembered)
    ctx_pc_only = {"clients": FakeChannel(records=[PC]), "source": "pc-1"}
    assert spec.run({"action": "resume", "device": "on the Show"},
                    ctx_pc_only) == "Riko Show is playing again."
    # without a device the PC's turn keeps going to Spotify
    assert spec.run({"action": "pause"}, ctx) == "Spotify paused."
    # a named non-MA device (the PC) asked at the Show → Spotify, never
    # the Show's own MA player
    ctx_show = {"clients": FakeChannel(records=[SHOW, PC]),
                "source": "show-1"}
    assert spec.run({"action": "next", "device": "my PC"}, ctx_show) == \
        "Skipped to the next Spotify track."
    assert not ma_services(ha, "media_next_track")
    assert spot.controls == ["pause", "next"]


def test_control_on_an_unavailable_player(ha):
    ma = make_ma(ha)
    register_show(ma)
    ha.set_unavailable("media_player.riko_show")
    spot = StubSpotify()
    spec = {s.name: s for s in build_spotify_specs(
        spot, {}, music_assistant=ma)}["spotify_control"]
    ctx = {"clients": FakeChannel(records=[SHOW, PC]), "source": "pc-1"}
    assert spec.run({"action": "pause", "device": "the Show"}, ctx) == (
        "Riko Show is offline in Music Assistant right now (the Show app "
        "isn't connected).")
    assert spot.controls == []
    # the Show's own turn: nothing plays through MA there → Spotify
    assert control(ma, spot, "pause", "show-1") == "Spotify paused."
    assert not [s for s in ha.services if s["domain"] == "media_player"]


def test_control_falls_back_to_spotify(ha):
    ma = make_ma(ha)
    register_show(ma)
    spot = StubSpotify()
    # Show's MA player is idle → Spotify as before
    assert control(ma, spot, "pause", "show-1") == "Spotify paused."
    # the desktop's turn never touches MA
    run_play(ma, StubTidal(), FakeChannel(records=[SHOW]), source="show-1")
    assert control(ma, spot, "pause", "pc-1") == "Spotify paused."
    assert spot.controls == ["pause", "pause"]
    assert not ma_services(ha, "media_pause")
    # no MA wired: the spec keeps its old one-argument shape
    spec = {s.name: s for s in build_spotify_specs(spot, {})}[
        "spotify_control"]
    assert spec.needs_ctx is False
    assert spec.run({"action": "next"}) == "Skipped to the next Spotify track."


# ── players / status ──────────────────────────────────────────────────────
def test_players_from_integration_entities(ha):
    ma = make_ma(ha)
    # names stripped (the real friendly_name has a trailing space)
    names = sorted(p["name"] for p in ma.players())
    assert names == ["Riko Show", "Streaming Stick"]   # no TV, no button
    tpl = [r for r in ha.requests if r["path"] == "/api/template"]
    t = tpl[0]["body"]["template"]
    assert "integration_entities('music_assistant')" in t
    assert "select('match', 'media_player\\.')" in t and "tojson" in t


def test_unavailable_player_is_seen_through_the_template(ha):
    ha.set_unavailable("media_player.riko_show")
    attrs = ha.find("media_player.riko_show")["attributes"]
    assert "mass_player_type" not in attrs       # the real shape
    ma = make_ma(ha)
    rows = {p["entity_id"]: p for p in ma.players()}
    assert rows["media_player.riko_show"]["state"] == "unavailable"
    assert rows["media_player.riko_show"]["name"] == "Riko Show"
    # the attribute fallback alone would miss it (why the template wins)
    ha.template_ok = False
    assert "media_player.riko_show" not in {
        p["entity_id"] for p in ma.players()}


def test_parse_entity_list_accepts_every_real_shape():
    want = ["media_player.a", "media_player.riko_show"]
    assert mam.parse_entity_list(want) == want                # JSON-typed
    assert mam.parse_entity_list('["media_player.a", '
                                 '"media_player.riko_show"]') == want
    # the plain `| list` template renders a Python repr (real capture)
    assert mam.parse_entity_list(
        "['button.x_favourite_current_song', 'media_player.a', "
        "'media_player.riko_show']") == [
        "button.x_favourite_current_song", *want]
    assert mam.parse_entity_list("not a list") is None
    assert mam.parse_entity_list("__import__('os')") is None
    assert mam.parse_entity_list({"a": 1}) is None


def test_python_repr_template_answer_still_lists_players(ha, monkeypatch):
    # an HA that renders the old Python-repr text: still parsed, button.*
    # entities still dropped
    monkeypatch.setattr(mam, "TEMPLATE_PLAYERS",
                        "{{ integration_entities('music_assistant') "
                        "| list }}")
    ma = make_ma(ha)
    assert sorted(p["entity_id"] for p in ma.players()) == [
        "media_player.riko_show", "media_player.streaming_stick_2"]


def test_players_attribute_fallback_when_template_fails(ha):
    ha.template_ok = False
    ma = make_ma(ha)
    assert sorted(p["entity_id"] for p in ma.players()) == [
        "media_player.riko_show", "media_player.streaming_stick_2"]


def test_status_route(tmp_path, ha):
    c = TestClient(create_app(tmp_path / "h1", api_key="hubkey",
                              mcp_defaults={"ha_url": ha.url,
                                            "ha_token": FAKE_TOKEN}))
    assert c.get("/api/music-assistant/status").status_code == 401
    h = {"Authorization": "Bearer hubkey"}
    r = c.get("/api/music-assistant/status", headers=h)
    assert r.status_code == 200
    body = r.json()
    assert body["configured"] is True and body["available"] is True
    assert {"entity_id": "media_player.riko_show", "name": "Riko Show",
            "state": "idle"} in body["players"]
    assert set(body) == {"configured", "available", "players"}
    assert FAKE_TOKEN not in r.text
    ha.installed = False
    body = c.get("/api/music-assistant/status", headers=h).json()
    assert body == {"configured": True, "available": False, "players": []}
    c2 = TestClient(create_app(tmp_path / "h2"))
    assert c2.get("/api/music-assistant/status").json() == {
        "configured": False, "available": False, "players": []}


def test_registration_passthrough_remembers_the_player(tmp_path, ha):
    app = create_app(tmp_path / "h3", mcp_defaults={"ha_url": ha.url,
                                                   "ha_token": FAKE_TOKEN})
    c = TestClient(app)
    reg = {"name": "Kitchen Show", "kind": "android", "tools": [],
           "music_player": {"kind": "sendspin", "name": "Riko Show"}}
    assert c.post("/api/clients/show-1/register", json=reg).status_code == 200
    ma = app.state.music_assistant
    assert ma.remembered()["show-1"]["player"] == "Riko Show"
    # an app going away keeps the memory (offline Show still plays via MA)
    c.delete("/api/clients/show-1")
    assert "show-1" in ma.remembered()
    # survives a hub restart (store-backed)
    app2 = create_app(tmp_path / "h3", mcp_defaults={"ha_url": ha.url,
                                                    "ha_token": FAKE_TOKEN})
    assert "show-1" in app2.state.music_assistant.remembered()
    # junk is ignored; a registration without music_player forgets it
    reg_bad = dict(reg, music_player={"kind": "airplay", "name": "x"})
    c.post("/api/clients/show-1/register", json=reg_bad)
    assert "show-1" not in ma.remembered()


# ── token safety ──────────────────────────────────────────────────────────
def test_no_token_ever_leaves_for_a_foreign_host(ha):
    foreign = ForeignHost()
    try:
        ma = make_ma(ha)
        register_show(ma)
        # every HA answer redirects to a foreign host: never followed
        ha.redirect_to = foreign.url
        assert ma.status()["available"] is False
        out = run_play(ma, StubTidal(), FakeChannel(records=[SHOW]),
                       source="show-1")
        assert out["playing"] is False
        assert foreign.requests == []
        assert all(r["auth"] == f"Bearer {FAKE_TOKEN}" for r in ha.requests)
        assert FAKE_TOKEN not in out["line"]
        # a search answer carrying a foreign URL is never fetched either
        ha.redirect_to = ""
        ha.search_results["tracks"][0]["uri"] = foreign.url + "/x.flac"
        ha.search_results["tracks"][0]["image"] = foreign.url + "/a.png"
        run_play(ma, StubTidal(error=TidalUpstream("down")),
                 FakeChannel(records=[SHOW]), source="show-1")
        assert foreign.requests == []
    finally:
        foreign.stop()


def test_request_refuses_absolute_or_non_api_paths(ha):
    ma = make_ma(ha)
    with pytest.raises(mam.MaError):
        ma._request("GET", "http://198.51.100.7/api/states")
    with pytest.raises(mam.MaError):
        ma.call("media_player", "../../x", {})
    assert ha.requests == []


def test_unreachable_ha_is_a_plain_line():
    dead = FakeHAMusicAssistant()
    url = dead.url
    dead.stop()
    ma = mam.MusicAssistant(url, FAKE_TOKEN, sleep=lambda s: None)
    register_show(ma)
    assert ma.status() == {"configured": True, "available": False,
                           "players": []}
    out = run_play(ma, StubTidal(), FakeChannel(records=[SHOW]),
                   source="show-1")
    assert out["line"].startswith(mam.LINE_NOT_INSTALLED)


def test_web_tidal_card_has_the_status_line():
    from pathlib import Path
    page = (Path(__file__).resolve().parent.parent / "hub" / "static"
            / "index.html").read_text(encoding="utf-8")
    assert 'id="td-ma"' in page
    assert 'api("/api/music-assistant/status")' in page
    assert "Music Assistant: not installed" in page
    assert "Music Assistant: ready — players: " in page


def test_music_default_hint_counts_the_ma_player(ha):
    from hub.tools.registry import music_default_prompt
    ma = make_ma(ha)
    register_show(ma)
    assert ma.source_has_player("show-1") and ma.source_has_player("android")
    assert not ma.source_has_player("desktop")
    assert not ma.source_has_player("")
    # the server appends this pseudo name for such a source (hub/server.py)
    names = ["tidal_play", "music_assistant__tidal_play_local"]
    assert "TIDAL" in music_default_prompt({"music_default": "tidal"}, names)
