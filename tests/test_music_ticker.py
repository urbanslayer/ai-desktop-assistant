"""Song ticker plumbing on the desktop side (docs/SPOTIFY_NOTES.md).

Round MA6a (docs/MUSIC_ASSISTANT.md "MA6"): the ticker's only source is
the PC's own Music Assistant player (MA4, tests/test_ma4_dance_ticker.py);
the desktop's Spotify player (Soloist) and its WS fast path are retired.
The hub's Spotify `now_playing` events (a phone, an Echo) and the
late-client seed now feed only Riko's MPRIS mirror — never the page. The
tray checkbox persists through appstate like the other toggles; the
ticker button goes to POST /api/music-assistant/control. Page-side
painting policy: client/js/ticker.test.js.
"""
import json
import time

import pytest
import requests

from conftest import free_port, make_cfg
from riko import appstate, hub_client, session, viewer


@pytest.fixture
def ticker_env(monkeypatch, fake_hub, tmp_path):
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
    requests.get(f"{url}/next", timeout=5)   # drain the opening status
    yield cfg, url, fake_hub
    server.shutdown()
    server.server_close()


def next_commands(url, timeout=5.0):
    """Poll the page queue until at least one command event shows up."""
    deadline = time.monotonic() + timeout
    seen = []
    while time.monotonic() < deadline:
        evs = requests.get(f"{url}/next", timeout=5).json().get("events") or []
        seen += [e for e in evs if e.get("type") == "command"]
        if seen:
            return seen
    return seen


SNAP = {"playing": True, "uri": "spotify:track:abc", "track": "Curtsey Song",
        "artists": "Riko", "album": "Home", "duration_ms": 200000,
        "position_ms": 1500, "device": "Riko", "context_uri": "spotify:album:x"}


def collect_music(url, seconds):
    """All music:state payloads seen on the page queue for `seconds`."""
    out, deadline = [], time.monotonic() + seconds
    while time.monotonic() < deadline:
        evs = requests.get(f"{url}/next", timeout=5).json().get("events") or []
        out += [json.loads(e["cmd"][len("music:state "):])
                for e in evs
                if str(e.get("cmd", "")).startswith("music:state ")]
        time.sleep(0.05)
    return out


def test_spotify_now_playing_event_feeds_mpris_never_the_page(ticker_env):
    cfg, url, fake_hub = ticker_env
    s = session.Session(cfg, source="desktop")
    fed = []
    s.on_music_state = fed.append
    s.follow_hub_events(wait=1)
    try:
        fake_hub.push_event("now_playing", **SNAP)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not any(
                f.get("uri") == SNAP["uri"] for f in fed):
            time.sleep(0.02)
        mirrored = [f for f in fed if f.get("uri") == SNAP["uri"]]
        assert mirrored and mirrored[-1]["track"] == "Curtsey Song"
        assert collect_music(url, 0.6) == []         # the ticker stays MA-only
    finally:
        s.close()


def test_late_client_seed_asks_hub_once_for_mpris(ticker_env, monkeypatch):
    """follow_hub_events seeds Riko's MPRIS mirror from GET
    /api/spotify/now-playing once; nothing reaches the page."""
    cfg, url, fake_hub = ticker_env
    calls = []

    def fake_np(self):
        calls.append(1)
        return dict(SNAP)
    monkeypatch.setattr(hub_client.HubClient, "spotify_now_playing", fake_np)
    s = session.Session(cfg, source="desktop")
    fed = []
    s.on_music_state = fed.append
    s.follow_hub_events(wait=1)
    try:
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not fed:
            time.sleep(0.02)
        assert fed and fed[-1]["track"] == "Curtsey Song"
        assert calls == [1]      # exactly one seed call
        assert collect_music(url, 0.4) == []
    finally:
        s.close()


def test_seed_silent_when_hub_says_no(ticker_env, monkeypatch):
    """409 (not connected) or any hub hiccup: no command, no crash."""
    cfg, url, fake_hub = ticker_env

    def boom(self):
        raise hub_client.HubError("spotify not connected", status=409)
    monkeypatch.setattr(hub_client.HubClient, "spotify_now_playing", boom)
    s = session.Session(cfg, source="desktop")
    s.follow_hub_events(wait=1)
    try:
        deadline = time.monotonic() + 0.6
        got = []
        while time.monotonic() < deadline:
            got += requests.get(f"{url}/next", timeout=5).json().get("events") or []
            time.sleep(0.05)
        assert not [e for e in got
                    if str(e.get("cmd", "")).startswith("music:")]
    finally:
        s.close()


# ── the tray toggle's memory (docs/SPOTIFY_NOTES.md) ───────────────────────

def test_music_ticker_appstate_roundtrip(monkeypatch, tmp_path):
    monkeypatch.setenv("RIKO_APP_STATE_DIR", str(tmp_path / "st"))
    assert appstate.load_music_ticker() is None          # never chosen
    assert appstate.save_music_ticker(False) is True
    assert appstate.load_music_ticker() is False         # persists across start
    assert appstate.save_music_ticker(True) is True
    assert appstate.load_music_ticker() is True
    assert appstate.save_music_ticker("yes") is False    # non-bools ignored
    assert appstate.load_music_ticker() is True


import pathlib                                      # noqa: E402

REPO = pathlib.Path(__file__).resolve().parents[1]


# ── bugs C + E: the page's commands must actually be wired (2026-11-12) ──────

