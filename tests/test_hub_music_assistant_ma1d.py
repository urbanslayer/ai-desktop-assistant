"""Round MA1d (docs/MUSIC_ASSISTANT.md "Round MA1d"): for a Music
Assistant target the hub searches through MUSIC ASSISTANT first (the
owner's library for playlists, MA's catalogue search with a best-match
pick otherwise), the TIDAL developer catalogue is only the fallback, and
shuffle/repeat go through HA's media_player.shuffle_set / repeat_set with
the effect verified from the entity's attributes.

Built from the REAL captures in tests/fake_ha_music_assistant.py (MA
2.10.15, 2026-12-03) and the two live requests that failed:
  A) "can you please play hide and seek by i-dle on the show?" →
     tidal_play {query_or_id: 'Hide and Seek (G)I-DLE', device: 'the Show'}
     (the TIDAL catalogue found only covers, then hit TidalQuota);
  B) "can you shuffle my anime playlist, on the show, please?" (she said
     only Spotify can shuffle).
"""
import json

import pytest
from fastapi.testclient import TestClient

from fake_ha_music_assistant import (ANIME_URI, ENTRY_ID, FAKE_TOKEN,
                                     IDLE_TRACK_URI, FakeHAMusicAssistant,
                                     cover_track, idle_search_response,
                                     real_search_response)
from hub import music_assistant as mam
from hub import tool_gate
from hub.server import create_app
from hub.tools import spotify_tools, tidal_tools
from hub.tools.spotify_tools import build_spotify_specs
from hub.tools.tidal_tools import build_tidal_specs
from test_hub_music_assistant import (PC, SHOW, FakeChannel, StubSpotify,
                                      StubTidal, local_spec, make_ma,
                                      register_show)
from test_hub_tools import ScriptedLLM

LIVE_A = "can you please play hide and seek by i-dle on the show?"
LIVE_B = "can you shuffle my anime playlist, on the show, please?"
SHOW_EID = "media_player.riko_show"


class TidalQuota(Exception):
    """Same class NAME as hub/tidal.py's (the fallback classifies by name)."""


@pytest.fixture(autouse=True)
def _no_env_ha(monkeypatch):
    monkeypatch.delenv("RIKO_HA_URL", raising=False)
    monkeypatch.delenv("RIKO_HA_TOKEN", raising=False)


@pytest.fixture
def ha():
    srv = FakeHAMusicAssistant()
    srv.search_results = idle_search_response()
    yield srv
    srv.stop()


def svc(ha, service=None):
    return [s for s in ha.services if service is None
            or s["service"] == service]


def play(ma, tidal, args, user_text="", source="pc-1", records=(PC,),
         specs=()):
    channel = FakeChannel(specs=list(specs), records=list(records))
    spec = {s.name: s for s in build_tidal_specs(
        tidal, {}, channel, music_assistant=ma)}["tidal_play"]
    ctx = {"clients": channel, "persona": "riko", "source": source,
           "user_text": user_text}
    return spec.run(args, ctx), channel


# ── pure helpers ──────────────────────────────────────────────────────────
def _rows(resp):
    return [mam._media_row(t, "track") for t in resp["tracks"]]


def test_pick_hit_matches_g_i_dle_to_i_dle():
    rows = _rows(idle_search_response())
    hit = mam.pick_hit(rows, "Hide and Seek (G)I-DLE")
    assert hit["uri"] == IDLE_TRACK_URI
    # the cover listed FIRST still loses to the artist match
    rows_rev = list(reversed(rows))
    assert mam.pick_hit(rows_rev, "Hide and Seek (G)I-DLE")["uri"] \
        == IDLE_TRACK_URI
    # only the cover: the leftover words '(G)I-DLE' are unexplained
    only_cover = _rows({"tracks": [cover_track()]})
    assert mam.pick_hit(only_cover, "Hide and Seek (G)I-DLE") is None
    # explicit artist: the cover is never picked
    assert mam.pick_hit(only_cover, "hide and seek", "i-dle") is None
    assert mam.pick_hit(rows, "hide and seek", "(G)I-DLE")["uri"] \
        == IDLE_TRACK_URI
    # the old live query keeps matching the versioned real hit
    chill = _rows(real_search_response())
    assert mam.pick_hit(chill, "Chill Buster lofi hip hop mix DJ Cutman")
    assert mam.pick_hit(chill, "halo") is None


