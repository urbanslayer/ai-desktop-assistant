"""Dance-to-music plumbing, desktop half (docs/DANCE.md round D1).

The rule — dance happens ONLY while a track plays on HER OWN player and the
owner's toggle is on — lives once in riko/music/dance.py and is unit-tested
here with a dict, exactly like mpris.qualifies. The session turns it into
'dance:state {"on":bool,"bpm":int}' page commands: on every verdict change,
with the page's music seed (its ready report), and on a tray toggle. The
groove itself (moves, clamps, fade, leg IK) is client/js/dance.js and its
node tests — this file is only the courier, plus the tray checkbox (the
test_desktop_mpris pattern) and the bridge pump passing the dance: prefix
(the bug-C pattern from test_music_ticker).
"""
import json
import os
import pathlib
import sys
import time
import types

import pytest
import requests

from conftest import free_port, make_cfg
from riko import appstate, hub_client, session, viewer
from riko.music.dance import should_dance

REPO = pathlib.Path(__file__).resolve().parents[1]

SNAP = {"playing": True, "uri": "spotify:track:abc", "track": "Curtsey Song",
        "artists": "Riko", "album": "Home", "duration_ms": 200000,
        "position_ms": 1500, "device": "Riko", "context_uri": "spotify:album:x"}


# ── the rule (riko/music/dance.py, pure) ─────────────────────────────────────

def test_should_dance_rule():
    ours = {"playing": True, "device": "Riko"}
    assert should_dance(ours, True)
    assert should_dance(ours, True, " riko ")         # trimmed, any case
    # the owner's toggle owns the switch…
    assert not should_dance(ours, False)
    # …and only HER player starts the groove: a paused player, a phone
    # speaker, a room speaker or a lookalike name never do (owner decision:
    # persona names confuse which device is hers, so this is exact-match).
    assert not should_dance({**ours, "playing": False}, True)
    assert not should_dance({**ours, "device": "Galaxy Buds"}, True)
    assert not should_dance({**ours, "device": "Kitchen Speaker"}, True)
    assert not should_dance({**ours, "device": "Riko Studio"}, True)
    assert not should_dance({**ours, "device": ""}, True)
    assert not should_dance({}, True)
    assert not should_dance(None, True)
    # our OWN device name unknown => never start dancing by guessing
    assert not should_dance(ours, True, "")
    assert not should_dance(ours, True, None)


def test_should_dance_local_active_fallback():
    """Live bug D1.1 (docs/DANCE.md): the hub's currently-playing endpoint
    has no device object, so OUR player's snapshot arrives with device "".
    Then the LOCAL Soloist feed (the same signal ducking uses) names the
    device the hub cannot — but a snapshot that names ANOTHER device is
    trusted absolutely, even while Soloist claims active."""
    live = {"playing": True, "device": ""}
    assert should_dance(live, True, local_active=True)
    # no local witness (no feed, or the feed never spoke) => never guess
    assert not should_dance(live, True)
    assert not should_dance(live, True, local_active=None)
    assert not should_dance(live, True, local_active=False)
    # a paused local player still says no
    assert not should_dance({**live, "playing": False}, True,
                            local_active=True)
    # the toggle outranks everything, local witness included
    assert not should_dance(live, False, local_active=True)
    # a NAMED device is trusted absolutely: ours dances regardless of the
    # feed, another one never does — even with the feed claiming active
    ours = {"playing": True, "device": "Riko"}
    assert should_dance(ours, True, local_active=False)
    assert should_dance(ours, True, local_active=None)
    other = {"playing": True, "device": "Kitchen Echo"}
    assert not should_dance(other, True, local_active=True)
    assert not should_dance({**other, "device": " Kitchen Echo "}, True,
                            local_active=True)
    # an empty device_name still means "we don't know ours": no guessing
    assert not should_dance(live, True, "", local_active=True)


def test_shipped_config_enables_dance_at_default_tempo():
    import yaml
    cfg = yaml.safe_load((REPO / "character_config.yaml").read_text())
    m = cfg["desktop"]["music"]
    assert m["dance"] is True
    assert m["dance_bpm"] == 112                       # fixed tempo, D1


# ── the session emits 'dance:state' page commands ─────────────────────────────

