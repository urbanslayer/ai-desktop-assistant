"""Permanent speech-bubble band (docs/TOUCH.md "Speech bubble headroom",
owner decision 2026-11-13, revised): the desktop window is her body frame
PLUS a constant-px empty band on top, from launch, always — so neither she
nor the bubble moves when she talks and NO window geometry dispatch happens
on show/hide.

Pure half: the headroom math (riko/avatar_scale.py), the fake-hyprctl sizer
dispatches (headroom constant across a scale gesture, feet anchored, the
monitor cap paying for the band), the persisted-state round trip (scale
only — an old avatar_scale.json must never make her jump by the headroom),
and the click-through mask rects (riko/touch_desk.band_mask_rects). The Qt
half is tests/test_bubble_band_window.py (offscreen).
"""
import json
import os
import re

from riko import appstate, avatar_scale as asc, touch_desk as td

BASE_W, BASE_H = 420, 680
HR = 160

# synthetic single 1920x1080 monitor at (0,0), no bars reserved
MON = (0, 0, 1920, 1080)


# ── config value ──────────────────────────────────────────────────────

def test_headroom_px_default_and_clamps():
    assert asc.headroom_px(160) == 160
    assert asc.headroom_px(0) == 0            # 0 = the old tight window
    assert asc.headroom_px("200") == 200
    assert asc.headroom_px(-40) == 0
    assert asc.headroom_px(10_000) == asc.HEADROOM_MAX
    for junk in (None, "", "abc", float("nan"), float("inf"), object()):
        assert asc.headroom_px(junk) == asc.HEADROOM_DEFAULT


def test_config_ships_a_documented_default():
    import yaml
    cfg = yaml.safe_load(open(os.path.join(os.path.dirname(__file__), "..",
                                           "character_config.yaml")))
    assert cfg["desktop"]["bubble_headroom"] == asc.HEADROOM_DEFAULT


# ── the math: band on top, body pixels untouched ─────────────────────

def test_window_height_band_never_scales():
    assert asc.body_height(BASE_H, 1.0) == 680
    assert asc.window_height(BASE_H, 1.0, 0) == 680          # disabled
    assert asc.window_height(BASE_H, 1.0, HR) == 840
    assert asc.window_height(BASE_H, 2.0, HR) == 1360 + HR   # px, not x2
    assert asc.window_height(BASE_H, 0.5, HR) == 340 + HR


def test_effective_scale_pays_for_the_band():
    # tall monitor so only the feet-anchored AVAILABLE room caps: the band
    # eats into the BODY room under the anchored feet line
    tall = (0, 0, 1920, 3000)
    full = asc.effective_scale(tall, BASE_W, BASE_H, 9.9, avail_h=1080)
    banded = asc.effective_scale(tall, BASE_W, BASE_H, 9.9,
                                 avail_h=1080, extra_h=HR)
    assert abs(full - 1080 / BASE_H) < 1e-9
    assert abs(banded - (1080 - HR) / BASE_H) < 1e-9
    # the monitor-fit cap subtracts it too
    fit = asc.effective_scale(MON, BASE_W, BASE_H, 9.9)
    fit_band = asc.effective_scale(MON, BASE_W, BASE_H, 9.9, extra_h=HR)
    assert fit > fit_band
    assert abs(fit - (1080 - 40) / BASE_H) < 1e-9
    assert abs(fit_band - (1080 - 40 - HR) / BASE_H) < 1e-9


def test_scaled_geometry_band_raises_only_the_top_edge():
    cur = (1460, 240, BASE_W, BASE_H + HR)      # window already carries the band
    tight = asc.scaled_geometry(MON, cur, BASE_W, BASE_H, 1.0)
    banded = asc.scaled_geometry(MON, cur, BASE_W, BASE_H, 1.0, extra_h=HR)
    # bottom edge (= her feet line) identical, top edge higher by the band
    assert tight[1] + tight[3] == banded[1] + banded[3]
    assert banded[2] == tight[2] == BASE_W
    assert banded[3] == tight[3] + HR == BASE_H + HR
    # x centre unchanged
    assert tight[0] + tight[2] / 2 == banded[0] + banded[2] / 2


