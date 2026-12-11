"""desktop.py touch glue, offscreen (docs/TOUCH.md): the SitEdgeMonitor
sits on touch_desk.SitWatcher and reads the monitor edge from injected
hyprctl fixture rows (fake runner — the owner's live session is NEVER
queried here) or from Qt geometry. No compositor, no display, no tray.
"""
import json
import os
import pathlib
import time

import pytest

os.environ["QT_QPA_PLATFORM"] = "offscreen"
for _var in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE",
             "SWAYSOCK", "DBUS_SESSION_BUS_ADDRESS"):
    os.environ.pop(_var, None)

from PySide6.QtWidgets import QApplication, QWidget  # noqa: E402

import desktop  # noqa: E402
from riko import touch_desk  # noqa: E402

FX = pathlib.Path(__file__).parent / "fixtures"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


class FakeWin:
    """Duck-typed AvatarView: only last_bbox + windowHandle are used."""

    def __init__(self, hips_y=None):
        self.last_bbox = {} if hips_y is None else {"hips_y": hips_y}

    def windowHandle(self):
        return None


def _rows():
    return (json.loads((FX / "hypr_real_clients_riko.json").read_text()),
            json.loads((FX / "hypr_real_monitors.json").read_text()))


def _watcher(qapp, monkeypatch, hips_y, runner=None):
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "fixture-only")
    se = desktop.SitEdgeMonitor(FakeWin(hips_y), {},
                                runner=runner or (lambda: _rows()))
    cmds = []
    se.on_cmd = cmds.append
    se._until = time.monotonic() + 30
    return se, cmds


def test_sit_edge_fixture_sits_and_stands(qapp, monkeypatch):
    clients, monitors = _rows()
    row = next(c for c in clients if c.get("initialClass") == "riko")
    edge = touch_desk.edge_y_from_hypr(clients, monitors,
                                       lambda c: c.get("initialClass") == "riko")
    assert edge is not None
    se, cmds = _watcher(qapp, monkeypatch, hips_y=edge - 20)  # hips above the 8 px band
    se._tick()
    assert cmds == []
    se.win.last_bbox = {"hips_y": edge}                        # hips on the line
    se._tick()
    assert cmds == [f"sit:{round(edge)}"]
    se.win.last_bbox = {"hips_y": edge - 100}                  # dragged up
    se._tick()
    assert cmds == [f"sit:{round(edge)}", "stand"]


def test_sit_edge_none_until_known(qapp, monkeypatch):
    se, cmds = _watcher(qapp, monkeypatch, hips_y=10_000,
                        runner=lambda: ([], []))               # no client found
    se._tick()
    assert cmds == []                                          # edge unknown


def test_sit_edge_timer_stops_after_window(qapp, monkeypatch):
    se, cmds = _watcher(qapp, monkeypatch, hips_y=10_000)
    se._until = time.monotonic() - 1                           # window over
    se._timer.start()
    se._tick()
    assert not se._timer.isActive()                            # never continuous


def test_sit_edge_disabled_never_arms(qapp, monkeypatch):
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "fixture-only")
    se = desktop.SitEdgeMonitor(FakeWin(10_000), {"sit_detection": False},
                                runner=lambda: _rows())
    se.arm()
    assert not se._timer.isActive()


def test_qt_geometry_fallback_without_hypr(qapp, monkeypatch):
    monkeypatch.delenv("HYPRLAND_INSTANCE_SIGNATURE", raising=False)
    se = desktop.SitEdgeMonitor(FakeWin(10_000), {}, runner=lambda: _rows())
    assert se.edge_y_css() is None        # windowHandle None -> unknown, no crash


def test_touch_kinds_match_contract():
    assert desktop.TOUCH_KINDS == {
        "pat", "poke", "tickle", "grab", "hold", "release", "action",
        "sit", "stand"}


# ── sit-on-window glue (docs/TOUCH.md round T2, offscreen + fake reader) ───
#
# Split fixture numbers (owner's recorded monitor 1: usable logical rect
# (5120, 44, 2048, 1108); her window at [6675, 227]): bottom window top 600
# -> sit line 373, monitor bottom -> 925. HIPS_BBOX centres parts.hips at
# CSS x 210 -> screen x 6885, inside every split window.