@pytest.fixture
def dance_env(monkeypatch, fake_hub, tmp_path):
    port = free_port()
    monkeypatch.setenv("RIKO_PORT", str(port))
    monkeypatch.setenv("RIKO_AVATAR_CACHE", str(tmp_path / "avatars"))
    monkeypatch.setenv("RIKO_APP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("FAKE_HUB_KEY", "test-hub-key")
    cfg = make_cfg(fake_hub.url)
    server = viewer.start(cfg)
    hub_client.connect(cfg)
    hub_client.note_active(fake_hub.state())
    url = f"http://127.0.0.1:{port}"
    requests.get(f"{url}/next", timeout=5)             # drain the opening status
    yield cfg, url
    server.shutdown()
    server.server_close()


def dance_cmds(url, timeout=3.0, stop_empty=0.4):
    """Collect dance:* commands: poll /next until one shows up (or the
    timeout), then one extra drain after a short settle so a second emit
    (dedup failure) cannot hide in the queue."""
    seen, deadline = [], time.monotonic() + timeout
    while time.monotonic() < deadline:
        evs = requests.get(f"{url}/next", timeout=5).json().get("events") or []
        seen += [e["cmd"] for e in evs if e.get("type") == "command"
                 and e["cmd"].startswith("dance:")]
        if seen:
            break
        time.sleep(0.02)
    time.sleep(stop_empty)
    evs = requests.get(f"{url}/next", timeout=5).json().get("events") or []
    seen += [e["cmd"] for e in evs if e.get("type") == "command"
             and e["cmd"].startswith("dance:")]
    return seen


def payload(cmd):
    return json.loads(cmd[len("dance:state "):])


# The owner's live D1.1 snapshot, verbatim: the hub's now-playing feed
# while Soloist played "Diesel Power" on the PC. device "" is NOT a test
# fixture invention — Spotify's currently-playing endpoint has no device
# object at all, so EVERY real snapshot of HER player arrives deviceless.
LIVE_SNAP = {"playing": True, "uri": "spotify:track:2zKT0JYK2Ap1YgWMXoibnP",
             "track": "Diesel Power", "artists": "The Prodigy",
             "album": "The Fat of the Land", "duration_ms": 257600,
             "position_ms": 92319, "device": "", "context_uri": "",
             "art_url": "https://i.scdn.co/image/x"}


def test_live_empty_device_snapshot_dances_on_local_feed(dance_env):
    """The D1.1 live bug, end to end on the session side: toggle on, track
    playing, snapshot device "" (exactly what the hub sent), the local
    Soloist feed reporting Soloist active => dance:state on:true reaches
    the page queue. Then the feed reports the playback left the PC
    mid-song => on:false, no hub event needed."""
    cfg, url = dance_env
    s = session.Session(cfg, source="desktop")
    try:
        s.set_music_local_active(True)          # the feed's witness, as fed
        #                                              by desktop.py's wiring
        s._emit_music_state(dict(LIVE_SNAP))
        got = dance_cmds(url)
        assert got and payload(got[-1]) == {"on": True, "bpm": 112}
        # device '' + feed NOT active: she never dances on a guess
        s.set_music_local_active(False)         # moved to the phone mid-song
        got = dance_cmds(url)
        assert got and payload(got[-1]) == {"on": False, "bpm": 112}
    finally:
        s.close()


def test_empty_device_without_local_witness_never_dances(dance_env):
    """No local feed (or one that never reported): a deviceless snapshot
    stays off — the fallback must not turn every hub song into a dance."""
    cfg, url = dance_env
    s = session.Session(cfg, source="desktop")
    try:
        assert s.music_local_active is None
        s._emit_music_state(dict(LIVE_SNAP))
        got = dance_cmds(url)
        assert got and payload(got[-1])["on"] is False
    finally:
        s.close()


def test_named_devices_outrank_the_local_feed(dance_env):
    """A snapshot that NAMES a device is trusted absolutely: 'Kitchen
    Echo' + feed active => off; 'Riko' + feed inactive/absent => on."""
    cfg, url = dance_env
    s = session.Session(cfg, source="desktop")
    try:
        s.set_music_local_active(True)
        s._emit_music_state({**LIVE_SNAP, "device": "Kitchen Echo"})
        got = dance_cmds(url)
        assert got and payload(got[-1])["on"] is False
        s.close()
        s = session.Session(cfg, source="desktop")
        s._emit_music_state({**LIVE_SNAP, "device": "Riko"})   # no feed at all
        got = dance_cmds(url)
        assert got and payload(got[-1])["on"] is True
        s.set_music_local_active(False)              # verdict unchanged: quiet
        assert dance_cmds(url, timeout=0.6, stop_empty=0.0) == []
    finally:
        s.close()


def test_local_active_change_re_evaluates_mid_song_without_hub_event(dance_env,
                                                                     capsys):
    """The active flag flips the verdict for the CURRENT song (playback
    moving to/from the PC), and every verdict change logs its why to the
    owner's console (docs/DANCE.md D1.1-desktop)."""
    cfg, url = dance_env
    s = session.Session(cfg, source="desktop")
    try:
        s._emit_music_state({**LIVE_SNAP, "device": "Riko"})   # on already
        assert dance_cmds(url)
        out = capsys.readouterr().out
        assert "[dance] on (device=Riko, local_active=None)" in out
        s.set_music_local_active(True)      # verdict unchanged (named ours)
        assert dance_cmds(url, timeout=0.6, stop_empty=0.0) == []
        out = capsys.readouterr().out
        assert "[dance]" not in out         # only VERDICT changes log
        s._emit_music_state(dict(LIVE_SNAP))          # hub re-broadcast, ""
        assert dance_cmds(url, timeout=0.6, stop_empty=0.0) == []
        out = capsys.readouterr().out
        assert "[dance]" not in out         # same verdict, same silence
        s.set_music_local_active(False)     # moved away mid-song
        got = dance_cmds(url)
        assert got and payload(got[-1])["on"] is False
        out = capsys.readouterr().out
        assert "[dance] off (device=, local_active=False)" in out
    finally:
        s.close()


def test_play_pause_phone_cycle_emits_only_on_changes(dance_env):
    """on -> (same snapshot again: silence) -> pause off -> resume on ->
    phone takes the device off. The verdict rides every music:state path;
    the dedup keeps the page from re-painting the same answer."""
    cfg, url = dance_env
    s = session.Session(cfg, source="desktop")
    try:
        s._emit_music_state(SNAP)
        got = dance_cmds(url)
        assert got and payload(got[-1]) == {"on": True, "bpm": 112}
        s._emit_music_state(SNAP)                      # hub repeat: silence
        assert dance_cmds(url, timeout=0.6, stop_empty=0.0) == []
        s._emit_music_state({**SNAP, "playing": False})
        got = dance_cmds(url)
        assert got and payload(got[-1])["on"] is False
        s._emit_music_state(SNAP)                      # resume: dancing again
        got = dance_cmds(url)
        assert got and payload(got[-1])["on"] is True
        s._emit_music_state({**SNAP, "device": "Galaxy Buds"})
        got = dance_cmds(url)
        assert got and payload(got[-1])["on"] is False
    finally:
        s.close()


def test_dance_settings_toggle_strings_and_bpm_clamp(dance_env):
    cfg, _url = dance_env
    made = []

    def sess(music):
        c = json.loads(json.dumps(cfg))     # a private copy of the shape
        c.setdefault("desktop", {})["music"] = dict(music)
        s = session.Session(c, source="desktop")
        made.append(s)
        return s
    try:
        assert sess({})._dance_settings() == (True, 112)      # defaults
        assert sess({"dance": False})._dance_settings()[0] is False
        assert sess({"dance": "off"})._dance_settings()[0] is False
        # YAML on/off parse as booleans; a hand-edited string reads the same
        assert sess({"dance": "On"})._dance_settings()[0] is True
        assert sess({"dance_bpm": 300})._dance_settings()[1] == 160
        assert sess({"dance_bpm": 40})._dance_settings()[1] == 70
        assert sess({"dance_bpm": "128"})._dance_settings()[1] == 128
        assert sess({"dance_bpm": "junk"})._dance_settings()[1] == 112
        # the emit-side verdict follows the same rule
        assert sess({"dance": "off"})._music_dance(SNAP) == (False, 112)
        assert sess({"dance_bpm": 300})._music_dance(SNAP) == (True, 160)
        assert sess({"device_name": "Riko-Studio"})._music_dance(
            {**SNAP, "device": "Riko-Studio"})[0] is True
    finally:
        for s in made:
            s.close()


def test_toggle_off_stops_mid_song_and_on_resumes_without_new_event(dance_env):
    """The tray toggle re-pushes the verdict for the CURRENT song: off
    stops her immediately, on resumes the groove with no new music event
    (docs/DANCE.md 'toggle' emission)."""
    cfg, url = dance_env
    s = session.Session(cfg, source="desktop")
    try:
        s._emit_music_state(SNAP)                      # song playing: on
        assert dance_cmds(url)
        s.cfg.setdefault("desktop", {}).setdefault("music", {})["dance"] = False
        s.dance_seed()                                 # the un-checked box
        got = dance_cmds(url)
        assert got and payload(got[-1]) == {"on": False, "bpm": 112}
        s.cfg["desktop"]["music"]["dance"] = True
        s.dance_seed()                                 # re-checked, same song
        got = dance_cmds(url)
        assert got and payload(got[-1]) == {"on": True, "bpm": 112}
    finally:
        s.close()


def _desktop_mod():
    # offscreen Qt + QtWebEngine stubbed BEFORE the import (the tray-test
    # pattern from tests/test_mem_lazy_imports CHILD + test_desktop_mpris):
    # no GPU page, no display server, no window ever shown.
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    for var in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE",
                "SWAYSOCK"):
        os.environ.pop(var, None)
    from PySide6.QtCore import QObject
    from PySide6.QtWidgets import QApplication, QWidget
    if "PySide6.QtWebEngineWidgets" not in sys.modules or not hasattr(
            sys.modules.get("PySide6.QtWebEngineWidgets"), "riko_stub"):
        pkg = types.ModuleType("PySide6.QtWebEngine")
        core = types.ModuleType("PySide6.QtWebEngineCore")
        core.QWebEnginePage = type("QWebEnginePage", (QObject,), {})
        core.QWebEngineSettings = type("QWebEngineSettings", (), {
            "WebAttribute": type("WebAttribute", (), {
                n: i for i, n in enumerate(
                    ["PlaybackRequiresUserGesture", "ShowScrollBars"])})})
        wid = types.ModuleType("PySide6.QtWebEngineWidgets")
        wid.QWebEngineView = type("QWebEngineView", (QWidget,), {})
        wid.riko_stub = True
        sys.modules.update({"PySide6.QtWebEngine": pkg,
                            "PySide6.QtWebEngineCore": core,
                            "PySide6.QtWebEngineWidgets": wid})
        import PySide6
        PySide6.QtWebEngineCore = core
        PySide6.QtWebEngineWidgets = wid
    QApplication.instance() or QApplication([])
    import desktop
    return desktop