def test_query_parsing_and_modes():
    assert mam.split_query("hide and seek by i-dle") == ("hide and seek",
                                                         "i-dle")
    assert mam.split_query("Hide and Seek (G)I-DLE") == (
        "Hide and Seek (G)I-DLE", "")
    assert mam.split_query("x", "Y") == ("x", "Y")
    assert mam.playlist_name("my anime playlist") == "anime"
    assert mam.playlist_name("Anime") == "Anime"
    assert mam.is_playlist_request("my anime playlist")
    assert mam.is_playlist_request("anime", "playlist")
    assert not mam.is_playlist_request("Hide and Seek")
    for yes in (LIVE_B, "play it shuffled", "put my playlist on random",
                "Shuffle the Show please"):
        assert mam.wants_shuffle(yes), yes
    for no in ("play anime", "don't shuffle it", "play it without shuffle",
               "turn shuffle off", ""):
        assert not mam.wants_shuffle(no), no
    assert [mam.repeat_mode(v) for v in ("off", "all", "one", "track",
                                         True, False, None, "weird")] == \
        ["off", "all", "one", "one", "all", "off", "", ""]


# ── live request A ────────────────────────────────────────────────────────
def test_live_a_hide_and_seek_plays_from_ma_search(ha):
    ma = make_ma(ha)
    register_show(ma)
    tidal = StubTidal(error=TidalQuota("TIDAL rate limit hit"))
    out, channel = play(ma, tidal, {"query_or_id": "Hide and Seek (G)I-DLE",
                                    "device": "the Show"}, user_text=LIVE_A)
    search = svc(ha, "search")
    assert search[0]["query"] == "return_response"
    assert search[0]["data"] == {"config_entry_id": ENTRY_ID,
                                 "name": "Hide and Seek (G)I-DLE",
                                 "media_type": ["track"], "limit": 5}
    plays = svc(ha, "play_media")
    assert [p["data"] for p in plays] == [{
        "entity_id": SHOW_EID, "media_id": IDLE_TRACK_URI,
        "media_type": "track", "enqueue": "replace"}]
    # MA matched: the rate-limited catalogue is never asked
    assert tidal.calls == []
    assert out["playing"] is True and out["search"] == "ma_search"
    assert "HIDE AND SEEK" in out["line"] and "i-dle" in out["line"]
    assert "Riko Show" in out["line"] and "Quota" not in out["line"]
    assert not channel.dispatched


def test_by_artist_rides_as_its_own_field(ha):
    ma = make_ma(ha)
    register_show(ma)
    out, _ = play(ma, StubTidal(error=TidalQuota("q")),
                  {"query_or_id": "hide and seek by i-dle",
                   "device": "the Show"})
    body = svc(ha, "search")[0]["data"]
    assert body["name"] == "hide and seek" and body["artist"] == "i-dle"
    assert svc(ha, "play_media")[0]["data"]["media_id"] == IDLE_TRACK_URI
    assert out["playing"] is True


def test_quota_on_the_catalogue_falls_back_to_ma(ha):
    """MA has no confident match, the catalogue is rate-limited: MA's top
    hit plays — a TidalQuota error is never the final answer."""
    ha.search_results = {"tracks": [cover_track()], "albums": [],
                         "artists": [], "playlists": [], "radio": []}
    ma = make_ma(ha)
    register_show(ma)
    tidal = StubTidal(error=TidalQuota("TIDAL rate limit hit"))
    out, _ = play(ma, tidal, {"query_or_id": "Hide and Seek (G)I-DLE",
                              "device": "the Show"})
    assert tidal.calls == [("Hide and Seek (G)I-DLE", "")]
    assert svc(ha, "play_media")[0]["data"]["media_id"] == \
        cover_track()["uri"]
    assert out["search"] == "ma_search"
    assert "rate limit" not in out["line"].lower()