HIPS_BBOX = {"hips_y": 380.0, "parts": {"hips": [195, 370, 30, 20]}}


class FakeReader:
    """Fake hyprctl reader: returns mutable rows, counts reads, and records
    nothing else — reaching a real subprocess is guarded by conftest."""

    def __init__(self, clients, monitors):
        self.clients = clients
        self.monitors = monitors
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return list(self.clients), list(self.monitors)


def _sit_rows(name):
    return (json.loads((FX / name).read_text()),
            json.loads((FX / "hypr_real_monitors.json").read_text()))


def _win_monitor(qapp, monkeypatch, cfg=None, rows="hypr_real_clients_window_sit.json",
                 bbox=None):
    """SitEdgeMonitor on the hyprctl path with a fake reader, drag window
    open; returns (monitor, reader, cmds)."""
    monkeypatch.setenv("HYPRLAND_INSTANCE_SIGNATURE", "fixture-only")
    clients, monitors = _sit_rows(rows)
    reader = FakeReader(clients, monitors)
    win = FakeWin()
    win.last_bbox = dict(bbox or HIPS_BBOX)
    se = desktop.SitEdgeMonitor(win, cfg or {}, runner=reader)
    cmds = []
    se.on_cmd = cmds.append
    se._until = time.monotonic() + 30
    return se, reader, cmds


def test_window_sit_sits_on_window_top_offscreen(qapp, monkeypatch):
    se, reader, cmds = _win_monitor(qapp, monkeypatch)
    se._tick()
    assert cmds == ["sit:373"]                    # split's lower window top,
    assert se.sitter.support is not None
    assert se.sitter.support["kind"] == "window"  # not the monitor's 925
    assert reader.calls == 1                      # ONE hyprctl read per tick
    se._tick()
    assert cmds == ["sit:373"]                    # stable: no re-emit
    assert reader.calls == 2
    # the slow poll runs ONLY while seated on a window
    assert se._poll_timer.isActive()
    se.win.last_bbox = {"hips_y": 300.0, "parts": HIPS_BBOX["parts"]}
    se._tick()                                    # lifted > stand_gap
    assert cmds == ["sit:373", "stand"]
    assert not se._poll_timer.isActive()


def test_window_sit_slow_poll_watches_support(qapp, monkeypatch):
    se, reader, cmds = _win_monitor(qapp, monkeypatch,
                                    rows="hypr_real_clients_sit_over.json",
                                    bbox={"hips_y": 475.0,
                                          "parts": HIPS_BBOX["parts"]})
    se._tick()
    assert cmds == ["sit:473"]                    # floating terminal's top
    assert se._poll_timer.interval() == 2000      # sit_window_poll_s default
    term = next(c for c in reader.clients if c["address"] == "0x667700bb1111")
    term["fullscreen"] = 1                        # owner fullscreens it
    se._poll_tick()                               # slow poll, not a drag
    assert cmds == ["sit:473", "stand"]
    assert not se._poll_timer.isActive()
    assert reader.calls == 2                      # the poll costs ONE read


def test_window_sit_poll_interval_from_config(qapp, monkeypatch):
    se, _, _ = _win_monitor(qapp, monkeypatch, cfg={"sit_window_poll_s": 3})
    assert se._poll_timer.interval() == 3000


def test_window_sit_no_reads_outside_drag_windows(qapp, monkeypatch):
    se, reader, cmds = _win_monitor(qapp, monkeypatch)
    se._until = time.monotonic() - 1              # no drag in flight
    se._tick()
    se._tick()
    assert reader.calls == 0                      # never continuous
    assert not se._timer.isActive()
    assert not se._poll_timer.isActive()


