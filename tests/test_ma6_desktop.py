"""Round MA6a, desktop side (docs/MUSIC_ASSISTANT.md "MA6"): the desktop's
own Spotify player (Soloist/spotifyd, Connect name "Riko") is retired.

* an owner config still carrying the old player keys boots the music setup
  without a crash, without any Spotify player, and with ONE log line;
* the tray Music submenu has no Start/Stop/status/Update Soloist items
  (Connect Spotify stays: it connects the HUB's Spotify, which still
  controls the Echos/phone);
* the ticker and the dance follow the PC's Music Assistant player only.
Offscreen Qt with QtWebEngine stubbed (the test_dance pattern); no display,
no audio, no subprocess, no real hub.
"""
import importlib.util
import json
import os
import pathlib
import sys
import types

import pytest

from riko import session as session_mod
from riko.music import ma_companion as mac
from riko.music import mpris_duck, retired

REPO = pathlib.Path(__file__).resolve().parents[1]
PC = "Desk PC"

OLD_SOLOIST = {"player": "soloist", "ticker": True, "mpris": "any",
               "device_name": "Riko", "dance": True, "dance_bpm": 112,
               "soloist": {"cache_size_mb": 500, "auto_update": True},
               "backend": "pulseaudio", "spotifyd": "managed",
               "oauth_port": 8911, "duck_volume": 0.15,
               "music_assistant": True}


def _desktop_mod():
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


# ── old config keys: ignored, one line, no player ─────────────────────────
def test_old_soloist_config_boots_music_setup_with_one_log_line(monkeypatch):
    import subprocess
    desktop = _desktop_mod()

    def no_spawn(*a, **kw):
        raise AssertionError("no Spotify player may be started")
    monkeypatch.setattr(subprocess, "Popen", no_spawn)
    lines = []
    duck = desktop.music_setup(dict(OLD_SOLOIST), None, log=lines.append)
    assert duck is None                       # no TIDAL Hi-Fi, no player
    assert len(lines) == 1
    for key in ("player", "device_name", "soloist", "backend", "spotifyd"):
        assert key in lines[0], key
    # legacy spotifyd / external / off spellings: same single line
    for player in ("spotifyd", "external", "off"):
        lines.clear()
        desktop.music_setup({"player": player}, None, log=lines.append)
        assert len(lines) == 1 and "player" in lines[0]
    # a current config: silent
    lines.clear()
    desktop.music_setup({"ticker": True, "dance": False}, None,
                        log=lines.append)
    assert lines == []
    # junk shapes never crash
    assert desktop.music_setup(None, None, log=lines.append) is None


def test_music_setup_keeps_the_tidal_hifi_duck():
    desktop = _desktop_mod()
    api_duck = object()
    pack = types.SimpleNamespace(app_cfg={"mpris": True}, duck=api_duck)
    duck = desktop.music_setup(dict(OLD_SOLOIST), pack, log=lambda s: None)
    assert isinstance(duck, mpris_duck.MprisDuck)
    assert duck.fraction == pytest.approx(0.15)
    pack.app_cfg["mpris"] = False
    assert desktop.music_setup({}, pack, log=lambda s: None) is api_duck


def test_retired_modules_and_imports_are_gone():
    for mod in ("riko.music.soloist", "riko.music.spotifyd"):
        assert importlib.util.find_spec(mod) is None, mod
    src = (REPO / "desktop.py").read_text()
    for gone in ("music_soloist", "music_spotifyd", "SoloistPlayer",
                 "SpotifydPlayer", "SoloistDuck", "CompositeDuck",
                 "Update Soloist now", "Start player"):
        assert gone not in src, gone
    # the PC's MA wiring (MA4) is still there
    assert "music_tidal.DuckChain(music_duck, ma_duck)" in src
    assert "MaCompanionDuck" in src


def test_shipped_config_carries_no_retired_key():
    import yaml
    cfg = yaml.safe_load((REPO / "character_config.yaml").read_text())
    assert retired.retired_keys(cfg["desktop"]["music"]) == []


# ── tray: no Spotify player items ──────────────────────────────────────────
def test_music_menu_has_no_spotify_player_items(monkeypatch, tmp_path):
    monkeypatch.setenv("RIKO_APP_STATE_DIR", str(tmp_path / "state"))
    desktop = _desktop_mod()
    from PySide6.QtWidgets import QMenu
    parent = QMenu()                                # keep a ref (shiboken)
    notes = []
    menu = desktop.build_music_menu(parent, listener=None,
                                    notify=lambda t, b: notes.append(b),
                                    ticker=True, dance=True,
                                    on_dance=lambda on: None)
    texts = [a.text() for a in menu.actions()]
    assert texts == ["Connect Spotify…", "Show song ticker",
                     "Dance to music"]
    for gone in ("Start player", "Stop player", "Update Soloist now"):
        assert gone not in texts
    assert not any(t.startswith("player:") for t in texts)
    # Connect Spotify without a listener says so, never crashes
    next(a for a in menu.actions() if a.text().startswith("Connect")
         ).trigger()
    assert notes and "OAuth listener" in notes[-1]


# ── ticker + dance from the PC's MA player only ───────────────────────────
@pytest.fixture
def sess(monkeypatch):
    emitted = []
    monkeypatch.setattr(session_mod.viewer, "emit",
                        lambda kind, **kw: emitted.append(kw.get("cmd")))
    monkeypatch.setattr(session_mod.viewer, "record_dance_state",
                        lambda **kw: None)
    s = object.__new__(session_mod.Session)
    s.cfg = {"desktop": {"music": dict(OLD_SOLOIST)}}  # old keys: harmless
    s.on_music_state = None
    s._dance_cmd = None
    s._verdict_line = None
    s._verdict_printed = float("-inf")
    s._music_state = None
    s._spotify_snap = None
    s._ma_snap = None
    s.music_ma_player = PC
    s.emitted = emitted
    return s


def _last(s, prefix):
    cmds = [c for c in s.emitted if c and c.startswith(prefix)]
    return json.loads(cmds[-1][len(prefix):]) if cmds else None


def test_ticker_and_dance_follow_the_pc_ma_player_only(sess):
    # the retired "Riko" Spotify device playing: nothing for the page
    sess._on_now_playing({"playing": True, "uri": "spotify:track:1",
                          "track": "Diesel Power", "device": "Riko"})
    assert _last(sess, "music:state ") is None
    assert _last(sess, "dance:state ") is None
    # the PC's own MA player plays: ticker + groove
    snap = mac.ticker_snapshot({"known": True, "state": "playing",
                                "title": "Halo", "artist": "Beyoncé",
                                "album": "I AM", "player": PC,
                                "entity_id": "media_player.desk_pc"})
    sess.set_music_ma(snap)
    assert _last(sess, "music:state ")["track"] == "Halo"
    assert _last(sess, "dance:state ") == {"on": True, "bpm": 112}
    # it stops: ticker hidden, groove off — no hand-back to Spotify
    sess.set_music_ma(None)
    assert _last(sess, "music:state ") == {}
    assert _last(sess, "dance:state ")["on"] is False