def test_scaled_geometry_is_idempotent_with_the_band():
    # launch -> scale fit -> another fit: geometry stable, nothing drifts
    cur = (1460, 1080 - (BASE_H + HR), BASE_W, BASE_H + HR)
    g1 = asc.scaled_geometry(MON, cur, BASE_W, BASE_H, 1.0, extra_h=HR)
    g2 = asc.scaled_geometry(MON, g1, BASE_W, BASE_H, 1.0, extra_h=HR)
    assert g1 == g2 == (1460, 1080 - BASE_H - HR, BASE_W, BASE_H + HR)


# ── persisted state: scale only, headroom applied at apply time ──────

def test_scale_round_trip_does_not_drift_with_the_band(tmp_path, monkeypatch):
    monkeypatch.setenv("RIKO_APP_STATE_DIR", str(tmp_path))
    # an avatar_scale.json from BEFORE the band (just a scale) still loads…
    assert asc.headroom_px(160) == HR
    assert appstate.save_scale("p1", 1.35)
    s = appstate.load_scale("p1")
    assert s == 1.35
    h1 = asc.window_height(BASE_H, s, HR)
    # …and a save -> load -> save round trip through it is stable
    assert appstate.save_scale("p1", s)
    s2 = appstate.load_scale("p1")
    assert s2 == s and asc.window_height(BASE_H, s2, HR) == h1 == 918 + HR
    # the state file stores NO pixels: nothing can carry the band into it
    blob = json.loads((tmp_path / "avatar_scale.json").read_text())
    assert blob == {"p1": 1.35}


# ── the compositor half: fake hyprctl, zero talk-time dispatches ─────

def _row(at, size, cls="riko", addr="0x1111"):
    return {"class": cls, "address": addr, "title": "Riko",
            "at": list(at), "size": list(size), "monitor": 0}


class FakeHypr:
    """clients/monitors answer with synthetic rows for MON; --batch records
    and applies like the compositor (one IPC request, 'ok' per part)."""

    def __init__(self, at, size):
        self.at, self.size = list(at), list(size)
        self.dispatches = []

    def __call__(self, argv, timeout=None, **kw):
        class R:
            returncode, stderr = 0, ""
        argv = list(argv)
        if argv[:2] == ["hyprctl", "--batch"]:
            self.dispatches.append(argv)
            for part in argv[2].split(" ; "):
                xy = [int(v) for _, v in re.findall(r"([xy])=(-?\d+)", part)]
                if "window.resize" in part:
                    self.size = xy[:2]
                elif "window.move" in part:
                    self.at = xy[:2]
            R.stdout = "\n\n\n".join(["ok"] * 2)
            return R
        if argv[:2] == ["hyprctl", "clients"]:
            R.stdout = json.dumps([_row(self.at, self.size)])
            return R
        if argv[:2] == ["hyprctl", "monitors"]:
            R.stdout = json.dumps([{"id": 0, "name": "MOCK", "disabled": False,
                                    "width": 1920, "height": 1080, "scale": 1.0,
                                    "x": 0, "y": 0, "transform": 0,
                                    "reserved": [0, 0, 0, 0]}])
            return R
        raise AssertionError(f"unexpected argv {argv}")


def _sizer(headroom, at, size):
    fake = FakeHypr(at, size)
    return asc.HyprlandSizer(BASE_W, BASE_H, "riko", runner=fake,
                             style="lua", headroom=headroom), fake