def test_window_sit_never_dispatches_hyprctl(qapp, monkeypatch):
    """Every path here READS through the injected runner; a real
    subprocess.run (reads OR dispatches) must never fire, and the shipped
    reader only ever issues the two read-only -j calls."""
    calls = []

    def spy_run(argv, *a, **kw):
        calls.append(list(argv))
        raise AssertionError(f"desktop.py ran a real subprocess: {argv}")

    monkeypatch.setattr(desktop.subprocess, "run", spy_run)
    se, reader, cmds = _win_monitor(qapp, monkeypatch)
    se._tick()
    assert cmds == ["sit:373"]
    se._poll_tick()
    se.win.last_bbox = {"hips_y": 440.0, "parts": HIPS_BBOX["parts"]}
    se._tick()                                    # slip path too
    assert cmds[-1] == "stand"

    def fake_run(argv, *a, **kw):
        calls.append(list(argv))
        import types as _t
        return _t.SimpleNamespace(stdout="[]")
    monkeypatch.setattr(desktop.subprocess, "run", fake_run)
    calls.clear()
    assert desktop._hypr_json_rows() == ([], [])
    assert calls == [["hyprctl", "clients", "-j"], ["hyprctl", "monitors", "-j"]]
    assert not any("dispatch" in argv for argv in calls)


def test_window_sit_logs_geometry_only(qapp, monkeypatch, capsys):
    se, reader, cmds = _win_monitor(qapp, monkeypatch,
                                    rows="hypr_real_clients_sit_over.json",
                                    bbox={"hips_y": 475.0,
                                          "parts": HIPS_BBOX["parts"]})
    se._tick()                                    # sits on the terminal top
    se._poll_tick()
    se.win.last_bbox = {"hips_y": 300.0, "parts": HIPS_BBOX["parts"]}
    se._poll_tick()
    out = capsys.readouterr().out
    assert "[sit]" in out
    for secret in ("firefox", "Firefox", "Alacritty", "thunderbird",
                   "Thunderbird", "Steam", "pinnedwin", "hiddenwin",
                   "unmappedwin", "Pinned", "Hidden"):
        assert secret not in out                 # titles/classes never logged


def test_sit_on_windows_false_keeps_monitor_edge_only(qapp, monkeypatch):
    se, reader, cmds = _win_monitor(
        qapp, monkeypatch, cfg={"sit_on_windows": False})
    se._tick()                                    # hips at the window top...
    assert cmds == []                             # ...but only the monitor
    assert not se._poll_timer.isActive()          # edge is watched (today)
    se.win.last_bbox = {"hips_y": 925.0, "parts": HIPS_BBOX["parts"]}
    se._tick()
    assert cmds == ["sit:925"]
    assert se.sitter.support is None              # sitter never engaged


# ── sit-on-window: live fix 2026-11-19 (docs/TOUCH.md "Live fix") ────────
#
# Owner: "she started sitting near the top edge of a window; I moved her,
# and now she will not sit back down on that window." Two causes: the 4 Hz
# tick must detect the edge CROSSING (drag-replay tests in test_touch_desk
# cover the maths), and the slipped-edge memory must not outlive the drag
# that slipped — any release starts a new drag window.

def _bbox(y):
    return {"hips_y": float(y), "parts": HIPS_BBOX["parts"]}


def test_window_sit_release_reenables_slipped_edge(qapp, monkeypatch):
    se, reader, cmds = _win_monitor(qapp, monkeypatch)
    se.win.last_bbox = _bbox(300)                 # above edge 373: nothing
    se._tick()
    assert cmds == []
    se.win.last_bbox = _bbox(450)                 # 150 px across the edge
    se._tick()
    assert cmds == ["sit:373"]
    se.win.last_bbox = _bbox(650)                 # > drop_through: slipped
    se._tick()
    assert cmds == ["sit:373", "stand"]
    se.released()                                 # MouseButtonRelease (filter)
    se.win.last_bbox = _bbox(300)                 # new drag, from above
    se._tick()
    se.win.last_bbox = _bbox(450)                 # crossing the same edge
    se._tick()
    assert cmds == ["sit:373", "stand", "sit:373"]  # sits on it AGAIN
    assert se.sitter.support["address"] is not None


