"""Persona-switch avatar scale (owner bug 2026-11-13, Hyprland path).

Owner sequence: zoom one persona (scroll over her), switch persona, switch
back. Three faults made it mis-scale:

 1. the 2026-11-13 bubble-band merge lowered the monitor-fit ceiling by
    headroom/base_h (~0.24 on the owner's 1440p@1.25 monitor: 1.57 -> 1.335).
    A persona whose SAVED scale predates the band sits above the new ceiling:
    the window apply clamps DOWN, but the desktop persisted the REQUESTED
    scale and the page kept rendering the model at it -> "model right,
    window smaller (cropped), and I cannot zoom back in" forever, re-posted
    on every persona switch.
 2. the fit at the end of a scroll gesture lands 400 ms after the last wheel
    event; a persona switch inside that window made it save the OLD persona's
    zoom under the NEW persona's id (cross-contamination).
 3. nothing re-targeted desktop-side per-persona state (scale_state["cur"])
    on a switch.

The fix lives in riko/avatar_scale.PersonaScaleDesk: the persona-aware
applier for /control/avatar-scale. Tests drive it with a fake hyprctl (same
pattern as tests/test_bubble_band.py) — no compositor, no window.
"""
import json

import pytest

from riko import appstate, avatar_scale as asc

BASE_W, BASE_H = 420, 680
HR = 160
MON = (0, 0, 1920, 1080)
# feet anchored at the monitor bottom: the honest fit ceiling WITH the band
CAP = (1080 - 2 * asc.MONITOR_MARGIN - HR) / BASE_H          # ~1.294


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
        import re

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


class Holder:
    """Stand-in for hub_client.active_persona(): the desk reads the ACTIVE
    persona id at POST time, so flipping .pid is the persona switch."""

    def __init__(self, pid="a"):
        self.pid = pid

    def __call__(self):
        return self.pid


def make_desk(tmp_path, monkeypatch, scale_a=None, at=None, size=None):
    monkeypatch.setenv("RIKO_APP_STATE_DIR", str(tmp_path))
    if scale_a is not None:
        assert appstate.save_scale("a", scale_a)
    bottom = 1080
    fake = FakeHypr(at or [1460, bottom - BASE_H - HR],
                    size or [BASE_W, BASE_H + HR])
    sizer = asc.HyprlandSizer(BASE_W, BASE_H, "riko", runner=fake,
                              style="lua", headroom=HR)
    holder = Holder()
    desk = asc.PersonaScaleDesk(sizer, holder)
    return desk, holder, fake


# ── 1: a saved scale above the (band-lowered) ceiling must self-heal ──

def test_saved_scale_above_cap_self_heals_to_applied(tmp_path, monkeypatch):
    # pre-band avatar_scale.json: 1.5 was reachable when the cap was 1.57;
    # with the 160 px band the monitor only shows CAP. Persisted value,
    # page-visible window scale and scale_state must ALL end at the APPLIED
    # scale — persisting 1.5 re-breaks every later persona switch.
    desk, _, _ = make_desk(tmp_path, monkeypatch, scale_a=1.5)
    res = desk.apply(1.5, 1.5, False)          # page load / switch re-post
    assert res["ok"]
    assert abs(res["window"] - CAP) < 1e-6     # window clamped to the ceiling
    assert appstate.load_scale("a") == pytest.approx(CAP)
    assert desk.cur == pytest.approx(CAP)


def test_clamped_apply_persists_no_band_and_no_request(tmp_path, monkeypatch):
    # the file must hold a scale, never pixels: h == body(scale) + ONE band
    desk, _, _ = make_desk(tmp_path, monkeypatch, scale_a=1.5)
    res = desk.apply(1.5, 1.5, False)
    s = appstate.load_scale("a")
    body = asc.body_height(BASE_H, s)
    blob = json.loads((tmp_path / "avatar_scale.json").read_text())
    assert blob["a"] == pytest.approx(s)
    assert res["max"] == pytest.approx(CAP)


# ── 2: a fit that lands after the switch must not contaminate ─────────