def test_page_ready_seed_carries_the_dance_state(dance_env, monkeypatch):
    """The page's opening /control/music-state fetch is its ready report
    AND its song seed; the desktop answers the groove state alongside it
    (docs/DANCE.md D1) — and the seed is dedup-free."""
    import requests
    cfg, url = dance_env
    desktop = _desktop_mod()
    s = session.Session(cfg, source="desktop")
    try:
        desktop.set_music_seed_hook(s.dance_seed)
        monkeypatch.setattr(hub_client.HubClient, "spotify_now_playing",
                            lambda self: dict(SNAP))
        out = desktop.music_control_cmd("music-state", {})
        assert out["ok"] and out["now_playing"]["track"] == "Curtsey Song"
        got = dance_cmds(url)
        assert got, "the seed fetch must deliver the groove state too"
        assert payload(got[-1]) == {"on": True, "bpm": 112}
        # second ready report (page reload): SAME answer, still delivered —
        # the seed is dedup-free by design
        requests.get(f"{url}/next", timeout=5)         # drain
        desktop.music_control_cmd("music-state", {})
        got = dance_cmds(url, timeout=1.0)
        assert got and payload(got[-1]) == {"on": True, "bpm": 112}
    finally:
        desktop.set_music_seed_hook(None)
        s.close()


