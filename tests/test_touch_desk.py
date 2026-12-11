"""Unit tests for riko/touch_desk.py: the press-arbitration state machine on
synthetic event sequences + the sit-edge maths (docs/TOUCH.md). Pure Python:
no Qt, no compositor, no clock — exactly the contract's 'keep the Qt glue
thin, unit-test the state machine'."""
import json
import os
import pathlib

import pytest

from riko import touch_desk as td

FIX = os.path.join(os.path.dirname(__file__), "fixtures")

BBOX = {"x": 100, "y": 50, "w": 200, "h": 500, "hips_y": 470,
        "parts": {"head": {"x": 170, "y": 60, "w": 60, "h": 60},
                  "hand_left": [60, 250, 40, 40],
                  "torso": {"x": 150, "y": 130, "w": 100, "h": 150}}}   # not a limb


# ── limb lookup ────────────────────────────────────────────────────────────

def test_limb_at_head_and_hand():
    assert td.limb_at(BBOX, 200, 90) == "head"
    assert td.limb_at(BBOX, 70, 270) == "hand_left"
    assert td.limb_at(BBOX, 120, 120) is None       # window, not a limb
    assert td.limb_at(BBOX, 200, 200) is None        # torso: not in LIMB_PARTS


def test_limb_at_junk_bbox():
    for junk in (None, {}, {"parts": None}, {"parts": []},
                 {"parts": {"head": "nope"}}, {"parts": {"head": [1, 2]}},
                 {"parts": {"head": {"x": 0, "y": 0, "w": 0, "h": 10}}}):
        assert td.limb_at(junk, 5, 5) is None


# ── the tall head rect: hair/hat presses are interactive, not window drags ──
# Live bug 2026-12: parts.head was a cube on the skull bone, so a pat on the
# TOP of her head fell off every limb rect and desktop.py's arbiter consumed
# it as startSystemMove. The page now reports a tall rect (client/js/
# touch_parts.js: chin -> hair/hat top); these assert the desk side keeps it
# interactive and the arbiter DEFERs instead of moving.

TALL_HEAD = {"x": 100, "y": 40, "w": 200, "h": 500, "hips_y": 470,
             "parts": {"head": [170, 20, 60, 100],    # tall: hat area above
                       "torso": [150, 130, 100, 150]}}


def test_interactive_at_tall_head_rect():
    # hair/hat top of the head rect (above the old bone-centred cube)
    assert td.interactive_at(TALL_HEAD, 200, 30) is True
    assert td.interactive_at(TALL_HEAD, 200, 90) is True    # mid-head
    assert td.interactive_at(TALL_HEAD, 120, 30) is False   # beside the head
    assert td.interactive_at(TALL_HEAD, 200, 300) is False  # below, window


def test_head_press_defers_not_moves():
    a = td.PressArbiter()
    inside = td.interactive_at(TALL_HEAD, 200, 30)   # the arbiter's input
    assert a.press(200, 30, 1000, inside_limb=inside) == td.DEFER
    assert a.state == a.PENDING
    assert a.motion(202, 31, 1100) == "none"         # tiny move: still deciding


def test_band_mask_covers_tall_head():
    # band_mask_rects takes the min of the parts' y, so the taller head rect
    # keeps the hat area input-interactive (the band starts above it)
    rects = td.band_mask_rects(TALL_HEAD, 40, 300, 600)
    assert rects
    assert min(r[1] for r in rects) <= 20            # head rect top covered


def test_interactive_at_padded_island_ring():
    # R2 chunk 2: interactive_at is aligned with the padded island rects —
    # a press in the 8 px slack ring around a bubble island is interactive
    # (page), not an off-limb window drag.
    bbox = dict(BBOX, hit_extras=[[92, 10, 60, 40]])   # island: x 92..152, y 10..50
    assert td.interactive_at(bbox, 120, 30) is True               # inside the island
    assert td.interactive_at(bbox, 92 - 4, 30) is True            # left ring
    assert td.interactive_at(bbox, 92 + 60 + 4, 30) is True       # right ring
    assert td.interactive_at(bbox, 120, 10 - 4) is True           # top ring
    assert td.interactive_at(bbox, 120, 10 + 40 + 4) is True      # bottom ring
    assert td.interactive_at(bbox, 92 - 12, 30) is False          # past the ring
    assert td.interactive_at(bbox, 120, 10 + 40 + 12) is False    # past the ring


