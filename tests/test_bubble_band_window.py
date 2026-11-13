"""desktop.py permanent bubble band, offscreen Qt (docs/TOUCH.md "Speech
bubble headroom"): the window is her body frame PLUS the constant-px band
from launch, and the Qt input mask keeps the empty band click-through while
body AND bubble island stay clickable. Fake runner + offscreen platform
only — never the owner's live compositor.

Each WebEngine window is built in a RE-EXECUTED CHILD PROCESS: several
live QtWebEngine pages sharing one pytest interpreter crash the process
(profile release SIGSEGV/SIGTRAP at teardown — observed in full runs;
"Release of profile requested but WebEnginePage still not deleted").
The parent pytest process never imports Qt here at all.
"""
import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
BASE_W, BASE_H = 420, 680
HR = 160


# ── child body: runs in a fresh process, prints BAND-OK on success ─────────
def _child_main(name: str) -> None:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS",
                          "--no-sandbox --disable-gpu --disable-software-rasterizer")
    for _var in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE",
                 "SWAYSOCK", "DBUS_SESSION_BUS_ADDRESS"):
        os.environ.pop(_var, None)
    sys.path.insert(0, str(REPO))
    from PySide6.QtGui import QRegion  # noqa: E402
    from PySide6.QtWidgets import QApplication  # noqa: E402
    import desktop  # noqa: E402
    from riko import touch_desk  # noqa: E402

    app = QApplication.instance() or QApplication([])  # noqa: F841

    def cfg(headroom=HR):
        return {"desktop": {"width": BASE_W, "height": BASE_H, "opacity": 235,
                            "bubble_headroom": headroom}}

    if name == "size":
        # the SAME resize path main() uses at launch: body at the scale
        # PLUS the band, in one go — this is "headroom applied once"
        win = desktop.AvatarWindow(cfg(), scale=1.0, headroom=HR)
        win.resize(BASE_W, desktop.avatar_scale.window_height(BASE_H, 1.0,
                                                             win.headroom))
        assert win.width() == BASE_W
        assert win.height() == BASE_H + HR          # 680 body + 160 band
        assert win.headroom == HR
        win.close()
        tight = desktop.AvatarWindow(cfg(0), scale=1.0, headroom=0)
        tight.resize(BASE_W, desktop.avatar_scale.window_height(BASE_H, 1.0, 0))
        assert tight.height() == BASE_H             # 0 = the old tight window
        tight.close()
    elif name == "mask":
        # the mask is INPUT-ONLY (docs/TOUCH.md "Speech bubble headroom"):
        # it lives on the QWindow (windowHandle) and the QWidget mask stays
        # EMPTY — a QWidget mask would also clip painting (XShape bounding
        # on xcb) and visibly cut off a hop / raised hand between the ~10 Hz
        # bbox rebuilds.
        win = desktop.AvatarWindow(cfg(), scale=1.0, headroom=HR)
        win.show()
        win.band_dirty = False
        handle = win.windowHandle()
        assert handle is not None
        # empty band, no body data yet -> whole window (pre-first-bbox)
        assert handle.mask().isEmpty()
        assert win.mask().isEmpty()
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        m = handle.mask()
        assert not m.isEmpty()
        assert win.mask().isEmpty(), "QWidget mask must never be set (paint clip)"
        assert m.boundingRect().top() == 184 - touch_desk.BAND_TOP_PAD
        assert m.boundingRect().bottom() == win.height() - 1
        # bubble island in the band becomes clickable too
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640,
                         "hit_extras": [[40, 20, 340, 150]]}
        win.rebuild_band_mask()
        m = handle.mask()
        assert win.mask().isEmpty()
        assert m.boundingRect().top() <= 20
        probe = QRegion(60, 60, 4, 4)      # inside the bubble rect, in the band
        assert not m.intersected(probe).isEmpty()
        empty_band = QRegion(380, 8, 4, 4)  # band px outside every rect
        assert m.intersected(empty_band).isEmpty()
        # losing the bubble drops the island again
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        assert handle.mask().boundingRect().top() == 184 - touch_desk.BAND_TOP_PAD
        assert win.mask().isEmpty()
        win.close()
    elif name == "strip":
        win = desktop.AvatarWindow(cfg(), scale=1.0, headroom=HR)
        win.show()
        handle = win.windowHandle()
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        assert not handle.mask().isEmpty()
        win.roam_strip = True            # the strip owns its own region
        win.rebuild_band_mask()
        assert handle.mask().isEmpty()
        assert win.mask().isEmpty()
        win.roam_strip = False
        win.last_bbox = {}               # body data lost -> full window
        win.rebuild_band_mask()
        assert handle.mask().isEmpty()
        assert win.mask().isEmpty()
        win.close()
    elif name == "leave":
        # RoamController.leave_strip must restore the band input hint
        # immediately (the strip cleared it on entry and shapes input itself)
        win = desktop.AvatarWindow(cfg(), scale=1.0, headroom=HR)
        win.show()
        win.roam_strip = False
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        assert not win.windowHandle().mask().isEmpty()
        roam_cfg = {"desktop": {"width": BASE_W, "height": BASE_H,
                                "roam": "strip", "roam_backend": "xcb"}}
        roamc = desktop.RoamController(win, roam_cfg, scale=1.0)
        roamc.in_strip = True            # enter ran (xcb): strip owns input
        win.roam_strip = True
        win.windowHandle().setMask(QRegion())   # the entry-time clear
        roamc.leave_strip()
        assert win.roam_strip is False, "back to the floating window"
        assert not win.windowHandle().mask().isEmpty(), \
            "leave_strip restores the band input hint"
        assert win.mask().isEmpty()
        win.close()
    elif name == "noband":
        win = desktop.AvatarWindow(cfg(0), scale=1.0, headroom=0)
        win.show()
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        assert win.windowHandle().mask().isEmpty()
        assert win.mask().isEmpty()
        win.close()
    else:
        raise SystemExit(f"unknown child {name!r}")
    print("BAND-OK")


if __name__ == "__main__":
    _child_main(sys.argv[1])
    sys.exit(0)


# ── parent: one subprocess per WebEngine scenario ──────────────────────────
import pytest  # noqa: E402


@pytest.mark.parametrize("case", ["size", "mask", "strip", "leave", "noband"])
def test_band_window_case(case):
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    r = subprocess.run([sys.executable, str(Path(__file__)), case],
                       capture_output=True, text=True, timeout=180, env=env)
    tail = (r.stdout + r.stderr)[-1200:]
    assert r.returncode == 0 and "BAND-OK" in r.stdout, \
        f"child {case} rc={r.returncode}\n{tail}"
