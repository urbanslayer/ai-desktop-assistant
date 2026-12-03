"""Round MA6a, provider preference (docs/MUSIC_ASSISTANT.md "MA6").

Music Assistant now has a Spotify provider next to TIDAL and its search
mixes both. Live 2026-12-03 (HA `music_assistant.search` 'Mr. Brightside'):
the `spotify--<inst>://track/..` row came FIRST, then `tidal--<inst>://
track/..`. TIDAL is the owner's preferred service: a plain request must pick
the TIDAL row among equally good matches; "on Spotify" / a Spotify link must
pick the Spotify one. Library playlists (`library://playlist/<n>`) are
provider-neutral: the exact name wins first, and a same-name tie goes to the
preferred provider (from `provider_mappings` when MA sends them, else the
cover's CDN host). Instance ids below are made up.
"""
import pytest

from fake_ha_music_assistant import FAKE_TOKEN, FakeHAMusicAssistant
from hub import music_assistant as mam
from hub.tools.tidal_tools import _play_payload, _row_line

SP = "spotify--Zq81Kx2b"          # made-up provider instance ids
TD = "tidal--Pw3nQ7aL"
SP_URI = f"{SP}://track/3n3Ppam7vgaVa1iaRUc9Lp"
TD_URI = f"{TD}://track/1817461"


def _artist(name, uri):
    return {"media_type": "artist", "uri": uri, "name": name, "version": "",
            "image": None, "favorite": False, "explicit": None,
            "fanart_image": None}


def mb_track(uri, prov, image):
    """One real-shaped MA search row for 'Mr. Brightside'."""
    return {"media_type": "track", "uri": uri, "name": "Mr. Brightside",
            "version": "", "image": image, "favorite": False,
            "explicit": False,
            "artists": [_artist("The Killers", f"{prov}://artist/1")],
            "album": {"media_type": "album", "uri": f"{prov}://album/2",
                      "name": "Hot Fuss", "version": "", "image": image}}


def brightside_response():
    """Spotify FIRST, then TIDAL — the live order."""
    return {"artists": [], "albums": [], "playlists": [], "radio": [],
            "tracks": [
                mb_track(SP_URI, SP, "https://i.scdn.co/image/ab67fake"),
                mb_track(TD_URI, TD,
                         "https://resources.tidal.com/images/fake/320x320.jpg")]}


def rows(resp=None):
    return [mam._media_row(it, "track")
            for it in (resp or brightside_response())["tracks"]]


# ── pure helpers ─────────────────────────────────────────────────────────
def test_uri_provider_and_preference_words():
    assert mam.uri_provider(SP_URI) == "spotify"
    assert mam.uri_provider(TD_URI) == "tidal"
    assert mam.uri_provider("tidal://track/1") == "tidal"
    assert mam.uri_provider("library://playlist/13") == ""
    assert mam.uri_provider("ytmusic--abc://track/x") == "ytmusic"
    assert mam.preferred_provider("play mr brightside") == "tidal"
    assert mam.preferred_provider("play mr brightside on Spotify") == \
        "spotify"
    assert mam.preferred_provider(
        "", "https://open.spotify.com/track/3n3Ppam7vgaVa1iaRUc9Lp") == \
        "spotify"
    assert mam.strip_service("Mr. Brightside on Spotify") == "Mr. Brightside"


def test_plain_pick_prefers_tidal_even_when_spotify_comes_first():
    hit = mam.pick_hit(rows(), "Mr. Brightside", "The Killers")
    assert hit["uri"] == TD_URI
    # no artist given: still a tie → TIDAL
    assert mam.pick_hit(rows(), "Mr. Brightside")["uri"] == TD_URI


def test_on_spotify_pick_prefers_spotify():
    hit = mam.pick_hit(rows(), "Mr. Brightside", "The Killers",
                       prefer="spotify")
    assert hit["uri"] == SP_URI


def test_a_better_match_still_beats_the_preferred_provider():
    # the TIDAL row is a cover by someone else: the asked-for artist wins
    resp = brightside_response()
    resp["tracks"][1]["artists"] = [_artist("Cover Band", f"{TD}://artist/9")]
    hit = mam.pick_hit(rows(resp), "Mr. Brightside", "The Killers")
    assert hit["uri"] == SP_URI


def test_other_providers_rank_after_tidal_and_spotify():
    yt = dict(mb_track("ytmusic--Ab12://track/zz", "ytmusic--Ab12", None))
    hits = [mam._media_row(yt, "track")] + rows()
    assert mam.pick_hit(hits, "Mr. Brightside")["uri"] == TD_URI
    assert mam.pick_hit(hits, "Mr. Brightside",
                        prefer="spotify")["uri"] == SP_URI
    assert mam.top_hit(hits)["uri"] == TD_URI
    assert mam.top_hit([mam._media_row(yt, "track")])["uri"].startswith(
        "ytmusic")


# ── library playlists: exact name first, same-name tie → preferred ───────
def lib_playlist(n, name, mappings=None, image=None):
    it = {"media_type": "playlist", "uri": f"library://playlist/{n}",
          "name": name, "version": "", "image": image, "favorite": True,
          "explicit": None}
    if mappings is not None:
        it["provider_mappings"] = mappings
    return it