# ── R3 reaction zones: upper_chest / lower_waist are interactive, not limbs ──
# Live bug 2026-12 (owner: "tapping the chest/waist sometimes drags, she never
# responds"): computeParts() posts parts.upper_chest / parts.lower_waist, but
# LIMB_PARTS never grew them, so interactive_at() was always False over the
# bands and desktop.py consumed every zone press as startSystemMove. The desk
# side now accepts the zone rects (ZONE_PARTS) WITHOUT adding them to
# LIMB_PARTS / limb_at() — other callers treat limbs as grabbable — and keeps
# torso/hips out so the middle torso stays a drag.

# A bbox shaped exactly like computeParts() output: the torso rect [140,120,
# 120,200] split at the ROUNDED y1/y2 boundaries (y1 = 120 + round(0.3*200) =
# 180, y2 = 120 + round(0.7*200) = 260) into three stacked, edge-adjacent
# bands — upper_chest [140,120,120,60], torso [140,180,120,80], lower_waist
# [140,260,120,60] — plus real limbs around them.
ZONE_BBOX = {"x": 100, "y": 40, "w": 240, "h": 620, "hips_y": 470,
             "parts": {"head": [170, 20, 60, 90],
                       "hand_r": [250, 300, 30, 30],
                       "upper_chest": [140, 120, 120, 60],
                       "torso": [140, 180, 120, 80],
                       "lower_waist": [140, 260, 120, 60],
                       "hips": [150, 320, 100, 60]}}


def test_zone_rects_and_zone_at():
    # zone_rects keeps ONLY the zone parts (limbs/torso/hips stay out)
    assert [(p, x, y, w, h) for p, x, y, w, h in td.zone_rects(ZONE_BBOX)] == [
        ("upper_chest", 140.0, 120.0, 120.0, 60.0),
        ("lower_waist", 140.0, 260.0, 120.0, 60.0)]
    assert td.zone_at(ZONE_BBOX, 200, 150) == "upper_chest"   # centre
    assert td.zone_at(ZONE_BBOX, 200, 290) == "lower_waist"   # centre
    assert td.zone_at(ZONE_BBOX, 200, 220) is None            # torso band
    assert td.zone_at(ZONE_BBOX, 200, 90) is None             # head, not a zone
    # junk zone entries are skipped, never raised (same rules as limb_rects)
    for junk in (None, {}, {"parts": None}, {"parts": {"upper_chest": "nope"}},
                 {"parts": {"upper_chest": [1, 2]}},
                 {"parts": {"upper_chest": [0, 0, 0, 10]}},
                 {"parts": {"lower_waist": {"x": 0, "y": 0, "w": 5, "h": 0}}}):
        assert td.zone_rects(junk) == []
        assert td.zone_at(junk, 5, 5) is None
    # the dict rect form works too
    assert td.zone_at({"parts": {"upper_chest": {"x": 10, "y": 20,
                                                 "w": 30, "h": 40}}},
                      20, 30) == "upper_chest"


def test_zones_are_not_limbs():
    # R3: zones must NOT join LIMB_PARTS / limb_at() — other callers treat
    # limbs as grabbable; a zone is a press target, not a grab anchor.
    assert "upper_chest" not in td.LIMB_PARTS
    assert "lower_waist" not in td.LIMB_PARTS
    assert td.limb_at(ZONE_BBOX, 200, 150) is None
    assert td.limb_at(ZONE_BBOX, 200, 290) is None


def test_interactive_at_zone_centres_and_edges():
    # centre of each zone: interactive (the page sees the press)
    assert td.interactive_at(ZONE_BBOX, 200, 150) is True    # upper_chest mid
    assert td.interactive_at(ZONE_BBOX, 200, 290) is True    # lower_waist mid
    # all four edges of each zone (inclusive containment, exact rects)
    for x, y in [(140, 120), (260, 120), (140, 180), (260, 180)]:
        assert td.interactive_at(ZONE_BBOX, x, y) is True, (x, y)
    for x, y in [(140, 260), (260, 260), (140, 320), (260, 320)]:
        assert td.interactive_at(ZONE_BBOX, x, y) is True, (x, y)
    # 1 px INTO the torso band: still the window drag, not a zone
    assert td.interactive_at(ZONE_BBOX, 200, 181) is False   # below upper_chest
    assert td.interactive_at(ZONE_BBOX, 200, 259) is False   # above lower_waist
    # off the band span in x: never a zone
    assert td.interactive_at(ZONE_BBOX, 139, 150) is False
    assert td.interactive_at(ZONE_BBOX, 261, 290) is False