def test_fit_after_switch_saves_under_gesture_owner(tmp_path, monkeypatch):
    # scroll A, switch to B inside the 400 ms idle window: the end-of-
    # gesture fit lands with B active but A's numbers — it belongs to A.
    desk, holder, _ = make_desk(tmp_path, monkeypatch)
    r1 = desk.apply(1.2, 1.2 * 1.6, True)      # gesture grow while A active
    assert r1["ok"]
    holder.pid = "b"                           # persona switch
    r2 = desk.apply(1.2, 1.2, False)           # the late fit
    assert r2["ok"]
    assert appstate.load_scale("a") == pytest.approx(1.2)
    assert appstate.load_scale("b") is None    # B keeps its own (unset) size
    assert desk.cur == pytest.approx(1.2)


def test_non_gesture_post_after_fit_saves_active_persona(tmp_path, monkeypatch):
    # after a fit consumed the gesture owner, the switch's own re-post
    # (non-gesture) must save the NEW active persona, not the old one
    desk, holder, _ = make_desk(tmp_path, monkeypatch)
    desk.apply(1.2, 1.2, True)
    holder.pid = "b"
    desk.apply(1.2, 1.2, False)                # late fit -> A
    desk.apply(1.0, 1.0, False)                # B's switch sync
    assert appstate.load_scale("a") == pytest.approx(1.2)
    assert appstate.load_scale("b") == pytest.approx(1.0)


def test_gesture_owner_restamps_on_new_gesture(tmp_path, monkeypatch):
    # B's own scroll gesture re-stamps the owner to B
    desk, holder, _ = make_desk(tmp_path, monkeypatch)
    desk.apply(1.1, 1.1, True)                 # A gesture
    holder.pid = "b"
    desk.apply(1.2, 1.2, False)                # A's fit
    desk.apply(1.25, 1.25 * 1.6, True)         # B gesture
    r = desk.apply(1.25, 1.25, False)          # B fit
    assert r["ok"]
    assert appstate.load_scale("a") == pytest.approx(1.2)
    assert appstate.load_scale("b") == pytest.approx(1.25)


# ── 3: the owner's full sequence ───────────────────────────────────────

def test_owner_sequence_zoom_switch_zoom_switch_back(tmp_path, monkeypatch):
    desk, holder, fake = make_desk(tmp_path, monkeypatch)
    bottom = 1080

    def zoom(pid_scale):                       # one wheel gesture + fit
        desk.apply(pid_scale, pid_scale * 1.6, True)
        return desk.apply(pid_scale, pid_scale, False)

    # zoom persona A to 1.25, let the gesture fit land
    r = zoom(1.25)
    assert r["ok"] and appstate.load_scale("a") == pytest.approx(1.25)
    assert r["geometry"][3] == asc.window_height(BASE_H, 1.25, HR)
    assert r["geometry"][1] + r["geometry"][3] == bottom

    # switch to B (saved 1.0): B's re-post sizes the window for B exactly
    holder.pid = "b"
    rb = desk.apply(1.0, 1.0, False)
    assert rb["ok"]
    x, y, w, h = rb["geometry"]
    assert (w, h) == (BASE_W, BASE_H + HR)     # one band, not zero, not two
    assert y + h == bottom                     # feet anchored
    assert appstate.load_scale("a") == pytest.approx(1.25)
    assert appstate.load_scale("b") == pytest.approx(1.0)

    # zoom B a bit, switch BACK to A: each persona lands on ITS saved zoom
    zoom(1.1)
    assert appstate.load_scale("b") == pytest.approx(1.1)
    holder.pid = "a"
    ra = desk.apply(1.25, 1.25, False)         # A's saved scale re-posted
    assert ra["ok"]
    x, y, w, h = ra["geometry"]
    assert (w, h) == (round(BASE_W * 1.25), asc.window_height(BASE_H, 1.25, HR))
    assert y + h == bottom
    assert appstate.load_scale("a") == pytest.approx(1.25)
    assert appstate.load_scale("b") == pytest.approx(1.1)
    assert desk.cur == pytest.approx(1.25)

    # full zoom range still works at A: down and back up to just under cap
    r = zoom(0.5)
    assert r["ok"] and r["geometry"][3] == asc.window_height(BASE_H, 0.5, HR)
    r = zoom(1.28)
    assert r["ok"] and r["geometry"][3] == asc.window_height(BASE_H, 1.28, HR)
    assert appstate.load_scale("a") == pytest.approx(1.28)
    # past the monitor ceiling: applied AND saved clamp to it, not beyond
    r = desk.apply(1.5, 1.5, False)
    assert r["ok"] and abs(r["window"] - CAP) < 1e-6
    assert appstate.load_scale("a") == pytest.approx(CAP)