def test_bridge_forwards_dance_commands_to_page():
    # the bug-C lesson (test_music_ticker): a command on the bridge with no
    # forwarding branch falls off the end and the page never learns. The
    # dance: prefix must ride the same pump as music: — a dedicated
    # startswith("dance:") branch (kept separate from the literal
    # startswith("music:") line the ticker test guards).
    src = (REPO / "desktop.py").read_text()
    assert 'elif cmd.startswith("dance:"):' in src
    block = src.split('elif cmd.startswith("dance:"):')[1]\
        .split("elif")[0]
    assert 'viewer.emit("command", cmd=cmd)' in block
    assert "riko.onCommand" in block
    # and the ticker's own music: literal branch must survive untouched
    assert 'elif cmd.startswith("music:"):' in src


def test_desktop_wires_the_feed_active_state_into_the_dance_verdict():
    """D1.1-desktop wiring lives in desktop.py run(): the SoloistFeed must
    hand its active-state to the session (the dance verdict's local
    witness) AND to the MPRIS publisher. A dropped callback argument falls
    off the end silently — the bug-C lesson — so pin the wiring in source
    exactly like the bridge forwarding above."""
    src = (REPO / "desktop.py").read_text()
    assert "on_active=local_active_changed" in src
    wiring = src.split("def local_active_changed")[1].split("music_feed")[0]
    assert "session.set_music_local_active(active)" in wiring
    assert "mpris_export.set_local_active(active)" in wiring