def test_no_confident_ma_match_uses_the_catalogue(ha):
    ha.search_results = {"tracks": [cover_track()], "albums": [],
                         "artists": [], "playlists": [], "radio": []}
    ma = make_ma(ha)
    register_show(ma)
    tidal = StubTidal()             # Halo, tidal://track/122190815
    out, _ = play(ma, tidal, {"query_or_id": "halo", "device": "the Show"})
    assert tidal.calls == [("halo", "")]
    assert svc(ha, "play_media")[0]["data"]["media_id"] == \
        "tidal://track/122190815"
    assert out["search"] == "tidal" and out["playing"] is True


def test_exact_tidal_ids_skip_ma_search(ha):
    ma = make_ma(ha)
    register_show(ma)
    tidal = StubTidal()
    play(ma, tidal, {"query_or_id": "122190815", "device": "the Show"})
    assert not svc(ha, "search") and tidal.calls == [("122190815", "")]


# ── live request B ────────────────────────────────────────────────────────
def test_live_b_shuffle_my_anime_playlist(ha):
    """The model passes no shuffle: the owner's own words do (backstop)."""
    ma = make_ma(ha)
    register_show(ma)
    tidal = StubTidal(error=TidalQuota("q"))
    out, _ = play(ma, tidal, {"query_or_id": "my anime playlist",
                              "device": "the Show"}, user_text=LIVE_B)
    lib = svc(ha, "get_library")
    assert lib[0]["query"] == "return_response"
    assert lib[0]["data"] == {"config_entry_id": ENTRY_ID,
                              "media_type": "playlist", "search": "anime",
                              "limit": 5}
    order = [s["service"] for s in ha.services]
    assert order.index("shuffle_set") < order.index("play_media")
    assert svc(ha, "shuffle_set")[0]["data"] == {"entity_id": SHOW_EID,
                                                 "shuffle": True}
    assert svc(ha, "play_media")[0]["data"] == {
        "entity_id": SHOW_EID, "media_id": ANIME_URI,
        "media_type": "playlist", "enqueue": "replace"}
    assert tidal.calls == [] and not svc(ha, "search")
    assert out["playing"] is True and out["shuffle"] is True
    assert out["library"] is True and out["search"] == "ma_library"
    assert out["line"] == ("Playing your playlist “Anime” on Riko Show, "
                           "shuffled.")
    assert ha.find(SHOW_EID)["attributes"]["shuffle"] is True


def test_playlist_kind_with_bare_name_and_shuffle_arg(ha):
    ma = make_ma(ha)
    register_show(ma)
    out, _ = play(ma, StubTidal(), {"query_or_id": "Anime",
                                    "kind": "playlist", "shuffle": True,
                                    "device": "the Show"})
    # exact name beats 'Anime Openings'
    assert svc(ha, "play_media")[0]["data"]["media_id"] == ANIME_URI
    assert out["shuffle"] is True and ", shuffled." in out["line"]


def test_shuffle_said_only_when_verified(ha):
    ha.modes_ok = False
    ma = make_ma(ha)
    register_show(ma)
    out, _ = play(ma, StubTidal(), {"query_or_id": "my anime playlist",
                                    "device": "the Show"}, user_text=LIVE_B)
    assert svc(ha, "shuffle_set") and out["shuffle"] is False
    assert "shuffled" not in out["line"]
    assert "(shuffle not confirmed)" in out["line"]


def test_no_shuffle_unless_asked(ha):
    ma = make_ma(ha)
    register_show(ma)
    out, _ = play(ma, StubTidal(), {"query_or_id": "my anime playlist",
                                    "device": "the Show"},
                  user_text="play my anime playlist on the show")
    assert not svc(ha, "shuffle_set") and "shuffle" not in out


