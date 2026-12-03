"""Dance-to-music plumbing, desktop half (docs/DANCE.md round D1).

The rule — dance happens ONLY while a track plays on HER OWN player and the
owner's toggle is on — lives once in riko/music/dance.py and is unit-tested
here with a dict. Round MA6a (docs/MUSIC_ASSISTANT.md "MA6"): her own player
is the PC's Music Assistant player (MA4); the retired Soloist/spotifyd
"Riko" Spotify player and its local-active witness are gone, so a Spotify
snapshot never dances. The session turns it into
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
from riko.music import ma_companion as mac
from riko.music.dance import should_dance

REPO = pathlib.Path(__file__).resolve().parents[1]

PC = "Desk PC"                       # made-up MA companion player name
SNAP = mac.ticker_snapshot({"registered": True, "known": True,
                            "state": "playing", "playing": True,
                            "title": "Curtsey Song", "artist": "Riko",
                            "album": "Home", "player": PC,
                            "entity_id": "media_player.desk_pc"})
SPOTIFY_SNAP = {"playing": True, "uri": "spotify:track:abc",
                "track": "Curtsey Song", "artists": "Riko", "album": "Home",
                "duration_ms": 200000, "position_ms": 1500, "device": "Riko",
                "context_uri": "spotify:album:x"}


def pc_session(cfg):
    s = session.Session(cfg, source="desktop")
    s.music_ma_player = PC           # what CompanionWatcher sets in run()
    return s


# ── the rule (riko/music/dance.py, pure) ─────────────────────────────────────

def test_should_dance_rule():
    assert should_dance(SNAP, True, ma_player=PC)
    assert should_dance(SNAP, True, ma_player=" desk pc ")   # any case/space
    # the owner's toggle owns the switch…
    assert not should_dance(SNAP, False, ma_player=PC)
    # …and only HER player starts the groove: paused, another MA player,
    # an unknown own player, or nothing at all never do
    assert not should_dance({**SNAP, "playing": False}, True, ma_player=PC)
    assert not should_dance({**SNAP, "device": "Riko Show"}, True,
                            ma_player=PC)
    assert not should_dance(SNAP, True, ma_player="")
    assert not should_dance(SNAP, True)
    assert not should_dance({}, True, ma_player=PC)
    assert not should_dance(None, True, ma_player=PC)


def test_spotify_snapshots_never_dance():
    """Round MA6a: the desktop has no Spotify player of its own, so no
    Spotify snapshot — not even one naming the old "Riko" device or a
    deviceless live one — starts the groove."""
    for snap in (SPOTIFY_SNAP, {**SPOTIFY_SNAP, "device": ""},
                 {**SPOTIFY_SNAP, "device": PC}):
        assert not should_dance(snap, True, ma_player=PC), snap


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


def test_spotify_hub_events_never_start_the_groove(dance_env):
    """A Spotify now_playing event (phone, Echo) reaches only the MPRIS
    mirror: no music:state, no dance:state for the page (MA6a)."""
    cfg, url = dance_env
    s = pc_session(cfg)
    try:
        s._on_now_playing(dict(SPOTIFY_SNAP))
        assert dance_cmds(url, timeout=0.6, stop_empty=0.0) == []
        assert s._music_state is None
    finally:
        s.close()


def test_play_pause_phone_cycle_emits_only_on_changes(dance_env):
    """on -> (same snapshot again: silence) -> pause off -> resume on ->
    phone takes the device off. The verdict rides every music:state path;
    the dedup keeps the page from re-painting the same answer."""
    cfg, url = dance_env
    s = pc_session(cfg)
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
        s._emit_music_state({**SNAP, "device": "Riko Show"})  # not the PC's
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
        s = pc_session(c)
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
        # the retired device_name key changes nothing (MA6a)
        assert sess({"device_name": "Riko-Studio"})._music_dance(
            {**SNAP, "device": "Riko-Studio"})[0] is False
    finally:
        for s in made:
            s.close()


def test_toggle_off_stops_mid_song_and_on_resumes_without_new_event(dance_env):
    """The tray toggle re-pushes the verdict for the CURRENT song: off
    stops her immediately, on resumes the groove with no new music event
    (docs/DANCE.md 'toggle' emission)."""
    cfg, url = dance_env
    s = pc_session(cfg)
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
    (docs/DANCE.md D1) — and the seed is dedup-free. MA6a: the seed is the
    PC's own MA player (the MA4 source hook)."""
    import requests
    cfg, url = dance_env
    desktop = _desktop_mod()
    s = pc_session(cfg)
    try:
        desktop.set_music_seed_hook(s.dance_seed)
        desktop.set_ma_source_hook(s.music_ma_source)
        s.set_music_ma(dict(SNAP))
        requests.get(f"{url}/next", timeout=5)         # drain the paint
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
        desktop.set_ma_source_hook(None)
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


def test_desktop_has_no_spotify_player_dance_source():
    """Round MA6a: run() no longer builds a Soloist feed or a local-active
    witness — the dance verdict follows the MA4 source only (pinned in
    source, the bug-C lesson: a leftover wiring line would fail at boot)."""
    src = (REPO / "desktop.py").read_text()
    for gone in ("SoloistFeed", "set_music_local_active", "local_active",
                 "music_soloist", "music_spotifyd"):
        assert gone not in src, gone
    assert "on_change=session.set_music_ma" in src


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

    flips = []
    parent = QMenu()                                   # keep a ref (shiboken)
    menu = desktop.build_music_menu(parent, notify=lambda *a: None,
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
    s = pc_session(cfg)
    try:
        capsys.readouterr()
        s.log_dance_verdict()                        # startup line, forced
        out = capsys.readouterr().out
        assert "[dance] verdict on=0" in out         # no music yet: off, said once
        s.set_music_ma(dict(SNAP))                   # music on HER player
        dance_cmds(url)                              # drain the page queue
        out = capsys.readouterr().out
        assert "[dance] verdict on=1" in out         # change prints at once
        # same verdict again twice within 30 s: no repeat lines
        s._emit_music_state(dict(SNAP))
        s._emit_music_state(dict(SNAP))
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
        s.set_music_ma(dict(SNAP, playing=False))    # paused on the PC
        dance_cmds(url)
        assert "[dance] verdict on=0" in capsys.readouterr().out
        got = requests.get(f"{url}/dance-state", timeout=5).json()
        assert set(got) == {"updated", "page", "verdict"}
        assert got["page"] == dict(page, busy="")    # last POST won
        assert got["verdict"] == {"on": False, "bpm": 112, "device": PC}
    finally:
        s.close()
        viewer._dance_state.update({"updated": None, "page": None, "verdict": None})
        desktop._dance_state_prev = None