def test_sizer_apply_carries_the_band_and_anchors_feet():
    bottom = 1080
    sizer, fake = _sizer(HR, [1460, bottom - BASE_H - HR], [BASE_W, BASE_H + HR])
    res = sizer.apply(1.0)
    assert res["ok"]
    (x, y, w, h), = [res["geometry"]]
    assert (w, h) == (BASE_W, BASE_H + HR)          # body + band, unchanged
    assert y + h == bottom                          # feet never moved
    assert len(fake.dispatches) == 1                # ONE batched request


def test_sizer_scale_gesture_keeps_the_band_constant():
    bottom = 1080
    sizer, fake = _sizer(HR, [1460, bottom - BASE_H - HR], [BASE_W, BASE_H + HR])
    res = sizer.apply(1.5)                          # grow
    (x, y, w, h), = [res["geometry"]]
    # monitor-fit cap pays for the band: body stops at (1080-40-160)/680
    s = res["scale"]
    assert abs(s - (1080 - 40 - HR) / BASE_H) < 1e-6
    assert h == asc.window_height(BASE_H, s, HR)
    assert y + h == bottom and h - asc.body_height(BASE_H, s) == HR
    res = sizer.apply(1.0)                          # fit back
    assert res["geometry"][3] == BASE_H + HR
    assert res["geometry"][1] + res["geometry"][3] == bottom


def test_sizer_fit_cap_accounts_for_the_band():
    bottom = 1080
    sizer_t, _ = _sizer(0, [1460, bottom - BASE_H], [BASE_W, BASE_H])
    sizer_b, _ = _sizer(HR, [1460, bottom - BASE_H - HR], [BASE_W, BASE_H + HR])
    cap_t, cap_b = sizer_t.fit_cap(), sizer_b.fit_cap()
    assert cap_b < cap_t
    assert abs(cap_t - (1080 - 40) / BASE_H) < 1e-6
    assert abs(cap_b - (1080 - 40 - HR) / BASE_H) < 1e-6


def test_no_talk_time_window_dispatches_left_in_the_desktop():
    # the page used to POST /control/bubble-room on bubble show/release and
    # the desktop used to answer it with a hyprctl geometry change. Both
    # halves are gone: nothing between "bubble shows" and "bubble hides"
    # can touch the window now.
    for rel in ("desktop.py", "riko/viewer.py",
                os.path.join("client", "index.html")):
        src = open(os.path.join(os.path.dirname(__file__), "..", rel)).read()
        assert "bubble-room" not in src and "bubble_room" not in src, rel
    assert not os.path.exists(os.path.join(os.path.dirname(__file__), "..",
                                           "riko", "bubble_room.py"))
    assert not os.path.exists(os.path.join(os.path.dirname(__file__), "..",
                                           "client", "js", "bubble_room.js"))


# ── click-through mask for the band (pure half) ──────────────────────

BBOX = {"x": 120, "y": 184, "w": 180, "h": 640, "hips_y": 700,
        "parts": {"head": [170, 190, 80, 90], "torso": [160, 300, 100, 160]}}


def test_band_mask_keeps_body_interactive_and_band_passthrough():
    rects = td.band_mask_rects(BBOX, HR, 420, 840)
    assert rects == [(0, 184 - td.BAND_TOP_PAD, 420,
                      840 - (184 - td.BAND_TOP_PAD))]


def test_band_mask_adds_the_bubble_island():
    with_bubble = dict(BBOX, hit_extras=[[40, 20, 340, 150]])
    rects = td.band_mask_rects(with_bubble, HR, 420, 840)
    assert rects[0] == (0, 184 - td.BAND_TOP_PAD, 420, 840 - (184 - td.BAND_TOP_PAD))
    # R2 chunk 2: the island carries side/top/bottom slack, clamped to the window
    assert (40 - td.BAND_SIDE_PAD, 20 - td.BAND_ISLAND_TOP_PAD,
            340 + 2 * td.BAND_SIDE_PAD,
            150 + td.BAND_ISLAND_TOP_PAD + td.BAND_BOTTOM_PAD) in rects[1:]