def test_zone_press_defers_torso_press_moves():
    # end-to-end through the arbiter: a zone press DEFERs (the page owns
    # it), a torso press still MOVEs instantly (the middle torso stays a drag)
    a = td.PressArbiter()
    chest = td.interactive_at(ZONE_BBOX, 200, 150)
    assert a.press(200, 150, 1000, inside_limb=chest) == td.DEFER
    assert a.state == a.PENDING
    assert a.release(1100) == "tap"          # a zone tap reaches the page
    assert a.state == a.IDLE
    torso = td.interactive_at(ZONE_BBOX, 200, 220)
    assert torso is False
    assert a.press(200, 220, 2000, inside_limb=torso) == td.MOVE
    assert a.state == a.MOVING


def test_zone_press_still_escalates_to_drag_and_hold_grabs():
    # R3 intended behaviour (docs/TOUCH.md "R3 client notes"): zones go
    # through DEFER, so a move > MOVE_PX within HOLD_MS still escalates to a
    # window drag; a still hold >= HOLD_MS ends as the page's grab side.
    a = td.PressArbiter()
    inside = td.interactive_at(ZONE_BBOX, 200, 290)
    assert a.press(200, 290, 0, inside_limb=inside) == td.DEFER
    assert a.motion(207, 290, 240) == td.MOVE        # 7 px inside 250 ms: drag
    assert a.state == a.MOVING
    a2 = td.PressArbiter()
    assert a2.press(200, 150, 0, inside_limb=inside) == td.DEFER
    assert a2.motion(201, 150, 250) == "grab"        # still >= 250 ms
    assert a2.state == a2.GRABBED


# ── arbitration: press elsewhere = instant move (the old feel) ────────────

def test_press_outside_limb_moves_immediately():
    a = td.PressArbiter()
    assert a.press(120, 120, 1000, inside_limb=False) == td.MOVE
    assert a.state == a.MOVING
    assert a.motion(180, 130, 1010) == "none"       # moves while moving: inert
    assert a.release(1200) == "none"
    assert a.state == a.IDLE


# ── arbitration: press on a limb ──────────────────────────────────────────

def test_hold_still_then_page_grabs():
    a = td.PressArbiter()                          # hold_ms=250, move_px=6
    assert a.press(200, 90, 1000, inside_limb=True) == td.DEFER
    assert a.pending
    assert a.motion(202, 91, 1100) == "none"        # tiny move, still deciding
    assert a.motion(201, 90, 1260) == "grab"        # >= 250 ms: the page's now
    assert a.state == a.GRABBED
    assert a.motion(260, 90, 1300) == "none"        # a later big move is a grab, not a drag
    assert a.release(1500) == "none"


def test_quick_move_within_hold_window_becomes_drag():
    a = td.PressArbiter()
    assert a.press(200, 90, 1000, inside_limb=True) == td.DEFER
    assert a.motion(207, 90, 1240) == td.MOVE       # 7 px at 240 ms (< 250)
    assert a.state == a.MOVING


def test_move_after_hold_window_is_a_grab_not_a_drag():
    a = td.PressArbiter()
    a.press(200, 90, 1000, inside_limb=True)
    assert a.motion(300, 300, 1251) == "grab"       # dt >= 250 beats distance
    assert a.state == a.GRABBED


def test_exact_thresholds():
    a = td.PressArbiter()
    a.press(100, 100, 0, inside_limb=True)
    assert a.motion(106, 100, 249.9) == "none"      # exactly 6 px is NOT > 6
    a.press(100, 100, 0, inside_limb=True)
    assert a.motion(107, 100, 249.9) == td.MOVE     # 7 px within window: drag
    a.press(100, 100, 0, inside_limb=True)
    assert a.motion(107, 100, 250) == "grab"        # exactly 250 ms: hold wins


def test_release_before_hold_is_a_tap_and_resets():
    a = td.PressArbiter()
    a.press(200, 90, 1000, inside_limb=True)
    assert a.motion(202, 91, 1050) == "none"
    assert a.release(1120) == "tap"                 # page saw the whole click
    assert a.state == a.IDLE
    assert a.press(120, 120, 1200, inside_limb=False) == td.MOVE  # clean slate


def test_tick_resolves_still_press_without_motion():
    a = td.PressArbiter()
    a.press(200, 90, 1000, inside_limb=True)
    assert a.tick(1100) == "none"
    assert a.tick(1251) == "grab"
    assert a.tick(1300) == "none"                   # already decided


def test_second_press_while_pending_passes_to_page():
    a = td.PressArbiter()
    a.press(200, 90, 1000, inside_limb=True)
    assert a.press(120, 120, 1050, inside_limb=False) == td.PASS
    assert a.pending                                # still deciding the first press