# ── 4: desktop-side per-persona retarget on switch ────────────────────

def test_note_persona_retargets_cur(tmp_path, monkeypatch):
    desk, _, _ = make_desk(tmp_path, monkeypatch, scale_a=1.2)
    desk.apply(1.2, 1.2, False)
    assert desk.cur == pytest.approx(1.2)
    desk.note_persona("b")                     # unset -> the plain default
    assert desk.cur == pytest.approx(asc.SCALE_DEFAULT)
    assert appstate.save_scale("b", 1.35)
    desk.note_persona("b")
    assert desk.cur == pytest.approx(1.35)
    # a pending gesture owner survives the note (the late fit belongs to A)
    desk.note_persona("a")
    assert desk.cur == pytest.approx(1.2)


def test_failed_apply_saves_nothing(tmp_path, monkeypatch):
    desk, holder, fake = make_desk(tmp_path, monkeypatch)
    fake.dispatches.append(["hyprctl", "--batch", "x"])   # keep index sane
    # force a dispatch failure: FakeHypr replies 'bad dispatch' when asked
    class Bad(FakeHypr):
        def _fail(self, part):
            pass
    fake2 = FakeHypr([1460, 1080 - BASE_H - HR], [BASE_W, BASE_H + HR])
    orig = fake2.__call__

    def flaky(argv, timeout=None, **kw):
        r = orig(argv, timeout=timeout, **kw)
        if list(argv)[:2] == ["hyprctl", "--batch"]:
            r.stdout = "\n\n\n".join(["bad dispatch"] * 2)
        return r
    sizer = asc.HyprlandSizer(BASE_W, BASE_H, "riko", runner=flaky,
                              style="lua", headroom=HR)
    desk = asc.PersonaScaleDesk(sizer, holder)
    r = desk.apply(1.3, 1.3, False)
    assert not r["ok"]
    assert appstate.load_scale("a") is None    # nothing persisted


# ── 5: the page-side contract the switch-back shrink fix relies on ─────
# (owner bug 2026-11-14, second layer: the page RELOADED on every persona
# switch — unguarded vrm.dispose() — and re-derived its base window by
# dividing the CURRENT (previous persona's) window by the new saved scale,
# rendering Jahoda at 509/680 = 0.749 px height after switching back).

def test_settings_serve_the_desk_base_not_just_a_scale(tmp_path, monkeypatch):
    # /settings must hand the page width/height (the desktop's config base,
    # its window at scale 1.0) so baseW/baseH never divide the CURRENT
    # window; viewer passes the whole desktop: section through untouched.
    from riko import viewer
    settings = viewer._desktop_settings({"desktop": {
        "width": BASE_W, "height": BASE_H, "avatar_scale": 1.0,
        "bubble_headroom": HR, "shortcuts": {}}})
    assert settings["width"] == BASE_W
    assert settings["height"] == BASE_H      # BODY base, band added on top
    assert settings["bubble_headroom"] == HR


def test_reload_roundtrip_window_sequence(tmp_path, monkeypatch):
    # what the reloaded page re-posts after each switch, desk side: the
    # window must always end at base x SAVED scale + ONE band, anchored at
    # the bottom — even through A -> reload -> B -> reload -> A round-trips.
    desk, holder, _ = make_desk(tmp_path, monkeypatch, scale_a=1.2)
    appstate.save_scale("b", 1.0)
    bottom = 1080
    desk.apply(1.2, 1.2, False)                  # fresh start on A
    holder.pid = "b"                          # switch: page reloads, re-posts
    rb = desk.apply(1.0, 1.0, False)
    assert rb["geometry"][1] + rb["geometry"][3] == bottom
    holder.pid = "a"                          # switch back, reload, re-post
    ra = desk.apply(1.2, 1.2, False)
    x, y, w, h = ra["geometry"]
    assert (w, h) == (round(BASE_W * 1.2), asc.window_height(BASE_H, 1.2, HR))
    assert y + h == bottom                    # feet anchored, one band
    assert appstate.load_scale("a") == pytest.approx(1.2)