def test_playlist_name_tie_uses_provider_mappings():
    items = [lib_playlist(40, "Chill", [{"provider_domain": "spotify",
                                         "provider_instance": SP,
                                         "item_id": "37i9dQZF1"}]),
             lib_playlist(12, "Chill", [{"provider_domain": "tidal",
                                         "provider_instance": TD,
                                         "item_id": "uuid-1"}]),
             lib_playlist(7, "Chill Vibes", [{"provider_domain": "tidal"}])]
    lib = [mam._media_row(it, "playlist") for it in items]
    assert mam.pick_playlist(lib, "chill")["uri"] == "library://playlist/12"
    assert mam.pick_playlist(lib, "chill", prefer="spotify")["uri"] == \
        "library://playlist/40"


def test_playlist_exact_name_beats_the_preferred_provider():
    items = [lib_playlist(40, "Anime", [{"provider_domain": "spotify"}]),
             lib_playlist(12, "Anime Hits", [{"provider_domain": "tidal"}])]
    lib = [mam._media_row(it, "playlist") for it in items]
    assert mam.pick_playlist(lib, "anime")["uri"] == "library://playlist/40"


def test_playlist_without_provider_mappings_uses_the_cover_host():
    # HA's get_library answer carries no provider_mappings (real capture):
    # the cover CDN tells the services apart; nothing at all = neutral
    items = [lib_playlist(40, "Gym", image="https://mosaic.scdn.co/640/ab"),
             lib_playlist(12, "Gym", image="https://resources.tidal.com/"
                                           "images/a/b/1080x1080.jpg"),
             lib_playlist(3, "Gym")]
    lib = [mam._media_row(it, "playlist") for it in items]
    assert mam.pick_playlist(lib, "gym")["uri"] == "library://playlist/12"
    assert mam.pick_playlist(lib, "gym", prefer="spotify")["uri"] == \
        "library://playlist/40"
    neutral = [mam._media_row(lib_playlist(3, "Gym"), "playlist")]
    assert mam.pick_playlist(neutral, "gym")["uri"] == "library://playlist/3"


# ── through play_tidal against the fake HA (real request path) ────────────
class DownTidal:
    def __init__(self):
        self.calls = []

    def resolve_play(self, q, kind=""):
        self.calls.append(q)
        raise AssertionError("MA matched — the TIDAL catalogue isn't asked")


@pytest.fixture
def ha():
    srv = FakeHAMusicAssistant()
    srv.search_by_name["mrbrightside"] = brightside_response()
    for uri in (SP_URI, TD_URI):
        srv.catalog[uri] = {"media_title": "Mr. Brightside",
                            "media_artist": "The Killers",
                            "media_album_name": "Hot Fuss"}
    yield srv
    srv.stop()


def make_ma(ha):
    return mam.MusicAssistant(ha.url, FAKE_TOKEN, sleep=lambda s: None)


def played(ha):
    return [s["data"]["media_id"] for s in ha.services
            if s["service"] == "play_media"]


def test_plain_request_plays_the_tidal_row(ha):
    out = make_ma(ha).play_tidal(
        DownTidal(), {"query_or_id": "Mr. Brightside by The Killers"},
        {"player": "Riko Show"}, _row_line, _play_payload,
        user_text="play mr brightside on the show")
    assert played(ha) == [TD_URI]
    assert out["playing"] is True and out["provider"] == "tidal"


def test_on_spotify_request_plays_the_spotify_row(ha):
    out = make_ma(ha).play_tidal(
        DownTidal(), {"query_or_id": "Mr. Brightside on Spotify"},
        {"player": "Riko Show"}, _row_line, _play_payload, note=None,
        user_text="play mr brightside on spotify")
    assert played(ha) == [SP_URI]
    assert out["provider"] == "spotify"
    assert "(Spotify via Music Assistant)" in out["line"]


def test_spotify_link_plays_directly_without_search(ha):
    out = make_ma(ha).play_tidal(
        DownTidal(),
        {"query_or_id": "https://open.spotify.com/track/"
                        "3n3Ppam7vgaVa1iaRUc9Lp?si=abc"},
        {"player": "Riko Show"}, _row_line, _play_payload, note=None)
    assert played(ha) == ["spotify://track/3n3Ppam7vgaVa1iaRUc9Lp"]
    assert not [s for s in ha.services if s["service"] == "search"]
    assert out["playing"] is True and out["search"] == "spotify_link"


def test_spotify_preferred_with_no_confident_match_uses_the_spotify_top_hit(
        ha):
    # nothing matches the title confidently → with Spotify asked for, the
    # TIDAL developer catalogue is NOT the fallback: MA's Spotify top hit
    ha.search_by_name["somethingelse"] = brightside_response()
    tidal = DownTidal()
    make_ma(ha).play_tidal(
        tidal, {"query_or_id": "something else"}, {"player": "Riko Show"},
        _row_line, _play_payload, prefer="spotify")
    assert played(ha) == [SP_URI] and tidal.calls == []