def test_release_ends_moving_state():
    a = td.PressArbiter()
    a.press(200, 90, 1000, inside_limb=True)
    a.motion(240, 160, 1100)                        # -> MOVING
    assert a.release(1400) == "none"
    assert a.state == a.IDLE


# ── sit-edge maths ─────────────────────────────────────────────────────────

def test_edge_y_css_and_dpr():
    # monitor bottom 1080, window top 500: 580 CSS px of window below the edge
    assert td.edge_y_css(1080, 500) == 580
    # physical px from hyprctl with scale 1.25 -> logical/CSS px
    assert td.edge_y_css(1080, 500, dpr=1.25) == pytest.approx(580 / 1.25)
    # a window entirely below the edge: negative -> any hips >= edge: sit
    assert td.edge_y_css(1080, 1100) == -20


def test_sit_watcher_sits_at_edge_and_stands_when_lifted():
    w = td.SitWatcher()
    assert w.update(300, 580) is None               # hips well above the edge
    assert w.update(574, 580) == "sit:580"          # 574 >= 580 - 8
    assert w.sitting
    assert w.update(575, 580) is None               # unchanged edge: no spam
    assert w.update(580, 583) is None               # edge moved 3 px: no re-emit
    assert w.update(580, 587) == "sit:587"          # >= 4 px: re-emit
    assert w.update(548, 587) is None               # 548 >= 587-40: still sitting
    assert w.update(546, 587) == "stand"            # < edge - 40: stood up
    assert not w.sitting
    assert w.update(535, 580) is None               # standing, hips not at edge


def test_sit_watcher_ignores_missing_hips():
    w = td.SitWatcher()
    assert w.update(None, 580) is None
    assert w.update(600, None) is None
    assert not w.sitting
    assert w.update(600, 580) == "sit:580"


def test_sit_watcher_stands_offscreen_window_bottom():
    # window dragged so its top is below the monitor bottom: edge <= 0, so
    # any posted hips (>= 0) sit; lifting the hips needs hips < edge - 40.
    w = td.SitWatcher()
    assert w.update(0, -20) == "sit:-20"
    assert w.sitting


# ── hyprctl monitor lookup (recorded fixtures only) ───────────────────────

@pytest.fixture
def hypr_monitors():
    with open(os.path.join(FIX, "hypr_real_monitors.json")) as fh:
        return json.load(fh)


@pytest.fixture
def hypr_clients():
    with open(os.path.join(FIX, "hypr_real_clients_riko.json")) as fh:
        return json.load(fh)


def test_monitor_from_hypr_fixture(hypr_monitors, hypr_clients):
    own = next(c for c in hypr_clients if c.get("class") == "riko")
    at = own["at"]
    mon = td.monitor_from_hypr(hypr_monitors, at)
    assert mon is not None
    assert mon["bottom"] > at[1]
    assert mon["scale"] >= 1.0
    # edge maths on the owner's recorded numbers: window hangs below the
    # screen bottom -> small/negative edge in CSS px after dividing by scale
    edge = td.edge_y_css(mon["bottom"], at[1], dpr=mon["scale"])
    assert edge == (mon["bottom"] - at[1]) / mon["scale"]


def test_monitor_from_hypr_picks_containing_then_overlap(hypr_monitors):
    ms = [dict(m) for m in hypr_monitors if not m.get("disabled")]
    first = ms[0]
    x, y = first["x"], first["y"]
    assert td.monitor_from_hypr(ms, [x + 5, y + 5])["name"] == first["name"]
    assert td.monitor_from_hypr(ms, [-10_000, -10_000]) is None   # nowhere near
    assert td.monitor_from_hypr([], [0, 0]) is None
    assert td.monitor_from_hypr(ms, "junk") is None


# ── hyprctl sit-edge maths (fixtures only; live hyprctl never runs here) ──

def _hypr_fixture_rows():
    import json, pathlib
    fx = pathlib.Path(__file__).parent / "fixtures"
    return (json.loads((fx / "hypr_real_clients_riko.json").read_text()),
            json.loads((fx / "hypr_real_monitors.json").read_text()))


def test_edge_y_from_hypr_real_fixture():
    from riko.avatar_scale import monitor_rect_for
    clients, monitors = _hypr_fixture_rows()
    match = lambda c: c.get("initialClass") == "riko"
    row = next(c for c in clients if match(c))
    rect = monitor_rect_for(row, monitors)
    edge = td.edge_y_from_hypr(clients, monitors, match)
    assert edge == pytest.approx(rect[1] + rect[3] - row["at"][1])
    # hanging off the bottom: window top 100 px above the usable edge
    hung = dict(row, at=[row["at"][0], rect[1] + rect[3] - 100])
    assert td.edge_y_from_hypr([hung], monitors, match) == pytest.approx(100.0)
    # fully below the edge: negative = the sit case, not an error
    low = dict(row, at=[row["at"][0], rect[1] + rect[3] + 40])
    assert td.edge_y_from_hypr([low], monitors, match) == pytest.approx(-40.0)
    assert td.edge_y_from_hypr(clients, monitors, lambda c: False) is None
    assert td.edge_y_from_hypr([], monitors, match) is None