def test_window_sit_slip_stays_gone_during_continuous_drag(qapp, monkeypatch):
    # the live-fix rule is "any release = a new window": WITHOUT a release
    # the slipped edge must stay gone for the rest of the drag.
    se, reader, cmds = _win_monitor(qapp, monkeypatch)
    se.win.last_bbox = _bbox(300)
    se._tick()
    se.win.last_bbox = _bbox(450)
    se._tick()
    assert cmds == ["sit:373"]
    se.win.last_bbox = _bbox(650)
    se._tick()                                    # slipped, edge dropped
    assert cmds == ["sit:373", "stand"]
    for y in (500, 300):                          # dragged back up (no crossing)
        se.win.last_bbox = _bbox(y)
        se._tick()
    se.arm()                                      # drag still in flight
    se.win.last_bbox = _bbox(450)                 # crossing again, same drag
    se._tick()
    assert cmds == ["sit:373", "stand"]           # gone until she lets go
    se.released()
    se.win.last_bbox = _bbox(300)
    se._tick()
    se.win.last_bbox = _bbox(450)
    se._tick()
    assert cmds[-1] == "sit:373"                  # release = new window


# ── /control/bbox seam in NON-roam desktop mode (review blocker) ─────────

class XcbSpy:
    """Stands in for _Xcb: records any input-region write that reaches it."""

    def __init__(self):
        import ctypes
        self.ct = ctypes
        self.display = object()
        self.region_calls = []

    def set_input_region(self, xid, region):
        self.region_calls.append((xid, region))


def test_bbox_post_non_roam_stores_seam_and_never_touches_input_region(qapp):
    """The floating window gets parts/hips_y for the press arbiter + sit
    watcher, and RoamController.apply_bbox() must not reshape its input
    region (click-through stays exactly as the small-window mode left it)."""
    payload = json.loads((FX / "touch_bbox_parts.json").read_text())
    assert {"parts", "hips_y", "feet_y", "x", "y", "w", "h"} <= payload.keys()

    win = FakeWin()
    roamc = desktop.RoamController(win, {"desktop": {"roam": "off"}}, tray=None)
    assert roamc.enabled is False and roamc.in_strip is False
    spy = XcbSpy()
    roamc.xcb, roamc.xid = spy, 0xDEAD     # armed backend: proves the no-op is real

    r = desktop.handle_bbox_post(win, roamc, payload)
    assert r == {"ok": True}
    assert win.last_bbox is payload        # arbiter + sit watcher data source
    assert spy.region_calls == []          # input region untouched (no-op apply)
    assert roamc.x == (payload["x"], payload["y"], payload["w"], payload["h"])

    # a malformed bbox reports the error but still stores the seam (the
    # arbiter only needs parts/hips_y, which may be valid without the rect)
    r3 = desktop.handle_bbox_post(win, roamc, {"parts": {}, "hips_y": 300})
    assert r3["ok"] is False
    assert win.last_bbox["hips_y"] == 300


# ── roam click-through mask + the song-ticker button (SPOTIFY_NOTES.md) ────

class XcbRegionSpy(XcbSpy):
    """Also records the rect lists handed to create_region."""

    def __init__(self):
        super().__init__()
        self.regions = []

    def create_region(self, rects):
        self.regions.append(list(rects))
        return f"region-{len(self.regions)}"

    def destroy_region(self, region):
        pass


def test_bbox_post_roam_mask_gains_ticker_button_rect(qapp):
    """hit_extra (the ticker button) becomes a SECOND interactive rect in
    the strip's click-through mask; junk or absent extras leave the mask at
    exactly her body rect."""
    payload = json.loads((FX / "touch_bbox_parts.json").read_text())
    payload["hit_extra"] = [380, 650, 26, 26]
    win = FakeWin()
    roamc = desktop.RoamController(win, {"desktop": {"roam": "strip"}}, tray=None)
    spy = XcbRegionSpy()
    roamc.xcb, roamc.xid, roamc.backend, roamc.in_strip = spy, 0xBEEF, "xcb", True
    roamc.strip_geom = (0, 0, 1920, 700)
    body = (payload["x"], payload["y"], payload["w"], payload["h"])

    assert desktop.handle_bbox_post(win, roamc, payload) == {"ok": True}
    assert roamc.x_extra == (380, 650, 26, 26)
    assert spy.regions[-1] == [body, (380, 650, 26, 26)]

    # an extra fully outside the strip clips away: mask is just her body
    payload2 = dict(payload, hit_extra=[1900, 710, 26, 26])
    desktop.handle_bbox_post(win, roamc, payload2)
    assert spy.regions[-1] == [body]

    # junk extras are ignored, never crash the seam
    for junk in ("380,650", [1, 2, 3], None, {"x": 1}):
        desktop.handle_bbox_post(win, roamc, dict(payload, hit_extra=junk))
        assert roamc.x_extra is None
    # and the arbiter's source (last_bbox) still carries everything
    assert "parts" in win.last_bbox and "hips_y" in win.last_bbox


