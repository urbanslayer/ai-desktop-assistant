"""desktop.py permanent bubble band, offscreen Qt (docs/TOUCH.md "Speech
bubble headroom"): the window is her body frame PLUS the constant-px band
from launch, and the Qt input mask keeps the empty band click-through while
body AND bubble island stay clickable. Fake runner + offscreen platform
only — never the owner's live compositor."""
import os

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ.setdefault("QTWEBENGINE_CHROMIUM_FLAGS",
                      "--no-sandbox --disable-gpu --disable-software-rasterizer")
for _var in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE",
             "SWAYSOCK", "DBUS_SESSION_BUS_ADDRESS"):
    os.environ.pop(_var, None)

import pytest  # noqa: E402
from PySide6.QtGui import QRegion  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import desktop  # noqa: E402
from riko import touch_desk  # noqa: E402

BASE_W, BASE_H = 420, 680
HR = 160


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _cfg():
    return {"desktop": {"width": BASE_W, "height": BASE_H, "opacity": 235,
                        "bubble_headroom": HR}}


def _win(qapp, headroom=HR, scale=1.0):
    return desktop.AvatarWindow(_cfg(), scale=scale, headroom=headroom)


def test_window_is_body_plus_band_from_construction(qapp):
    win = _win(qapp)
    try:
        # the SAME resize path main() uses at launch: body at the scale
        # PLUS the band, in one go — this is "headroom applied once"
        win.resize(BASE_W, desktop.avatar_scale.window_height(BASE_H, 1.0,
                                                             win.headroom))
        assert win.width() == BASE_W
        assert win.height() == BASE_H + HR          # 680 body + 160 band
        assert win.headroom == HR
        tight = _win(qapp, headroom=0)
        tight.resize(BASE_W, desktop.avatar_scale.window_height(BASE_H, 1.0, 0))
        assert tight.height() == BASE_H             # 0 = the old tight window
    finally:
        win.deleteLater()


def test_band_mask_clickthrough_body_and_bubble_stay_live(qapp):
    win = _win(qapp)
    try:
        win.show()
        win.band_dirty = False
        # empty band, no body data yet -> whole window (pre-first-bbox)
        assert win.mask().isEmpty()
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        m = win.mask()
        assert not m.isEmpty()
        assert m.boundingRect().top() == 184 - touch_desk.BAND_TOP_PAD
        assert m.boundingRect().bottom() == win.height() - 1
        # bubble island in the band becomes clickable too
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640,
                         "hit_extras": [[40, 20, 340, 150]]}
        win.rebuild_band_mask()
        m = win.mask()
        assert m.boundingRect().top() <= 20
        probe = QRegion(60, 60, 4, 4)      # inside the bubble rect, in the band
        assert not m.intersected(probe).isEmpty()
        empty_band = QRegion(380, 8, 4, 4)  # band px outside every rect
        assert m.intersected(empty_band).isEmpty()
        # losing the bubble drops the island again
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        assert win.mask().boundingRect().top() == 184 - touch_desk.BAND_TOP_PAD
    finally:
        win.close()
        win.deleteLater()


def test_strip_and_no_band_windows_clear_the_mask(qapp):
    win = _win(qapp)
    try:
        win.show()
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        assert not win.mask().isEmpty()
        win.roam_strip = True            # the strip owns its own region
        win.rebuild_band_mask()
        assert win.mask().isEmpty()
        win.roam_strip = False
        win.last_bbox = {}               # body data lost -> full window
        win.rebuild_band_mask()
        assert win.mask().isEmpty()
    finally:
        win.close()
        win.deleteLater()


def test_no_band_config_never_masks(qapp):
    win = _win(qapp, headroom=0)
    try:
        win.show()
        win.last_bbox = {"x": 120, "y": 184, "w": 180, "h": 640}
        win.rebuild_band_mask()
        assert win.mask().isEmpty()
    finally:
        win.close()
        win.deleteLater()