def test_feed_active_and_beat_reach_page_end_to_end(dance_env, monkeypatch):
    """The owner's exact D1.1 scenario through the real seams: Soloist's
    WS says 'I am the active device' + a playing event, the beat closure
    asks the hub and gets the live payload (device ''), and the page's
    command queue receives dance:state on:true. Then playback transfers to
    the phone (device_changed is_active:false, no hub event) and on:false
    comes back. Closures mirror desktop.py run() verbatim."""
    from riko.music.soloist import SoloistFeed

    cfg, url = dance_env

    class LiveConn:
        def __init__(self):
            self.msgs = [
                {"type": "auth_state", "logged_in": True, "is_active": True,
                 "device_name": "Riko"},
                {"type": "playback_state", "status": "playing",
                 "item": {"uri": LIVE_SNAP["uri"], "entity_type": "track",
                          "decorations":
                              {"identity":
                               {"name": LIVE_SNAP["track"]}}}}]

        def send(self, data):
            pass

        def recv(self, timeout=None):
            if self.msgs:
                return json.dumps(self.msgs.pop(0))
            raise TimeoutError

        def close(self):
            pass

    conn = LiveConn()

    class LiveWs:
        def open(self):
            return conn

    monkeypatch.setattr(hub_client.HubClient, "spotify_wake",
                        lambda self: None)
    monkeypatch.setattr(hub_client.HubClient, "spotify_now_playing",
                        lambda self: dict(LIVE_SNAP))   # device: "" — live shape
    s = session.Session(cfg, source="desktop")

    def beat(local):                      # desktop.py playback_beat, verbatim
        try:
            snap = s.hub.spotify_now_playing()
        except Exception:
            snap = local
        s.music_local(snap)

    feed = SoloistFeed(LiveWs(), beat, log=lambda *a: None, retry_s=0.05,
                       recv_timeout=0.05,
                       on_active=s.set_music_local_active)
    feed.start()
    try:
        got = dance_cmds(url)
        assert got and payload(got[-1]) == {"on": True, "bpm": 112}, \
            "deviceless live snapshot + active local feed must start the dance"
        assert feed.is_active is True
        conn.msgs.append({"type": "device_changed", "is_active": False,
                          "device_name": ""})          # moved to the phone
        got = dance_cmds(url)
        assert got and payload(got[-1])["on"] is False, \
            "the transfer must stop the dance without a hub event"
        assert feed.is_active is False
    finally:
        feed.stop()
        s.close()


# ── tray checkbox (the test_desktop_mpris pattern) ────────────────────────────

@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