# ── sit-on-window: edge candidates (docs/TOUCH.md round T2) ────────────────
#
# All numbers below are the owner's RECORDED layout (monitor HDMI-A-1 id 1:
# x=5120 y=0 2560x1440 scale 1.25 reserved [0,44,0,0] → usable logical rect
# (5120, 44, 2048, 1108), bottom 1152; her floating window at [6675, 227]).

OWN_MATCH = lambda c: str(c.get("initialClass") or c.get("class") or "") == "riko"
OWN_X, OWN_TOP = 6675, 227
HIPS_CSS_X = 210.0          # hips centre mid-window → screen x 6885
MON_EDGE = 925.0            # usable bottom 1152 - window top 227


def _rows(name):
    fx = pathlib.Path(__file__).parent / "fixtures"
    return (json.loads((fx / name).read_text()),
            json.loads((fx / "hypr_real_monitors.json").read_text()))


def _wins(cands):
    return [c for c in cands if c["kind"] == "window"]


def test_sit_edge_candidates_split_fixture():
    clients, monitors = _rows("hypr_real_clients_window_sit.json")
    cands = td.sit_edge_candidates(clients, monitors, OWN_MATCH,
                                   hips_x_css=HIPS_CSS_X)
    # vertical split: top half (logical top 44) and bottom half (600) both
    # span the hips column; edges are window CSS px = logical top - her top
    assert [(c["kind"], c["edge"]) for c in cands] == [
        ("window", -183.0), ("window", 373.0), ("monitor", MON_EDGE)]
    assert cands[-1]["kind"] == "monitor"       # monitor bottom always last
    # scale divided like edge_y_from_hypr (physical 1440 is NOT the bottom):
    assert cands[-1]["edge"] == td.edge_y_from_hypr(clients, monitors, OWN_MATCH)
    assert cands[1]["edge"] == 600 - OWN_TOP


def test_sit_edge_candidates_needs_hips_overlap():
    clients, monitors = _rows("hypr_real_clients_window_sit.json")
    # no hips centre posted → window candidates simply off, monitor stays
    assert td.sit_edge_candidates(clients, monitors, OWN_MATCH) == [
        {"kind": "monitor", "address": None, "edge": MON_EDGE}]
    # the bottom window spans x 5120..7168: the hips centre must sit >= 40 px
    # inside BOTH edges (screen x = own_x + css)
    for css, want_win in ((-1516.0, False), (-1515.0, True),
                          (453.0, True), (454.0, False)):
        c = td.sit_edge_candidates(clients, monitors, OWN_MATCH, hips_x_css=css)
        assert bool(_wins(c)) is want_win, css


def test_sit_edge_candidates_exclusion_rules():
    clients, monitors = _rows("hypr_real_clients_sit_over.json")
    cands = td.sit_edge_candidates(clients, monitors, OWN_MATCH,
                                   hips_x_css=HIPS_CSS_X)
    addrs = {c["address"] for c in _wins(cands)}
    # counted: floating terminal under her, low tiled window, PINNED window
    # (its workspace id 3 ≠ her monitor's active 9 — pinned wins)
    assert addrs == {"0x667700bb1111", "0x667700bb2222", "0x667700bb7777"}
    # excluded: fullscreen, other workspace, hidden, unmapped, HER OWN client
    assert "0x667700bb3333" not in addrs and "0x667700bb4444" not in addrs
    assert "0x667700bb5555" not in addrs and "0x667700bb6666" not in addrs
    assert not any(c["address"] == "0x5642c7cbeba0" for c in cands)
    assert cands[-1]["kind"] == "monitor"


def test_sit_edge_candidates_top_must_be_inside_usable_rect():
    clients, monitors = _rows("hypr_real_clients_window_sit.json")
    base = td.sit_edge_candidates(clients, monitors, OWN_MATCH,
                                  hips_x_css=HIPS_CSS_X)
    bottom = next(c for c in clients if c["address"] == "0x667700aa2222")
    for top, want in ((-10, False), (43, False), (44, True),
                      (1151, True), (1152, False), (2000, False)):
        c2 = [dict(c, at=[c["at"][0], top]) if c is bottom else c
              for c in clients]
        cands = td.sit_edge_candidates(c2, monitors, OWN_MATCH,
                                       hips_x_css=HIPS_CSS_X)
        assert any(c["address"] == bottom["address"] for c in cands) is want, top
    assert base  # sanity: fixture itself has it