# ── hang + touch control branches (round HG1: off-thread Qt fix) ───────────
#
# control() runs on the viewer's HTTP thread and never waits on Qt, so its
# branches marshal via bridge.command instead of touching widgets. The hang
# branch used to call win.move/startSystemMove/QTimer right here — undefined
# behaviour off the GUI thread, the freeze the owner hit mid pull-away.

from PySide6.QtCore import QPointF, QEvent, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402


class _FakeHandle:
    def __init__(self, calls):
        self.calls = calls

    def startSystemMove(self):
        self.calls.append("sysmove")
        return True


class _FakeTimer:
    """Stands in for QTimer: records interval/connections/starts."""

    def __init__(self, parent=None, log=None):
        self.parent = parent
        self.log = log if log is not None else []
        self.log.append(self)
        self.interval = None
        self.started = 0
        self.connected = []
        self.timeout = self

    def connect(self, fn):
        self.connected.append(fn)

    def setInterval(self, ms):
        self.interval = ms

    def start(self):
        self.started += 1

    def stop(self):
        pass


def _hang_win(calls, timers):
    """Duck-typed AvatarWindow for the hang Qt-side handler."""
    win = FakeWin()
    win._arb = touch_desk.PressArbiter()
    win._arb.state = touch_desk.PressArbiter.GRABBED   # a live limb grab
    win.x = lambda: 100
    win.y = lambda: 200
    win.move = lambda x, y: calls.append(("move", x, y))
    win.windowHandle = lambda: _FakeHandle(calls)
    win._hang_tick = lambda: calls.append("tick")
    return win


def test_hang_control_cmd_marshals_and_touches_no_widget():
    """The HTTP-thread half: validate + emit, never a widget call."""
    emitted = []
    r = desktop.hang_control_cmd(
        {"state": "start", "pivot": [10, 20], "cursor": [30, 40]},
        emitted.append)
    assert r == {"ok": True}
    assert emitted == ["hang:start:[[10, 20], [30, 40]]"]
    # pivot/cursor optional: the Qt side falls back to the window pos
    assert desktop.hang_control_cmd({"state": "start"}, emitted.append) == {"ok": True}
    assert emitted[-1] == "hang:start:[null, null]"
    assert desktop.hang_control_cmd({"state": "end"}, emitted.append) == {"ok": True}
    assert emitted[-1] == "hang:end"
    # malformed input is rejected before anything is emitted
    n = len(emitted)
    assert desktop.hang_control_cmd({"state": "bogus"}, emitted.append)["ok"] is False
    assert desktop.hang_control_cmd({"state": "start", "pivot": [1]},
                                    emitted.append)["ok"] is False
    assert desktop.hang_control_cmd({"state": "start", "cursor": "x"},
                                    emitted.append)["ok"] is False
    assert len(emitted) == n                        # nothing emitted on error


def test_hang_start_qt_does_the_widget_work(qapp, monkeypatch):
    """The Qt-thread half: shift + move + system move + heartbeat timer."""
    calls, timers = [], []
    monkeypatch.setattr(desktop, "QTimer",
                        lambda parent=None: _FakeTimer(parent, timers))
    win = _hang_win(calls, timers)
    dx, dy = desktop.hang_start_qt(win, [100, 200], [130, 240])
    assert (dx, dy) == (30.0, 40.0)
    assert win.hang_shift == (30.0, 40.0)
    assert ("move", 130, 240) in calls              # one window shift
    assert "sysmove" in calls                       # system move started
    assert win._arb.state == touch_desk.PressArbiter.HANGING
    assert len(timers) == 1 and timers[0].started == 1
    assert timers[0].interval == 16
    assert win._hang_tick in timers[0].connected    # heartbeat feed wired
    # a second start reuses the timer (no leak)
    desktop.hang_start_qt(win, [130, 240], [130, 240])
    assert len(timers) == 1 and timers[0].started == 2