def test_repeat_arg_sets_and_verifies(ha):
    ma = make_ma(ha)
    register_show(ma)
    out, _ = play(ma, StubTidal(), {"query_or_id": "Hide and Seek (G)I-DLE",
                                    "repeat": "one", "device": "the Show"})
    order = [s["service"] for s in ha.services]
    assert order.index("repeat_set") < order.index("play_media")
    assert svc(ha, "repeat_set")[0]["data"] == {"entity_id": SHOW_EID,
                                                "repeat": "one"}
    assert out["repeat"] == "one" and ", repeat one." in out["line"]


def test_playlist_not_in_library_falls_back(ha):
    ma = make_ma(ha)
    register_show(ma)
    tidal = StubTidal(row={"kind": "playlist", "id": "1603d835-2107",
                           "url": "https://tidal.com/playlist/x",
                           "title": "Lofi Beats", "artists": ""})
    out, _ = play(ma, tidal, {"query_or_id": "lofi beats playlist",
                              "device": "the Show"})
    assert svc(ha, "get_library") and svc(ha, "search")
    assert svc(ha, "search")[0]["data"]["media_type"] == ["playlist"]
    assert tidal.calls == [("lofi beats playlist", "")]
    assert svc(ha, "play_media")[0]["data"]["media_id"] == \
        "tidal://playlist/1603d835-2107"


# ── desktop path unchanged ────────────────────────────────────────────────
def test_desktop_tidal_play_local_unchanged(ha):
    ma = make_ma(ha)
    register_show(ma)
    tidal = StubTidal()
    out, channel = play(ma, tidal, {"query_or_id": "halo", "shuffle": True},
                        user_text="shuffle halo on my pc", source="pc-1",
                        records=(SHOW, PC), specs=[local_spec("pc-1")])
    assert channel.dispatched[0]["spec"].client_id == "pc-1"
    assert set(channel.dispatched[0]["args"]) == {"kind", "id", "url",
                                                  "title", "artist"}
    assert tidal.calls == [("halo", "")]
    assert out["playing"] is True and not ha.services


# ── spotify_control on the Show ───────────────────────────────────────────
def _control(ma, args, source="pc-1", records=(SHOW, PC)):
    spec = {s.name: s for s in build_spotify_specs(
        StubSpotify(), {}, music_assistant=ma)}["spotify_control"]
    return spec.run(args, {"clients": FakeChannel(records=list(records)),
                           "source": source})


def test_control_shuffle_and_repeat_on_the_show(ha):
    ma = make_ma(ha)
    register_show(ma)
    # named, idle player: still settable
    assert _control(ma, {"action": "shuffle", "value": True,
                         "device": "the Show"}) == \
        "Shuffle is on on Riko Show."
    assert svc(ha, "shuffle_set")[-1]["data"] == {"entity_id": SHOW_EID,
                                                  "shuffle": True}
    assert _control(ma, {"action": "repeat", "value": "one",
                         "device": "the Show"}) == \
        "Repeat this track is on for Riko Show."
    assert svc(ha, "repeat_set")[-1]["data"] == {"entity_id": SHOW_EID,
                                                 "repeat": "one"}
    assert _control(ma, {"action": "shuffle", "value": "false",
                         "device": "the Show"}) == \
        "Shuffle is off on Riko Show."


def test_bare_shuffle_at_the_playing_show_turns_it_on(ha):
    ma = make_ma(ha)
    register_show(ma)
    play(ma, StubTidal(), {"query_or_id": "Hide and Seek (G)I-DLE",
                           "device": "the Show"})
    line = _control(ma, {"action": "shuffle"}, source="show-1")
    assert line == "Shuffle is on on Riko Show."
    assert svc(ha, "shuffle_set")[-1]["data"]["shuffle"] is True


def test_control_shuffle_unverified(ha):
    ha.modes_ok = False
    ma = make_ma(ha)
    register_show(ma)
    line = _control(ma, {"action": "shuffle", "device": "the Show"})
    assert line.startswith(mam.LINE_UNCONFIRMED)