def test_band_mask_edge_padding_applied_and_clamped():
    # R2 chunk 2 (Wayland hover audit): the island rects grow by
    # BAND_SIDE_PAD left/right, BAND_ISLAND_TOP_PAD up and BAND_BOTTOM_PAD
    # down, clamped to the window bounds — an island flush with an edge must
    # not grow past it. The full-width main band rect is untouched (its
    # sides/bottom are never mask edges; its top carries BAND_TOP_PAD).
    island = dict(BBOX, hit_extras=[[0, 20, 60, 900]])   # flush left, past bottom
    rects = td.band_mask_rects(island, HR, 420, 840)
    grown = [r for r in rects if r[1] == 20 - td.BAND_ISLAND_TOP_PAD]
    assert grown == [(0, 20 - td.BAND_ISLAND_TOP_PAD,
                      60 + td.BAND_SIDE_PAD, 840 - (20 - td.BAND_ISLAND_TOP_PAD))]
    assert rects[0] == (0, 184 - td.BAND_TOP_PAD, 420, 840 - (184 - td.BAND_TOP_PAD))


def test_band_mask_follows_a_raised_hand_or_hops():
    waving = {"parts": {"head": [170, 190, 80, 90],
                        "hand_r": [300, 60, 40, 40]}}   # hand inside the band
    rects = td.band_mask_rects(waving, HR, 420, 840)
    assert rects == [(0, 60 - td.BAND_TOP_PAD, 420, 840 - (60 - td.BAND_TOP_PAD))]


def test_band_mask_disabled_cases():
    assert td.band_mask_rects(BBOX, 0, 420, 680) is None      # no band
    assert td.band_mask_rects({}, HR, 420, 840) is None       # no data yet
    assert td.band_mask_rects({"y": "x"}, HR, 420, 840) is None
    assert td.band_mask_rects(BBOX, HR, 0, 840) is None       # degenerate


def test_interactive_at_still_defers_presses_on_the_bubble_island():
    with_bubble = dict(BBOX, hit_extras=[[40, 20, 340, 150]])
    assert td.interactive_at(with_bubble, 200, 90)     # press on the bubble
    assert not td.interactive_at(with_bubble, 20, 10)  # empty band = drag/pass


def test_band_mask_is_input_only_never_paint_clip():
    """The band click-through mask is INPUT-only: it is set on the QWindow
    (windowHandle().setMask — Qt 6 docs qwindow.html#setMask: "a hint to the
    windowing system that the application does not want to receive mouse or
    touch input outside the given region"; QtWayland maps it to
    wl_surface.set_input_region and paints everything), NEVER on the QWidget
    (QWidget::setMask also clips PAINTING — XShape bounding on X11 — and the
    ~10 Hz rebuild from bbox posts would visibly cut off a hop, a raised
    hand or the bubble tail between rebuilds). The roam strip clears the
    QWindow mask on entry (it shapes input itself) and leave_strip restores
    the band hint. tests/test_bubble_band_window.py verifies live behaviour
    offscreen."""
    src = open(os.path.join(os.path.dirname(__file__), "..",
                            "desktop.py")).read()
    rebuild = src[src.index("def rebuild_band_mask"):src.index("def js(")]
    assert "handle.setMask(region)" in rebuild
    assert not re.search(r"self\.setMask\((?!QRegion\(\))", rebuild), \
        "rebuild_band_mask must never put a region on the QWidget mask"
    enter = src[src.index("def enter_strip"):src.index("def leave_strip")]
    assert "windowHandle()" in enter and "setMask(QRegion())" in enter
    assert "self.win.setMask(" not in enter, \
        "strip entry clears the QWindow input mask, not the widget mask"
    leave = src[src.index("def leave_strip"):src.index("def _place")]
    assert "rebuild_band_mask()" in leave and "roam_strip = False" in leave, \
        "leaving the strip must restore the band input hint"
