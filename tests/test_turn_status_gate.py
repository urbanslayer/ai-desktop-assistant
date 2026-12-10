"""The avatar's 'thinking' status belongs to the desktop's OWN turn only.

The hub publishes tool_started/tool_finished for EVERY turn on its event
bus, so a web/phone chat that uses a tool used to leave the desktop avatar
thinking forever (the worker's 'idle' only fires for its own turns). These
tests pin the gate: foreign tool events never move the status, own-turn tool
events still show 'thinking' + the tool flash, a turn_finished with no own
turn in flight restores idle, and a touch reaction (which runs outside the
worker) ends in idle like the worker does.
"""
import threading
import time

import pytest
import requests

from conftest import free_port, make_cfg
from riko import client_tools, hub_client, session, viewer


class FakeViewer:
    """Stand-in for riko.viewer: records every emit() the glue makes."""

    def __init__(self):
        self.events = []
        self._lock = threading.Lock()

    def emit(self, kind, **data):
        with self._lock:
            self.events.append({"type": kind, **data})

    def wait_for(self, pred, timeout=5):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if pred(self.events):
                    return True
            time.sleep(0.05)
        return False


@pytest.fixture
def desk(fake_hub, hub_connected):
    """start_desktop against FakeHub with a fake viewer; gate reset around."""
    cfg = make_cfg(fake_hub.url)
    cfg["desktop"]["client"] = {"enabled": True,
                                "browser_port": free_port(),
                                "approval_timeout": 5}
    fv = FakeViewer()
    runtime, bridge, _sense = client_tools.start_desktop(
        cfg, hub_connected, viewer_module=fv)
    assert runtime is not None
    client_tools.set_turn_gate(None)  # no session: no own turn
    yield fv, runtime, bridge
    runtime.stop()
    if bridge is not None:
        bridge.stop()
    client_tools.set_turn_gate(None)


# ── the gate on the event relay ──────────────────────────────
def test_foreign_tool_started_does_not_move_the_avatar(desk, fake_hub):
    fv, _rt, _bridge = desk
    seen = []
    client_tools.set_turn_gate(lambda: seen.append(True) or False)
    fake_hub.push_event("tool_started", call_id="c1", tool="web_search",
                        label="searching the web")
    assert fv.wait_for(lambda evs: seen), "the event relay never ran"
    assert not [e for e in fv.events if e["type"] in ("status", "tool")]


def test_own_turn_tool_started_shows_thinking_and_flash(desk, fake_hub):
    fv, _rt, _bridge = desk
    client_tools.set_turn_gate(lambda: True)
    fake_hub.push_event("tool_started", call_id="c1", tool="web_search",
                        label="searching the web")
    fake_hub.push_event("tool_finished", call_id="c1", tool="web_search",
                        ok=True, ms=12)
    assert fv.wait_for(lambda evs: any(e["type"] == "tool"
                                       and e.get("phase") == "end" for e in evs))
    statuses = [e for e in fv.events if e["type"] == "status"]
    assert statuses and statuses[0]["state"] == "thinking"
    tools = [e for e in fv.events if e["type"] == "tool"]
    assert tools[0] == {"type": "tool", "phase": "start", "tool": "web_search",
                        "label": "searching the web"}
    assert tools[1]["phase"] == "end"


def test_turn_finished_after_tool_thinking_restores_idle(desk, fake_hub):
    fv, _rt, _bridge = desk
    gate = {"own": True}
    client_tools.set_turn_gate(lambda: gate["own"])
    fake_hub.push_event("tool_started", call_id="c1", tool="web_search",
                        label="searching the web")
    assert fv.wait_for(lambda evs: any(e["type"] == "status" for e in evs))
    gate["own"] = False  # our turn ended (the worker emitted idle itself)
    fake_hub.push_event("turn_finished", persona="riko", message_id=9)
    assert fv.wait_for(lambda evs: any(e["type"] == "status"
                                       and e["state"] == "idle" for e in evs))


def test_foreign_turn_finished_without_tool_thinking_stays_quiet(desk, fake_hub):
    fv, _rt, _bridge = desk
    seen = []
    client_tools.set_turn_gate(lambda: seen.append(True) or False)
    fake_hub.push_event("turn_finished", persona="riko", message_id=9)
    assert fv.wait_for(lambda evs: seen), "the event relay never ran"
    assert not [e for e in fv.events if e["type"] == "status"]


# ── the session side: the flag + the touch reaction ──────────
@pytest.fixture
def live_env(monkeypatch, fake_hub, tmp_path):
    """A real Session against FakeHub with its own viewer port (test_session
    style); the turn gate is reset around it (Session installs one)."""
    port = free_port()
    monkeypatch.setenv("RIKO_PORT", str(port))
    monkeypatch.setenv("RIKO_AVATAR_CACHE", str(tmp_path / "avatars"))
    monkeypatch.setenv("FAKE_HUB_KEY", "test-hub-key")
    cfg = make_cfg(fake_hub.url)
    server = viewer.start(cfg)
    hub_client.connect(cfg)
    url = f"http://127.0.0.1:{port}"
    requests.get(f"{url}/next", timeout=5)  # start from an empty queue
    yield cfg, url
    client_tools.set_turn_gate(None)
    server.shutdown()
    server.server_close()


def test_turn_active_tracks_the_worker_and_gates_the_ui(live_env, monkeypatch):
    cfg, _url = live_env
    s = session.Session(cfg, source="desktop")
    assert s.turn_active is False
    assert client_tools.turn_gate_open() is False  # the session installed it
    release = threading.Event()
    monkeypatch.setattr(
        s.hub, "chat",
        lambda *a, **kw: release.wait(10)
        or {"reply": "ok", "emotion": "neutral", "actions": []})
    s.submit_text("hello")
    deadline = time.monotonic() + 5
    while not s.turn_active and time.monotonic() < deadline:
        time.sleep(0.02)
    assert s.turn_active and client_tools.turn_gate_open()
    release.set()
    deadline = time.monotonic() + 5
    while s.turn_active and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not s.turn_active and not client_tools.turn_gate_open()


def test_touch_reaction_outside_a_turn_ends_idle(live_env):
    cfg, url = live_env
    s = session.Session(cfg, source="desktop")
    s.play_touch({"reacted": True, "spoke": True, "text": "oh!",
                  "emotion": "surprised"})
    events = requests.get(f"{url}/next", timeout=5).json()["events"]
    states = [e["state"] for e in events if e["type"] == "status"]
    assert "speaking" in states, f"no speaking for the reaction: {events}"
    assert states[-1] == "idle", f"the reaction never went idle: {states}"