def test_hang_end_qt_clears_shift_only():
    win = FakeWin()
    win.hang_shift = (30.0, 40.0)
    desktop.hang_end_qt(win)
    assert win.hang_shift == (0.0, 0.0)             # F5: no shift-back


def test_touch_control_forwards_exactly_one_pat():
    """The /control/touch branch: one recognised touch = one forward."""
    fwd = []
    r = desktop.touch_control_cmd({"kind": "pat", "part": "head"},
                                  lambda *a: fwd.append(a))
    assert r == {"ok": True}
    assert fwd == [("pat", "head", None)]           # exactly one pat notice
    # unknown kinds never reach the hub
    assert desktop.touch_control_cmd({"kind": "nope"},
                                     lambda *a: fwd.append(a))["ok"] is False
    assert len(fwd) == 1
    # hold_ms passes through as a float; junk becomes None
    desktop.touch_control_cmd({"kind": "pat", "part": "head", "hold_ms": 300},
                              lambda *a: fwd.append(a))
    assert fwd[-1] == ("pat", "head", 300.0)
    desktop.touch_control_cmd({"kind": "pat", "part": "head", "hold_ms": "x"},
                              lambda *a: fwd.append(a))
    assert fwd[-1] == ("pat", "head", None)


def test_touch_control_passes_hub_event_through():
    """R2: the page's zone hub_event payload survives touch_control_cmd —
    truncated to 200 chars, empty/absent keeps the pre-R2 3-arg forward,
    non-strings are str()'d — so the Hub LLM actually receives the event."""
    fwd = []
    f = lambda *a: fwd.append(a)
    desktop.touch_control_cmd(
        {"kind": "poke", "part": "upper_chest", "hub_event": "Chest_Patted"}, f)
    assert fwd[-1] == ("poke", "upper_chest", None, "Chest_Patted")
    # truncation to 200 chars
    desktop.touch_control_cmd(
        {"kind": "poke", "part": "lower_waist", "hub_event": "x" * 500}, f)
    assert fwd[-1][3] == "x" * 200
    # empty string, explicit None and absent key all keep the 3-arg form
    desktop.touch_control_cmd(
        {"kind": "poke", "part": "upper_chest", "hub_event": ""}, f)
    assert fwd[-1] == ("poke", "upper_chest", None)
    desktop.touch_control_cmd(
        {"kind": "poke", "part": "upper_chest", "hub_event": None}, f)
    assert fwd[-1] == ("poke", "upper_chest", None)
    desktop.touch_control_cmd({"kind": "pat", "part": "head"}, f)
    assert fwd[-1] == ("pat", "head", None)
    # non-string payloads are str()'d, never crash the HTTP thread
    desktop.touch_control_cmd(
        {"kind": "poke", "part": "upper_chest", "hub_event": 42}, f)
    assert fwd[-1] == ("poke", "upper_chest", None, "42")