def test_sit_edge_candidates_unknown_own_or_monitor():
    clients, monitors = _rows("hypr_real_clients_window_sit.json")
    assert td.sit_edge_candidates(clients, monitors, lambda c: False) == []
    assert td.sit_edge_candidates([], monitors, OWN_MATCH) == []
    assert td.sit_edge_candidates(clients, [], OWN_MATCH) == []
    assert td.sit_edge_candidates(["junk", 7], monitors, OWN_MATCH) == []


# ── sit-on-window: nearest-surface picker ─────────────────────────────────

def _cands(*specs):
    out = [{"kind": k, "address": a, "edge": float(e)} for k, e, a in specs]
    out.sort(key=lambda d: d["edge"])
    if not any(c["kind"] == "monitor" for c in out):
        out.append({"kind": "monitor", "address": None, "edge": MON_EDGE})
    return out


def _w(edge, addr="w1"):
    return ("window", edge, addr)


def _m(edge=MON_EDGE):
    return ("monitor", edge, None)


def _pick_edge(c, hips):
    p = td.pick_sit_edge(c, hips)
    assert p is not None
    return p["edge"]


def test_pick_sit_edge_nearest_surface_below_hips():
    c = _cands(_w(373), _w(723, "w2"), _m())
    assert _pick_edge(c, 380) == 373                    # right on it
    assert _pick_edge(c, 381) == 373                    # 1 px below: still it
    assert _pick_edge(c, 382) == 723                    # > sit_delta past: next
    assert _pick_edge(c, 40) == 373                     # nearest below, skip above
    assert _pick_edge(c, 900) == MON_EDGE               # monitor bottom last
    assert _pick_edge(c, 5000) == MON_EDGE              # below ALL -> last
    assert td.pick_sit_edge([], 100) is None
    assert td.pick_sit_edge(c, None) is None


# ── sit-on-window: state machine ──────────────────────────────────────────

def test_window_sit_sits_on_window_top_and_stands_on_lift():
    s = td.WindowSitWatcher()
    c = _cands(_w(373), _m())
    assert s.update(380, c) == ["sit:373"]
    assert s.sitting and s.support is not None
    assert s.support["kind"] == "window"
    assert s.update(381, c) == []                        # no spam
    assert s.update(334, c) == []                        # 373-40 boundary
    assert s.update(332, c) == ["stand"]                 # > stand_gap up
    assert not s.sitting and s.support is None


def test_window_sit_support_moved_republish_stands():
    s = td.WindowSitWatcher()
    c = _cands(_w(373), _m())
    assert s.update(375, c) == ["sit:373"]
    assert s.update(375, _cands(_w(376), _m())) == []    # < republish: hold
    assert s.update(375, _cands(_w(377), _m())) == ["stand"]   # >= 4: stand
    assert not s.sitting


def test_window_sit_slip_off_then_next_edge_below():
    s = td.WindowSitWatcher()
    c = _cands(_w(373, "a"), _w(723, "b"), _m())
    assert s.update(375, c) == ["sit:373"]
    assert s.update(433, c) == []                        # 60 px: still sat
    assert s.update(434, c) == ["stand"]                 # > 60 below: slipped
    assert s.support is None
    assert s.update(434, c) == []                        # next edge not reached
    assert s.update(716, c) == ["sit:723"]               # window b catches her
    assert s.support is not None and s.support["address"] == "b"
    assert s.update(784, c) == ["stand"]                 # slip off b too
    assert s.update(920, c) == ["sit:925"]               # monitor bottom lands
    assert s.support is not None and s.support["kind"] == "monitor"


def test_window_sit_slipped_edge_stays_gone_until_new_drag():
    s = td.WindowSitWatcher()
    c = _cands(_w(373, "a"), _w(723, "b"), _m())
    s.update(375, c)
    s.update(434, c)                                     # stand, a dropped
    assert s.update(375, c) == []                        # back over a: ignored
    s.reset_drag()                                       # let go + new drag
    assert s.update(375, c) == ["sit:373"]


