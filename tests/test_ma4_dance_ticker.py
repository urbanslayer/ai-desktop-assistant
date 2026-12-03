"""Round MA4: the ticker and the dance follow the PC's OWN Music Assistant
player (docs/MUSIC_ASSISTANT.md "Round MA4", docs/DANCE.md "MA4 source").

The source is the hub's view of the PC's MA player (PcPlayerState →
Session.set_music_ma), never the companion's MPRIS, which mirrors remote
queues (the Show's) too. Round MA6a: the desktop's own Spotify player is
retired, so the PC's MA player is the ONLY ticker/dance source — Spotify
snapshots only feed Riko's MPRIS mirror."""
import json

import pytest

from riko import session as session_mod
from riko.music import ma_companion as mac
from riko.music.dance import should_dance

PC = "Desk PC"
SPOTIFY = {"playing": True, "uri": "spotify:track:1", "track": "Diesel Power",
           "artists": "The Prodigy", "device": "Riko"}


def ma_state(state="playing", title="Halo", known=True, player=PC):
    return {"registered": True, "known": known, "state": state,
            "playing": state == "playing", "title": title,
            "artist": "Beyoncé", "album": "I AM", "player": player,
            "entity_id": "media_player.desk_pc"}


# ── the pure rule ─────────────────────────────────────────────────────────
def test_ticker_snapshot_from_hub_state():
    snap = mac.ticker_snapshot(ma_state())
    assert snap == {"playing": True, "uri": "ma:media_player.desk_pc:Halo",
                    "track": "Halo", "artists": "Beyoncé", "album": "I AM",
                    "device": PC, "source": "music_assistant",
                    "entity_id": "media_player.desk_pc"}
    assert mac.ticker_snapshot(ma_state("paused"))["playing"] is False
    for st in (ma_state("idle"), ma_state(known=False), ma_state(title=""),
               ma_state("unavailable"), None, {}):
        assert mac.ticker_snapshot(st) is None, st


def test_should_dance_ma_source():
    snap = mac.ticker_snapshot(ma_state())
    assert should_dance(snap, True, ma_player=PC) is True
    assert should_dance(snap, True, ma_player="desk pc") is True
    assert should_dance(snap, False, ma_player=PC) is False
    assert should_dance(snap, True, ma_player="") is False
    assert should_dance(snap, True, ma_player="Riko Show") is False
    paused = mac.ticker_snapshot(ma_state("paused"))
    assert should_dance(paused, True, ma_player=PC) is False
    # an MA snapshot never borrows a Spotify device name
    assert should_dance(dict(snap, device="Riko"), True,
                        ma_player=PC) is False
    # round MA6a: a Spotify snapshot never dances (no desktop Spotify
    # player any more), even one naming the old "Riko" device
    assert should_dance(SPOTIFY, True, ma_player=PC) is False


# ── PcPlayerState → on_change ─────────────────────────────────────────────
def test_pc_state_publishes_changes_only():
    seen = []
    answers = [ma_state(), ma_state(), ma_state("paused"), ma_state("idle")]
    st = mac.PcPlayerState(lambda: answers.pop(0), on_change=seen.append,
                           log=lambda s: None)
    assert st.poll() is None and seen == []          # inactive: no fetch
    st.set_active({"kind": "sendspin", "name": PC})
    for _ in range(4):
        st.poll()
    assert [s and (s["track"], s["playing"]) for s in seen] == [
        ("Halo", True), ("Halo", False), None]
    # the companion went away: state cleared at once
    st2 = mac.PcPlayerState(lambda: ma_state(), on_change=seen.append,
                            log=lambda s: None)
    st2.set_active({"kind": "sendspin", "name": PC})
    st2.poll()
    seen.clear()
    st2.set_active(None)
    assert seen == [None]


def test_pc_state_hub_failure_is_unknown_not_playing():
    seen = []

    def boom():
        raise OSError("down")
    st = mac.PcPlayerState(boom, on_change=seen.append, log=lambda s: None)
    st.set_active({"kind": "sendspin", "name": PC})
    assert st.poll() is None and st.playing() is False and seen == []


# ── Session reconciliation (ticker + dance command) ───────────────────────
@pytest.fixture
def sess(monkeypatch):
    emitted, verdicts = [], []
    monkeypatch.setattr(session_mod.viewer, "emit",
                        lambda kind, **kw: emitted.append(kw.get("cmd")))
    monkeypatch.setattr(session_mod.viewer, "record_dance_state",
                        lambda **kw: verdicts.append(kw))
    s = object.__new__(session_mod.Session)
    s.cfg = {"desktop": {"music": {"dance": True}}}
    s.on_music_state = None
    s._dance_cmd = None
    s._verdict_line = None
    s._verdict_printed = float("-inf")
    s._music_state = None
    s._spotify_snap = None
    s._ma_snap = None
    s.music_ma_player = PC

    class _Hub:
        def spotify_wake(self):
            return None
    s.hub = _Hub()
    s.emitted = emitted
    return s


def last(s, prefix):
    cmds = [c for c in s.emitted if c and c.startswith(prefix)]
    return json.loads(cmds[-1][len(prefix):]) if cmds else None


def test_ma_playing_paints_the_ticker_and_dances(sess):
    sess.set_music_ma(mac.ticker_snapshot(ma_state()))
    assert last(sess, "music:state ")["track"] == "Halo"
    assert last(sess, "dance:state ")["on"] is True
    assert sess.music_ma_source()["entity_id"] == "media_player.desk_pc"