def test_touch_control_reads_speak_for_zone_parts():
    """R3: speak rides the forward as a bool in slot 5, but ONLY for zone
    parts — other parts keep the pre-R3 wire form, and an absent speak
    keeps the 3-arg forward (old behaviour)."""
    fwd = []
    f = lambda *a: fwd.append(a)
    # zone parts: speak true/false ride as bools, hub_event stays in slot 4
    desktop.touch_control_cmd(
        {"kind": "poke", "part": "upper_chest", "speak": True}, f)
    assert fwd[-1] == ("poke", "upper_chest", None, None, True)
    desktop.touch_control_cmd(
        {"kind": "poke", "part": "lower_waist", "speak": False}, f)
    assert fwd[-1] == ("poke", "lower_waist", None, None, False)
    # non-bool values coerce to bool, never crash the HTTP thread
    desktop.touch_control_cmd(
        {"kind": "poke", "part": "upper_chest", "speak": "yes"}, f)
    assert fwd[-1][-1] is True
    desktop.touch_control_cmd(
        {"kind": "poke", "part": "upper_chest", "speak": 0}, f)
    assert fwd[-1][-1] is False
    # absent / explicit None speak keeps the 3-arg form (old behaviour)
    desktop.touch_control_cmd({"kind": "poke", "part": "upper_chest"}, f)
    assert fwd[-1] == ("poke", "upper_chest", None)
    desktop.touch_control_cmd(
        {"kind": "poke", "part": "upper_chest", "speak": None}, f)
    assert fwd[-1] == ("poke", "upper_chest", None)
    # non-zone parts ignore speak entirely (pre-R3 wire form)
    desktop.touch_control_cmd({"kind": "pat", "part": "head", "speak": True}, f)
    assert fwd[-1] == ("pat", "head", None)
    desktop.touch_control_cmd(
        {"kind": "poke", "part": "torso", "speak": False}, f)
    assert fwd[-1] == ("poke", "torso", None)
    # hub_event + speak together: both ride, in their own slots
    desktop.touch_control_cmd(
        {"kind": "poke", "part": "upper_chest", "hub_event": "Chest_Patted",
         "speak": True}, f)
    assert fwd[-1] == ("poke", "upper_chest", None, "Chest_Patted", True)


def test_forward_touch_call_passes_hub_event_to_hub_client():
    """R2 hub chunk: forward_touch's worker path (forward_touch_call) hands
    hub_event to the hub client's touch() when its signature accepts it —
    the real HubClient does since R2 — and drops it silently for an older
    pre-R2 client instead of raising TypeError."""
    seen = {}

    class NewClient:                       # R2 signature: accepts hub_event
        def touch(self, kind, part=None, hold_ms=None, persona=None,
                  sitting=None, hub_event=None):
            seen.update(kind=kind, part=part, hold_ms=hold_ms,
                        hub_event=hub_event)
            return {"ok": True, "spoke": False}

    class OldClient:                       # pre-R2 signature: no hub_event
        def touch(self, kind, part=None, hold_ms=None, persona=None,
                  sitting=None):
            seen.clear()
            seen.update(kind=kind, part=part, hold_ms=hold_ms)
            return {"ok": True, "spoke": False}

    assert desktop.forward_touch_call(
        NewClient(), "poke", "upper_chest", 120.0,
        "Chest_Patted") == {"ok": True, "spoke": False}
    assert seen == {"kind": "poke", "part": "upper_chest",
                    "hold_ms": 120.0, "hub_event": "Chest_Patted"}

    # older client: payload dropped, no TypeError
    assert desktop.forward_touch_call(
        OldClient(), "poke", "upper_chest", None,
        "Chest_Patted")["ok"] is True
    assert seen == {"kind": "poke", "part": "upper_chest", "hold_ms": None}

    # hub_event None never rides the call, even on the new client
    desktop.forward_touch_call(NewClient(), "pat", "head", None, None)
    assert seen["hub_event"] is None


def test_forward_touch_call_passes_speak_to_hub_client():
    """R3: forward_touch_call hands speak to the hub client's touch() when
    its signature accepts it — the same signature-inspection shim as
    hub_event — and drops it silently for an older pre-R3 client."""
    seen = {}

    class NewClient:                       # R3 signature: accepts speak
        def touch(self, kind, part=None, hold_ms=None, persona=None,
                  sitting=None, hub_event=None, speak=None):
            seen.update(kind=kind, part=part, hold_ms=hold_ms,
                        hub_event=hub_event, speak=speak)
            return {"ok": True, "spoke": False}

    class OldClient:                       # pre-R3 signature: no speak
        def touch(self, kind, part=None, hold_ms=None, persona=None,
                  sitting=None, hub_event=None):
            seen.clear()
            seen.update(kind=kind, part=part, hold_ms=hold_ms,
                        hub_event=hub_event)
            return {"ok": True, "spoke": False}

    assert desktop.forward_touch_call(
        NewClient(), "poke", "upper_chest", None,
        "Chest_Patted", True) == {"ok": True, "spoke": False}
    assert seen == {"kind": "poke", "part": "upper_chest", "hold_ms": None,
                    "hub_event": "Chest_Patted", "speak": True}
    # older client: speak dropped, no TypeError
    assert desktop.forward_touch_call(
        OldClient(), "poke", "upper_chest", None, None, False)["ok"] is True
    assert seen == {"kind": "poke", "part": "upper_chest", "hold_ms": None,
                    "hub_event": None}
    # speak None never rides the call, even on the new client
    desktop.forward_touch_call(NewClient(), "pat", "head", None, None, None)
    assert seen["speak"] is None


