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