def test_spotify_never_reaches_the_ticker_or_the_dance(sess):
    # round MA6a: hub Spotify events (a phone, an Echo, an old "Riko"
    # device) are remembered for MPRIS only — never painted, never danced
    sess._on_now_playing(dict(SPOTIFY))
    assert last(sess, "music:state ") is None
    assert last(sess, "dance:state ") is None
    sess.set_music_ma(mac.ticker_snapshot(ma_state()))
    assert last(sess, "music:state ")["track"] == "Halo"
    sess._on_now_playing(dict(SPOTIFY, track="Breathe"))
    assert last(sess, "music:state ")["track"] == "Halo"
    # the PC's MA player stops: the ticker hides (no Spotify hand-back)
    sess.set_music_ma(None)
    assert last(sess, "music:state ") == {}
    assert last(sess, "dance:state ")["on"] is False
    assert sess.music_ma_source() is None


def test_ma_stops_with_no_spotify_hides_the_ticker(sess):
    sess.set_music_ma(mac.ticker_snapshot(ma_state()))
    sess.set_music_ma(None)
    assert last(sess, "music:state ") == {}
    assert last(sess, "dance:state ")["on"] is False


def test_paused_ma_still_shows_and_never_dances(sess):
    sess.set_music_ma(mac.ticker_snapshot(ma_state("paused")))
    assert last(sess, "music:state ")["track"] == "Halo"
    assert last(sess, "dance:state ")["on"] is False
    sess._on_now_playing(dict(SPOTIFY))                    # Spotify elsewhere
    assert last(sess, "music:state ")["track"] == "Halo"
    assert last(sess, "dance:state ")["on"] is False


def test_remote_queue_never_reaches_the_ticker(sess):
    # the companion's MPRIS may say Playing for the Show's queue; the only
    # MA4 source is the hub's view of the PC's OWN player, which here is
    # idle — nothing is painted, she doesn't dance
    st = mac.PcPlayerState(lambda: ma_state("idle"),
                           on_change=sess.set_music_ma, log=lambda s: None)
    st.set_active({"kind": "sendspin", "name": PC})
    st.poll()
    assert not [c for c in sess.emitted if c and c.startswith("music:state")]
    assert sess._music_state is None


def test_riko_mpris_mirrors_spotify_only(sess):
    fed = []
    sess.on_music_state = fed.append
    sess._on_now_playing(dict(SPOTIFY))
    assert fed and fed[-1]["track"] == "Diesel Power"   # straight from events
    sess.set_music_ma(mac.ticker_snapshot(ma_state()))
    sess.dance_seed()
    assert last(sess, "dance:state ")["on"] is True
    assert all(f["track"] == "Diesel Power" for f in fed)  # never the MA song


# ── the ticker button controls the MA player while it is the source ──────
class CtlHub:
    def __init__(self):
        self.ma, self.spotify = [], []

    def ma_control(self, entity_id, action):
        self.ma.append((entity_id, action))
        return {"ok": True, "line": "Paused Desk PC.",
                "player": {"entity_id": entity_id, "name": PC,
                           "state": "paused", "title": "Halo",
                           "artist": "Beyoncé", "album": "I AM"}}

    def spotify_control(self, action):
        self.spotify.append(action)
        return {"ok": True, "action": action, "now_playing": None}

    def spotify_now_playing(self):
        return dict(SPOTIFY)


def _desktop(monkeypatch, hub):
    import os
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    for var in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE",
                "SWAYSOCK"):
        os.environ.pop(var, None)
    import desktop
    monkeypatch.setattr(desktop.hub_client, "get", lambda: hub)
    monkeypatch.setattr(desktop, "_ma_source_hook", None)
    monkeypatch.setattr(desktop, "_music_seed_hook", None)
    return desktop


def test_ticker_button_controls_the_pc_ma_player(monkeypatch):
    hub = CtlHub()
    desktop = _desktop(monkeypatch, hub)
    snap = mac.ticker_snapshot(ma_state())
    desktop.set_ma_source_hook(lambda: snap)
    out = desktop.music_control_cmd("music-control", {"action": "toggle"})
    assert hub.ma == [("media_player.desk_pc", "toggle")]
    assert hub.spotify == []
    assert out["ok"] is True and out["now_playing"]["playing"] is False
    seed = desktop.music_control_cmd("music-state", {})
    assert seed["now_playing"]["track"] == "Halo"


def test_ticker_button_without_ma_source_never_calls_spotify(monkeypatch):
    # round MA6a: no MA source = nothing on the PC's player; the button
    # answers not-ok (the page reverts its flip) and Spotify is untouched
    hub = CtlHub()
    desktop = _desktop(monkeypatch, hub)
    desktop.set_ma_source_hook(lambda: None)
    out = desktop.music_control_cmd("music-control", {"action": "pause"})
    assert out["ok"] is False and out["status"] == 409
    assert hub.spotify == [] and hub.ma == []
    seed = desktop.music_control_cmd("music-state", {})
    assert seed == {"ok": True, "now_playing": {}}


def test_desktop_wires_ma4():
    """desktop.main() builds the watcher → runtime registration, the hub
    state poller → session, and chains the companion duck (source check:
    main() is not runnable headless)."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[1] / "desktop.py"
           ).read_text()
    assert "music_ma.CompanionWatcher(\n                runtime.set_music_player" \
        in src
    assert "on_change=session.set_music_ma" in src
    assert "music_tidal.DuckChain(music_duck, ma_duck)" in src
    assert "set_ma_source_hook(session.music_ma_source)" in src
    assert "music_ma.enabled(music_cfg)" in src