def _desktop_mod():
    import os
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    for var in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE",
                "SWAYSOCK"):
        os.environ.pop(var, None)
    import desktop
    return desktop


def test_bridge_forwards_music_commands_to_page():
    # bug C (live): tray Music > "Show song ticker" pushed music:ticker:0,
    # but desktop's bridge command pump had no music: branch — the toggle
    # fell off and the visible bar never hid.
    src = (REPO / "desktop.py").read_text()
    assert 'elif cmd.startswith("music:"):' in src
    block = src.split('elif cmd.startswith("music:"):')[1].split("elif")[0]
    assert 'viewer.emit("command", cmd=cmd)' in block
    assert "riko.onCommand" in block


def test_press_arbitration_passes_ticker_hits_to_the_page():
    # bug E (live): the floating-window press arbiter treated every press
    # outside the limb rects as a window MOVE, so the ticker's play/pause
    # click never reached the page (hub log: zero control POSTs). The
    # arbiter input must come from interactive_at(), which honours the
    # page-published hit_extra island.
    src = (REPO / "desktop.py").read_text()
    assert "touch_desk.interactive_at(" in src
    from riko import touch_desk
    bbox = {"x": 0, "y": 0, "w": 100, "h": 100, "limbs": [],
            "hit_extra": [10, 80, 24, 16]}
    assert touch_desk.interactive_at(bbox, 20, 88)      # on the button
    assert not touch_desk.interactive_at(bbox, 60, 40)  # plain body: move
    assert not touch_desk.interactive_at({"x": 0, "y": 0, "w": 9, "h": 9,
                                          "limbs": []}, 5, 5)


PC_SNAP = {"playing": True, "uri": "ma:media_player.desk_pc:HIDE AND SEEK",
           "track": "HIDE AND SEEK", "artists": "(G)I-DLE", "album": "",
           "device": "Desk PC", "source": "music_assistant",
           "entity_id": "media_player.desk_pc"}


class _CtlHub:
    def __init__(self, boom=False):
        self.controls, self.spotify, self.boom = [], [], boom

    def ma_control(self, entity_id, action):
        # real shape from POST /api/music-assistant/control (MA3)
        self.controls.append((entity_id, action))
        if self.boom:
            raise hub_client.HubError("hub is down", status=503)
        return {"ok": True, "line": "ok",
                "player": {"entity_id": entity_id, "name": "Desk PC",
                           "state": "playing" if action == "play"
                           else "paused",
                           "title": "HIDE AND SEEK", "artist": "(G)I-DLE",
                           "album": ""}}

    def spotify_control(self, action):
        self.spotify.append(action)
        return {"ok": True, "action": action, "now_playing": None}

    def spotify_now_playing(self):
        self.spotify.append("now-playing")
        return {"playing": True, "uri": "spotify:track:1", "track": "x"}


def _ctl(monkeypatch, hub, source=PC_SNAP):
    desktop = _desktop_mod()
    monkeypatch.setattr(desktop.hub_client, "get", lambda: hub)
    monkeypatch.setattr(desktop, "_music_seed_hook", None)
    monkeypatch.setattr(desktop, "_ma_source_hook",
                        (lambda: dict(source)) if source else None)
    return desktop


def test_music_control_cmd_reaches_the_pc_ma_player(monkeypatch):
    # bug E desktop leg: the viewer command must land on the hub — round
    # MA6a: on the PC's own MA player, never Spotify
    hub = _CtlHub()
    desktop = _ctl(monkeypatch, hub)
    for action in ("play", "pause", "toggle", "next", "previous"):
        out = desktop.music_control_cmd("music-control", {"action": action})
        assert out["ok"] is True
        assert out["now_playing"]["track"] == "HIDE AND SEEK"
    assert [a for _, a in hub.controls] == ["play", "pause", "toggle",
                                            "next", "previous"]
    assert {e for e, _ in hub.controls} == {"media_player.desk_pc"}
    assert hub.spotify == []


def test_music_control_cmd_rejects_junk_actions(monkeypatch):
    hub = _CtlHub()
    desktop = _ctl(monkeypatch, hub)
    out = desktop.music_control_cmd("music-control", {"action": "self-destruct"})
    assert out["ok"] is False and hub.controls == []


def test_music_control_cmd_hub_error_is_not_ok(monkeypatch):
    # the page reverts its optimistic flip only when the POST answers not-ok
    hub = _CtlHub(boom=True)
    desktop = _ctl(monkeypatch, hub)
    out = desktop.music_control_cmd("music-control", {"action": "toggle"})
    assert out["ok"] is False and out["status"] == 503


def test_music_state_cmd_seeds_the_late_opened_ticker(monkeypatch):
    hub = _CtlHub()
    desktop = _ctl(monkeypatch, hub)
    out = desktop.music_control_cmd("music-state", {})
    # index.html: musicSnapshot(out.now_playing) — bare snapshot, same
    # shape as the music:state event payload
    assert out["ok"] is True
    assert out["now_playing"]["track"] == "HIDE AND SEEK"
    assert hub.spotify == []


def test_no_pc_player_music_means_an_empty_seed_and_no_spotify(monkeypatch):
    hub = _CtlHub()
    desktop = _ctl(monkeypatch, hub, source=None)
    assert desktop.music_control_cmd("music-state", {}) == {
        "ok": True, "now_playing": {}}
    out = desktop.music_control_cmd("music-control", {"action": "pause"})
    assert out["ok"] is False and out["status"] == 409
    assert hub.spotify == [] and hub.controls == []