def test_hub_client_touch_accepts_hub_event():
    """End-to-end wiring check: the real HubClient.touch signature carries
    hub_event, so forward_touch_call's shim passes it through to the POST
    body (riko/hub_client.py) instead of dropping it."""
    import inspect
    from riko.hub_client import HubClient
    assert "hub_event" in inspect.signature(HubClient.touch).parameters


def test_hub_client_touch_accepts_speak():
    """R3 wiring check: the real HubClient.touch signature carries speak,
    so forward_touch_call's shim passes it through to the POST body."""
    import inspect
    from riko.hub_client import HubClient
    assert "speak" in inspect.signature(HubClient.touch).parameters


def test_head_click_desktop_path_yields_one_pat(qapp):
    """Regression (owner: 'clicking her head gave no reaction'): a single
    left click on the head through the REAL eventFilter must pass through
    to the page (press AND release unconsumed, arbiter idle) so the page's
    recogniser derives exactly one tap -> one pat; the touch branch then
    forwards exactly one notice. No window move, no system move."""
    desktop.QWebEngineView.eventFilter = lambda self, obj, event: False
    # __new__-only AvatarWindow: no QWebEnginePage, no display — eventFilter()
    # still runs the real glue branches (super().eventFilter is stubbed above).
    win = desktop.AvatarWindow.__new__(desktop.AvatarWindow)
    win._arb = touch_desk.PressArbiter()
    win.approval_keys = None
    win.input_open = False
    win.roam_strip = False
    win.sit_watch = None
    win.sit_release = None
    win.last_bbox = {"x": 0, "y": 0, "w": 420, "h": 800,
                     "parts": {"head": [180, 60, 60, 60],
                               "hand_r": [200, 300, 30, 30]}}
    calls = []
    win.move = lambda x, y: calls.append(("move", x, y))
    win.x = lambda: 100
    win.y = lambda: 200
    win.windowHandle = lambda: _FakeHandle(calls)
    win.js = lambda code: calls.append(("js", code))

    def ev(t, x, y, btn, buttons):
        return QMouseEvent(t, QPointF(x, y), btn, buttons,
                           Qt.KeyboardModifier.NoModifier)

    hx, hy = 210, 90                                # head-rect centre
    r_press = win.eventFilter(None, ev(
        QEvent.Type.MouseButtonPress, hx, hy,
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton))
    r_move = win.eventFilter(None, ev(              # real clicks jitter 1 px
        QEvent.Type.MouseMove, hx + 1, hy,
        Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton))
    r_up = win.eventFilter(None, ev(
        QEvent.Type.MouseButtonRelease, hx, hy,
        Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton))
    assert not r_press and not r_move and not r_up  # page saw the whole click
    assert win._arb.state == touch_desk.PressArbiter.IDLE
    assert calls == []                              # no move / sysmove / js
    # the page derives one tap -> one pat, and the touch branch forwards it
    fwd = []
    assert desktop.touch_control_cmd({"kind": "pat", "part": "head"},
                                     lambda *a: fwd.append(a)) == {"ok": True}
    assert fwd == [("pat", "head", None)]           # exactly one pat notice


def test_avatar_page_url_hang_gate_default_off():
    """The hang ships default-OFF: no ?hang param unless desktop.hang."""
    assert "hang" not in desktop.avatar_page_url({}, host="h", port=1)
    assert "hang" not in desktop.avatar_page_url(
        {"desktop": {"hang": False}}, host="h", port=1)
    url = desktop.avatar_page_url({"desktop": {"hang": True}}, host="h", port=1)
    assert url.endswith("&hang=1")
    assert url.startswith("http://h:1/?desktop=1&texmax=")