def test_music_menu_dance_checkbox(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("RIKO_APP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("RIKO_MUSIC_DANCE_START", raising=False)
    from PySide6.QtWidgets import QMenu
    desktop = _desktop_mod()

    class MenuPlayer:
        kind, mode = "soloist", "managed"

        def status(self):
            return {"mode": "managed", "running": True, "kind": "soloist"}

    flips = []
    parent = QMenu()                                   # keep a ref (shiboken)
    menu = desktop.build_music_menu(parent, MenuPlayer(),
                                    notify=lambda *a: None,
                                    dance=True, on_dance=flips.append)
    acts = {a.text(): a for a in menu.actions()}
    box = next(a for t, a in acts.items() if "Dance" in t)
    assert box.isChecked()                             # starts as configured
    box.toggle()
    assert flips == [False]                            # session re-push asked
    # persistence is the handler's job (run() wires appstate.save_music_dance);
    # the round-trip itself:
    assert appstate.save_music_dance(False)
    assert appstate.load_music_dance() is False
    assert appstate.save_music_dance(True)
    assert appstate.load_music_dance() is True


def test_dance_checkbox_env_override(monkeypatch, tmp_path):
    monkeypatch.setenv("RIKO_APP_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("RIKO_MUSIC_DANCE_START", "0")
    assert appstate.load_music_dance() is False        # env wins (tests/launcher)
    monkeypatch.setenv("RIKO_MUSIC_DANCE_START", "1")
    assert appstate.load_music_dance() is True
    monkeypatch.delenv("RIKO_MUSIC_DANCE_START")
    assert appstate.load_music_dance() is None         # nothing persisted yet


def test_dance_state_diagnostic_both_sides(dance_env, qapp, capsys):
    """D3 live diagnostic, real handlers. (a) The session records its verdict
    into the viewer store and prints '[dance] verdict ...' on startup/emit —
    immediately on change, rate-limited (<= 1 per 30 s) while unchanged.
    (b) The desktop's control branch mirrors the page summary on change only.
    (c) GET /dance-state carries BOTH sides — the question 'what does the
    page believe vs what does the desktop believe' gets one curl answer."""
    import desktop
    cfg, url = dance_env
    viewer._dance_state.update({"updated": None, "page": None, "verdict": None})
    desktop._dance_state_prev = None
    s = session.Session(cfg, source="desktop")
    try:
        capsys.readouterr()
        s.log_dance_verdict()                        # startup line, forced
        out = capsys.readouterr().out
        assert "[dance] verdict on=0" in out         # no music yet: off, said once
        s.set_music_local_active(True)
        s._emit_music_state(dict(LIVE_SNAP))         # music on HER player
        dance_cmds(url)                              # drain the page queue
        out = capsys.readouterr().out
        assert "[dance] verdict on=1" in out         # change prints at once
        # same verdict again twice within 30 s: no repeat lines
        s._emit_music_state(dict(LIVE_SNAP))
        s._emit_music_state(dict(LIVE_SNAP))
        assert "[dance] verdict" not in capsys.readouterr().out
        # the page's POST route stores it even before any control handler
        page = {"on": True, "status": "speaking", "it": 0.35, "w": 0.35,
                "lo": 0.7, "up": 0.35, "move": "sway", "arm": None,
                "busy": "gesture:talk"}
        r = requests.post(f"{url}/control/dance-state", json=page, timeout=5)
        assert r.status_code == 503        # nothing wired here — still stored
        assert viewer.get_dance_state()["page"] == page
        # the real desktop control branch: page summary prints on change
        assert desktop.dance_state_cmd(page) == {"ok": True}
        out = capsys.readouterr().out
        assert "[dance] page:" in out and "busy=gesture:talk" in out \
            and "lo=0.7" in out and "up=0.35" in out
        desktop.dance_state_cmd(dict(page))          # unchanged: silent
        assert "[dance] page" not in capsys.readouterr().out
        desktop.dance_state_cmd(dict(page, busy=""))  # busy cleared: prints
        assert "busy=-" in capsys.readouterr().out
        requests.post(f"{url}/control/dance-state", json=dict(page, busy=""),
                      timeout=5)
        # verdict flips: prints immediately regardless of the 30 s window
        s.set_music_local_active(False)
        dance_cmds(url)
        assert "[dance] verdict on=0" in capsys.readouterr().out
        got = requests.get(f"{url}/dance-state", timeout=5).json()
        assert set(got) == {"updated", "page", "verdict"}
        assert got["page"] == dict(page, busy="")    # last POST won
        assert got["verdict"] == {"on": False, "bpm": 112,
                                  "device": "", "local_active": False}
    finally:
        s.close()
        viewer._dance_state.update({"updated": None, "page": None, "verdict": None})
        desktop._dance_state_prev = None