# ── sit-on-window: live fix 2026-11-19 (docs/TOUCH.md "Live fix") ─────────
#
# Root cause: an edge only counted while the 4 Hz tick caught the hips
# within sit_delta (8 px) ABOVE it; a drag moves 40-200 px between two
# 250 ms samples, so the hips were caught past the edge and the window was
# never picked again. Fix: landing band [edge - sit_delta, edge +
# drop_through) + downward-crossing detection (previous sample above
# edge - sit_delta, current below the edge).

def test_window_sit_sits_on_fast_downward_crossing():
    # the owner's bug, watcher level: hips cross edge 373 between two ticks
    s = td.WindowSitWatcher()
    c = _cands(_w(373), _m())
    assert s.update(300, c) == []                  # above the edge: standing
    assert s.update(450, c) == ["sit:373"]         # 150 px past it: still sits
    assert s.sitting and s.support["address"] == "w1"
    assert s.update(650, c) == ["stand"]           # next tick > drop_through: slip


def test_pick_sit_edge_landing_band_below_edge():
    # hips inside the band below the edge (slow drift past it) -> candidate
    c = _cands(_w(373), _m())
    p = td.pick_sit_edge(c, 430, prev_hips_y=390)
    assert p is not None and p["edge"] == 373
    # band ends at edge + drop_through (60): 434 is past it, no crossing
    assert td.pick_sit_edge(c, 434, prev_hips_y=420) is None


def test_pick_sit_edge_downward_crossing_far_below_edge():
    # one tick carries the hips far past drop_through: still the edge she
    # crossed, nearest-surface only applies among real candidates
    c = _cands(_w(373), _m())
    p = td.pick_sit_edge(c, 600, prev_hips_y=350)
    assert p is not None and p["edge"] == 373
    p = td.pick_sit_edge(c, 900, prev_hips_y=300)
    assert p is not None and p["edge"] == 373
    # hips that land near the monitor edge sit on the monitor (nearest wins)
    p = td.pick_sit_edge(c, 920, prev_hips_y=300)
    assert p is not None and p["kind"] == "monitor"


def test_pick_sit_edge_never_on_upward_pass():
    # rising THROUGH the band must not pick the edge (docs/TOUCH.md live fix:
    # never sit on an upward pass)
    c = _cands(_w(373), _m())
    assert td.pick_sit_edge(c, 430, prev_hips_y=480) is None
    assert td.pick_sit_edge(c, 380, prev_hips_y=430) is None
    assert td.pick_sit_edge(c, 373, prev_hips_y=380) is None


REPLAY_SPEEDS = (40, 80, 120, 160, 200)   # px per 250 ms tick (4 Hz poll)


def _trace(start, end, step):
    v = float(start)
    while (v <= end) if step > 0 else (v >= end):
        yield v
        v += step


@pytest.mark.parametrize("speed", REPLAY_SPEEDS)
def test_drag_replay_downward_crossing_always_sits(speed):
    # realistic hips trace, samples 250 ms apart, dragged from well above
    # window edge 373 down past it: she MUST sit on the first tick at/below
    # the edge, at every speed, then slip off once below drop_through.
    s = td.WindowSitWatcher()
    c = _cands(_w(373), _m())
    cmds = [cmd for hips in _trace(60, 700, speed)
            for cmd in s.update(hips, c)]
    assert cmds == ["sit:373", "stand"]


@pytest.mark.parametrize("speed", REPLAY_SPEEDS)
def test_drag_replay_upward_pass_never_sits(speed):
    # same trace run backwards (dragged up from inside the window): she is
    # standing and must stay standing through the edge at every speed
    s = td.WindowSitWatcher()
    c = _cands(_w(373), _m())
    cmds = [cmd for hips in _trace(700, 60, -speed)
            for cmd in s.update(hips, c)]
    assert cmds == []


def test_window_sit_resits_same_window_after_stand():
    # stand by lifting > stand_gap, drag down again: the crossing re-sits
    s = td.WindowSitWatcher()
    c = _cands(_w(373), _m())
    assert s.update(380, c) == ["sit:373"]
    assert s.update(280, c) == ["stand"]
    assert s.update(450, c) == ["sit:373"]
    assert s.support["address"] == "w1"


def test_window_sit_resits_same_window_after_slip_and_release():
    # slip keeps the edge gone for the REST of that drag; a release (the
    # glue's reset_drag) + re-drag must bring it back (live fix: the rule
    # may not outlive the drag that slipped — any release = a new window)
    s = td.WindowSitWatcher()
    c = _cands(_w(373), _m())
    assert s.update(380, c) == ["sit:373"]
    assert s.update(650, c) == ["stand"]           # slipped, w1 dropped
    assert s.update(380, c) == []                  # still the same drag: gone
    s.reset_drag()                                 # release + re-drag
    assert s.update(300, c) == []                  # above the edge again
    assert s.update(450, c) == ["sit:373"]         # same window, again