# ── discoverability (find_tools) + gate ───────────────────────────────────
def test_descriptions_and_find_tools_answer_shuffle(monkeypatch):
    tp = tidal_tools.DESCRIPTIONS["tidal_play"]
    sc = spotify_tools.DESCRIPTIONS["spotify_control"]
    assert "shuffle" in tp and "library playlists" in tp
    assert "shuffle" in sc and "repeat" in sc
    params = [s for s in tidal_tools.SPECS
              if s[0] == "tidal_play"][0][2]["properties"]
    assert params["shuffle"]["type"] == "boolean"
    assert params["repeat"]["enum"] == ["off", "all", "one"]
    ctrl = [s for s in spotify_tools.SPECS
            if s[0] == "spotify_control"][0][2]["properties"]
    assert "repeat" in ctrl["action"]["enum"]
    monkeypatch.setattr(tool_gate, "_embed_holder", None)
    names = list(tool_gate.HUB_TOOL_GROUPS["music"])
    tool_gate.hub_group_entries({"music": names})
    ranked = tool_gate.rank_for_query(
        "shuffle TIDAL playlist playback control", names)
    assert set(ranked[:2]) == {"tidal_play", "spotify_control"}
    # the signature find_tools returns shows the shuffle arg
    sig = tool_gate.signature("tidal_play",
                              tool_gate.search_index()["tidal_play"])
    assert "shuffle?: boolean" in sig and "shuffle" in sig.split("—")[1]
    assert "shuffle" in tool_gate.signature(
        "spotify_control", tool_gate.search_index()["spotify_control"])


def test_shuffle_opens_the_music_group():
    tokens, _phrases = tool_gate.HUB_GROUP_TRIGGERS["music"]
    assert {"shuffle", "shuffled", "repeat"} <= tokens


# ── both live requests through a real chat turn ───────────────────────────
@pytest.mark.parametrize("text,call,uri,shuffled", [
    (LIVE_A, {"query_or_id": "Hide and Seek (G)I-DLE", "device": "the Show"},
     IDLE_TRACK_URI, False),
    (LIVE_B, {"query_or_id": "anime", "kind": "playlist",
              "device": "the Show"}, ANIME_URI, True),
])
def test_live_requests_through_the_chat_route(tmp_path, ha, text, call, uri,
                                              shuffled):
    llm = ScriptedLLM([
        {"content": "", "tool_calls": [{
            "id": "c1", "name": "tidal_play",
            "arguments": json.dumps(call)}]},
        {"content": "On the Show now."}])
    try:
        app = create_app(
            tmp_path / "hubma1d",
            llm_defaults={"base_url": llm.base_url, "model": "auto",
                          "max_tokens": 1024},
            tools_defaults={"enabled": True,
                            "searxng_url": "http://127.0.0.1:9"},
            tidal_defaults={"client_id": "CID", "client_secret": "SECRET"},
            mcp_defaults={"ha_url": ha.url, "ha_token": FAKE_TOKEN})
        c = TestClient(app)
        app.state.music_assistant.sleep = lambda s: None
        tidal = StubTidal(error=TidalQuota("TIDAL rate limit hit"))
        app.state.tidal_hub.resolve_play = tidal.resolve_play
        r = c.post("/api/clients/show1/register", json={
            "name": "Echo Show", "kind": "android", "tools": [],
            "prefs": {"music_default": "tidal"},
            "music_player": {"kind": "sendspin", "name": "Riko Show"}})
        assert r.status_code == 200, r.text
        assert app.state.music_assistant.available() is True
        r = c.post("/api/chat", json={"persona": "riko", "source": "web",
                                      "text": text})
        assert r.status_code == 200, r.text
        names = [t["function"]["name"]
                 for t in llm.chat_requests[0].get("tools") or []]
        assert "tidal_play" in names
        plays = svc(ha, "play_media")
        assert [(p["data"]["entity_id"], p["data"]["media_id"])
                for p in plays] == [(SHOW_EID, uri)]
        assert bool(svc(ha, "shuffle_set")) is shuffled
        tool_msgs = [m for m in llm.chat_requests[-1]["messages"]
                     if m.get("role") == "tool"]
        content = tool_msgs[-1]["content"]
        assert "on Riko Show" in content and "Quota" not in content
        assert (", shuffled" in content) is shuffled
        assert tidal.calls == []
    finally:
        llm.stop()