def test_window_sit_monitor_support_keeps_today_rules():
    s = td.WindowSitWatcher()
    c = _cands(_m())
    assert s.update(920, c) == ["sit:925"]
    assert s.support is not None and s.support["kind"] == "monitor"
    assert s.update(920, _cands(_m(929))) == ["sit:929"]  # republish, as today
    assert s.update(2000, _cands(_m(929))) == []          # dragged below: NO
    assert s.update(2000, _cands(_m(929), _w(373, "a"))) == []  # drop-through
    assert s.update(888, _cands(_m(929))) == ["stand"]    # > stand_gap up


def test_window_sit_support_events_via_candidates():
    # close / move to another workspace / become fullscreen all mean the
    # support drops out of the candidate list — driven through the REAL
    # candidate pipeline on the sit_over fixture.
    clients, monitors = _rows("hypr_real_clients_sit_over.json")
    term = next(c for c in clients if c["address"] == "0x667700bb1111")

    def run(mutate):
        s = td.WindowSitWatcher()
        c0 = td.sit_edge_candidates(clients, monitors, OWN_MATCH,
                                    hips_x_css=HIPS_CSS_X)
        assert s.update(475, c0) == ["sit:473"]           # the terminal top
        cl2 = [dict(term, **mutate(term)) if c is term else c for c in clients]
        c1 = td.sit_edge_candidates(cl2, monitors, OWN_MATCH,
                                    hips_x_css=HIPS_CSS_X)
        assert s.update(475, c1) == ["stand"], mutate
        assert not s.sitting

    run(lambda t: {"mapped": False})                      # closed
    run(lambda t: {"hidden": True})                       # minimised
    run(lambda t: {"workspace": {"id": 4, "name": "4"}})  # another workspace
    run(lambda t: {"fullscreen": 1})                      # went fullscreen


def test_window_sit_hips_or_candidates_missing_is_no_verdict():
    s = td.WindowSitWatcher()
    assert s.update(None, _cands(_w(373), _m())) == []
    assert s.update(375, []) == []
    assert not s.sitting


# ── hips centre seam ──────────────────────────────────────────────────────

def test_hips_center_x_css_rect_forms_and_junk():
    assert td.hips_center_x_css({"parts": {"hips": [100, 300, 40, 20]}}) == 120.0
    assert td.hips_center_x_css(
        {"parts": {"hips": {"x": 100, "y": 300, "w": 40, "h": 20}}}) == 120.0
    for junk in (None, {}, {"parts": {}}, {"parts": {"hips": "nope"}},
                 {"parts": {"hips": [1, 2]}}, {"parts": {"hips": [1, 2, 0, 5]}},
                 {"parts": {"hips": [1, 2, 5, None]}}):
        assert td.hips_center_x_css(junk) is None


def test_hips_center_from_logged_bbox_seam():
    fx = pathlib.Path(__file__).parent / "fixtures"
    bbox = json.loads((fx / "touch_bbox_parts.json").read_text())
    hx, hy, hw, hh = bbox["parts"]["hips"]
    assert td.hips_center_x_css(bbox) == hx + hw / 2


# ── round HG1-A: hang state machine + pivot shift (docs/HANG.md) ──────────

def test_hang_transition_only_from_grabbed():
    a = td.PressArbiter()
    assert a.hang(0) == "none"                      # idle: never hangs
    a.press(10, 10, 0, inside_limb=True)
    assert a.motion(11, 10, 500) == "grab"          # held past the hold ms
    assert a.state == td.PressArbiter.GRABBED
    assert a.hang(30) == "hang"
    assert a.state == td.PressArbiter.HANGING
    assert a.hang(40) == "none"                     # already hanging
    assert a.motion(50, 12, 60) == "none"           # page owns the pointer
    assert a.release(70) == "hang-end"
    assert a.state == td.PressArbiter.IDLE


def test_hang_release_from_pending_is_a_tap_not_hang_end():
    a = td.PressArbiter()
    a.press(10, 10, 0, inside_limb=True)
    assert a.release(50) == "tap"                   # pending -> tap


def test_hang_shift_places_pivot_under_cursor():
    dx, dy = td.hang_shift([100, 200], [140, 120])
    assert (dx, dy) == (40, -80)
    dx, dy = td.hang_shift([100, 200], [140, 120], dpr=2.0)
    assert (dx, dy) == (80, -160)
    dx, dy = td.hang_shift([50, 50], [50, 50])
    assert (dx, dy) == (0, 0)
