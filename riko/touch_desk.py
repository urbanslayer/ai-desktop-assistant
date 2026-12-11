"""The desk side of touch (docs/TOUCH.md): press arbitration + sit-edge maths.

Pure Python — no Qt, no compositor, no clock. desktop.py owns the thin glue
that feeds real QEvents into PressArbiter and window/monitor numbers into
SitWatcher, and calls Qt's startSystemMove() when the arbiter says so. The
state machine here is unit-tested with synthetic event sequences.

Press arbitration (docs/TOUCH.md "Arbitration"):
    press on a limb rect OR a reaction zone (ZONE_PARTS: upper_chest /
    lower_waist) -> defer: the PAGE sees the press (we never consume
                             it); a move > MOVE_PX within HOLD_MS escalates
                             to a window drag (startSystemMove is legal while
                             the button is held), a still hold >= HOLD_MS
                             leaves the page holding a limb grab.
    press anywhere else   -> startSystemMove() at once (the old feel).
    Ctrl / roam strip / open input box / Shift keep their own rules — the
    glue only calls press() when none of them apply.
"""
from __future__ import annotations

import time

from riko.avatar_scale import monitor_rect_for

# ── arbitration timings (docs/TOUCH.md, exact) ──────────────────────
HOLD_MS = 250        # still this long over a limb -> the page grabs the limb
MOVE_PX = 6          # move further than this within HOLD_MS -> window drag

# limb rects the page sends in bbox.parts (docs/TOUCH.md); everything else
# on the window drags it, exactly like before touch existed.
# the contract spells them hand_l / arm_r / ...; accept *_left / *_right too
LIMB_PARTS = frozenset({"head", "hand_l", "hand_r", "arm_l", "arm_r",
                        "foot_l", "foot_r",
                        "hand_left", "hand_right", "arm_left", "arm_right",
                        "foot_left", "foot_right"})

# R3 (docs/TOUCH.md "R3 client notes"): the two torso-band reaction zones the
# page posts in bbox.parts (computeParts splits the torso rect into three
# stacked bands). They are INTERACTIVE — a press on one DEFERs instead of
# dragging the window — but deliberately NOT limbs: LIMB_PARTS / limb_at()
# stay grabbable-only for their other callers, and torso/hips stay out so the
# middle torso keeps its instant-drag feel.
ZONE_PARTS = frozenset({"upper_chest", "lower_waist"})

# ── sit-on-edge defaults (docs/TOUCH.md) ────────────────────────────
SIT_DELTA = 8        # hips within this many px of the screen edge -> sit
STAND_GAP = 40       # hips this far above the edge (while sitting) -> stand
REPUBLISH_PX = 4     # edge moved by at least this much -> re-emit sit:<y>
POLL_INTERVAL_S = 0.25   # 4 Hz while watching for a sit (never continuous)
POLL_WINDOW_S = 3.0      # ... and only for this long after a drag starts

# ── sit-on-window defaults (docs/TOUCH.md "Sit on top of a window", T2) ──
DROP_THROUGH_PX = 60         # hips dragged this far below a window's top
                             # edge while still dragging -> stand + slip off
SIT_WINDOW_POLL_S = 2.0      # slow read-only poll, ONLY while seated on a
                             # window (support closed/moved/etc -> stand)
SIT_WINDOW_MIN_OVERLAP = 40  # hips centre must sit this far inside the
                             # window's left/right edges to count

# actions (verbs) the arbiter returns
MOVE = "move"        # caller: startSystemMove() + consume the press
DEFER = "defer"      # caller: pass the press through; watch for move vs hold
PASS = "pass"        # caller: pass through, arbiter stays idle


def now_ms() -> float:
    return time.monotonic() * 1000.0


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _is_limb_part(part) -> bool:
    return str(part) in LIMB_PARTS


def _is_zone_part(part) -> bool:
    return str(part) in ZONE_PARTS


def _parts_rects(bbox, accept) -> list:
    """[(part, x, y, w, h)] for every bbox post `parts` entry `accept` keeps.
    A part may be [x,y,w,h] or {x,y,w,h}; junk entries are skipped, never
    raised."""
    out = []
    parts = (bbox or {}).get("parts")
    if not isinstance(parts, dict):
        return out
    for part, rect in parts.items():
        if not accept(part):
            continue
        if isinstance(rect, dict):
            raw = [rect.get(k) for k in ("x", "y", "w", "h")]
        elif isinstance(rect, (list, tuple)) and len(rect) == 4:
            raw = list(rect)
        else:
            continue
        vals = [v for v in raw if isinstance(v, (int, float)) and not isinstance(v, bool)]
        if len(vals) != 4 or vals[2] <= 0 or vals[3] <= 0:
            continue
        out.append((str(part), float(vals[0]), float(vals[1]),
                    float(vals[2]), float(vals[3])))
    return out


def limb_rects(bbox) -> list:
    """[(part, x, y, w, h)] from a bbox post's `parts` dict (limbs only)."""
    return _parts_rects(bbox, _is_limb_part)


def zone_rects(bbox) -> list:
    """[(part, x, y, w, h)] from a bbox post's `parts` dict — the reaction
    zones only (R3). Same rect shapes and junk rules as limb_rects."""
    return _parts_rects(bbox, _is_zone_part)


def limb_at(bbox, x, y):
    """The limb part whose rect contains (x, y) (page CSS px), else None."""
    for part, rx, ry, rw, rh in limb_rects(bbox):
        if rx <= x <= rx + rw and ry <= y <= ry + rh:
            return part
    return None


def zone_at(bbox, x, y):
    """The reaction zone whose rect contains (x, y) (page CSS px), else None
    (R3). Exact rect containment — no band slack: the page's computeParts
    bands share their edges at the rounded y1/y2 boundaries, so a press 1 px
    into the torso band belongs to the drag, not to a zone."""
    for part, rx, ry, rw, rh in zone_rects(bbox):
        if rx <= x <= rx + rw and ry <= y <= ry + rh:
            return part
    return None


def interactive_rects(bbox) -> list:
    """Every interactive island the page reported OUTSIDE her limb rects:
    `hit_extra` (one rect: the song ticker's play/pause button) plus
    `hit_extras` (a list of rects — since the bubble headroom work the speech
    bubble rides ABOVE her head, i.e. outside every body rect, so it must be
    an island of its own or a press on it becomes a window drag)."""
    out = []
    b = bbox or {}
    raw = [b.get("hit_extra")]
    extra = b.get("hit_extras")
    if isinstance(extra, (list, tuple)):
        raw.extend(extra)
    for r in raw:
        if (isinstance(r, (list, tuple)) and len(r) == 4
                and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                        for v in r)):
            out.append(tuple(float(v) for v in r))
    return out


def interactive_at(bbox, x, y) -> bool:
    """A press at (x, y) (page CSS px) belongs to the PAGE, not to a window
    drag: it is on a limb rect, on a reaction zone rect (R3: upper_chest /
    lower_waist — a zone press DEFERs like a limb press, but a move > MOVE_PX
    within HOLD_MS still escalates to a window drag, by design), or on one of
    the bbox post's extra islands (see interactive_rects: the song ticker's
    button, the speech bubble).
    The islands are tested GROWN by the same edge slack band_mask_rects gives
    them (R2 chunk 2: BAND_SIDE_PAD/BAND_ISLAND_TOP_PAD/BAND_BOTTOM_PAD), so
    a press in the slack ring around the bubble is interactive too — the
    mask and the press arbiter agree on where an island ends. Zone rects are
    tested EXACT (no slack): the torso bands share their edges, so slack
    would swallow the middle-torso drag band.
    Live bug 2026-11-12: the floating window's press arbitration consumed
    every off-limb press as a window move, so the ticker button never saw a
    click and /control/music-control was never POSTed.
    Live bug 2026-12 (R3): zone presses were consumed as window moves too —
    LIMB_PARTS never grew the zone parts, so interactive_at was always False
    over the chest/waist bands and she never reacted."""
    if limb_at(bbox, x, y) is not None:
        return True
    if zone_at(bbox, x, y) is not None:
        return True
    for ex, ey, ew, eh in interactive_rects(bbox):
        if (ew > 0 and eh > 0
                and ex - BAND_SIDE_PAD <= x <= ex + ew + BAND_SIDE_PAD
                and ey - BAND_ISLAND_TOP_PAD <= y <= ey + eh + BAND_BOTTOM_PAD):
            return True
    return False


# Extra slack (px) kept INTERACTIVE above the newest reported body/island
# top, so the normal window's band mask never clips her (or the bubble)
# during the <=100 ms between page bbox posts — a hop lifts her faster than
# the seam samples.
BAND_TOP_PAD = 16

# R2 chunk 2 (Wayland hover audit, docs/TOUCH.md): edge slack for the band
# mask. Hyprland switches the hand cursor at the wl_surface input-region
# edge; the main band rect is full-width and bottom-flush, so her sides and
# bottom are never mask edges — only its TOP tracks her silhouette (already
# padded by BAND_TOP_PAD). The slack therefore grows the `hit_extras` islands
# (bubble, ticker button) by 8 px on every side, top included, so the hover
# never clips at an island's edges during the ~10 Hz bbox rebuilds. Clamped
# to the window bounds.
BAND_SIDE_PAD = 8
BAND_BOTTOM_PAD = 8
BAND_ISLAND_TOP_PAD = 8


def band_mask_rects(bbox, headroom: int, w: int, h: int) -> list | None:
    """Input/paint rects for the NORMAL window's permanent bubble band
    (docs/TOUCH.md "Speech bubble headroom"): everything from the top of her
    live projected body/islands DOWN is interactive; the empty band above it
    passes clicks through to the windows behind. Returns a list of
    (x, y, w, h) rects, or None = no mask at all (whole window interactive):
    no band (headroom <= 0), no usable bbox yet, or a degenerate window.
    The island rects carry BAND_SIDE_PAD/BAND_ISLAND_TOP_PAD/BAND_BOTTOM_PAD
    edge slack (R2 chunk 2, clamped to the window bounds) so Hyprland's
    hand-cursor hover never clips at the islands' edges between bbox
    rebuilds; the main band rect needs none (full-width, bottom-flush, top
    already padded by BAND_TOP_PAD).

    The caller (desktop.py) ORs these into a QRegion on the Qt thread from
    the newest /control/bbox post; the roam strip does NOT use this — it
    shapes its own region through RoamController.apply_bbox().
    """
    hr = max(0, int(headroom))
    if hr <= 0 or w <= 0 or h <= 0 or not isinstance(bbox, dict) or not bbox:
        return None
    cands = []
    yv = _num(bbox.get("y"))
    if yv is not None:                  # body bbox top (page adds 16 px pad)
        cands.append(float(yv))
    parts = bbox.get("parts")
    if isinstance(parts, dict):        # raised hands / head ride above it
        for r in parts.values():
            if isinstance(r, (list, tuple)) and len(r) == 4:
                py = _num(r[1])
                if py is not None:
                    cands.append(float(py))
    if not cands:
        return None
    top = max(0.0, min(cands) - BAND_TOP_PAD)
    if top >= h:                        # everything slid below the window
        return None
    rects = [(0, int(top), int(w), int(h - int(top)))]
    islands = []
    for ex, ey, ew, eh in interactive_rects(bbox):
        # islands poking into the band above the main rect (the bubble):
        # clipped to the window, kept even when tiny (they are the point)
        x0, y0 = max(0.0, ex), max(0.0, ey)
        x1, y1 = min(float(w), ex + ew), min(float(h), ey + eh)
        if x1 > x0 and y1 > y0 and y0 < top:
            islands.append((int(x0), int(y0), int(x1 - x0), int(y1 - y0)))
    # R2 chunk 2: edge slack on the ISLAND rects only, clamped to the window
    # bounds (the main band rect is full-width and bottom-flush: its sides and
    # bottom are never mask edges, and its top already carries BAND_TOP_PAD —
    # see BAND_SIDE_PAD/BAND_ISLAND_TOP_PAD/BAND_BOTTOM_PAD).
    padded = []
    for x, y, rw, rh in islands:
        px0 = max(0, x - BAND_SIDE_PAD)
        px1 = min(w, x + rw + BAND_SIDE_PAD)
        py0 = max(0, y - BAND_ISLAND_TOP_PAD)
        py1 = min(h, y + rh + BAND_BOTTOM_PAD)
        padded.append((px0, py0, px1 - px0, py1 - py0))
    return rects + padded


class PressArbiter:
    """Click/hold/drag arbitration for one window (docs/TOUCH.md).

    The caller drives it from the Qt event filter and acts on the returned
    verbs; it never touches Qt or a clock of its own (all times come in as
    the `now` argument, ms). States: idle -> pending (limb press, undecided)
    -> moving | grabbed, always back to idle on release.
    """

    IDLE, PENDING, MOVING, GRABBED = "idle", "pending", "moving", "grabbed"
    HANGING = "hanging"   # round HG1-A: held + pulled away, window hangs her

    def __init__(self, hold_ms: float = HOLD_MS, move_px: float = MOVE_PX):
        self.hold_ms = float(hold_ms)
        self.move_px = float(move_px)
        self.state = self.IDLE
        self.part = None
        self._x = self._y = 0.0
        self._t0 = 0.0

    @property
    def pending(self) -> bool:
        return self.state == self.PENDING

    def hang(self, now) -> str:
        """Round HG1-A (docs/HANG.md): the page reported the pull-away hang
        start while a limb grab is live. GRABBED -> HANGING; the window now
        hangs from the held hand and follows the cursor. Returns 'hang' on
        the transition, 'none' otherwise (never fires from idle/pending)."""
        if self.state != self.GRABBED:
            return "none"
        self.state = self.HANGING
        return "hang"

    def press(self, x, y, now, *, inside_limb: bool) -> str:
        """A left press (Ctrl/Shift/strip/input-box already handled by the
        glue). MOVE = start the system move NOW and consume the event;
        DEFER = let the page have the press and watch for move vs hold;
        PASS = a stray press while pending (second button): page only."""
        if self.state == self.PENDING:
            return PASS          # already deciding: never hijack this press
        self._x, self._y, self._t0 = float(x), float(y), float(now)
        if inside_limb:
            self.state = self.PENDING
            return DEFER
        self.state = self.MOVING  # the old feel: instant window drag
        return MOVE

    def motion(self, x, y, now) -> str:
        """A pointer move while a press is in flight. MOVE = escalate to
        startSystemMove() (button still held — Qt allows it); GRAB = the
        hold crossed HOLD_MS, the page owns the limb now; NONE = keep
        deciding. Returns NONE in every non-pending state."""
        if self.state != self.PENDING:
            return "none"
        dt = float(now) - self._t0
        if dt >= self.hold_ms:
            self.state = self.GRABBED   # still (or slow) long enough: page's
            return "grab"
        if abs(float(x) - self._x) ** 2 + abs(float(y) - self._y) ** 2 > self.move_px ** 2:
            self.state = self.MOVING
            return MOVE
        return "none"

    def tick(self, now) -> str:
        """Timer callback (optional): decides a press with no motion after
        HOLD_MS. Same verdicts as motion()."""
        if self.state != self.PENDING:
            return "none"
        if float(now) - self._t0 >= self.hold_ms:
            self.state = self.GRABBED
            return "grab"
        return "none"

    def release(self, now) -> str:
        """The button came up. TAP = the page saw a whole press+release on a
        limb within the hold window (it POSTs /control/touch itself); NONE
        otherwise. Never consumes the release."""
        was = self.state
        self.state = self.IDLE
        if was == self.PENDING:
            return "tap"
        if was == self.HANGING:
            return "hang-end"   # round HG1-A: the page drops her back
        return "none"


def hang_shift(pivot_px, cursor_px, dpr: float = 1.0):
    """Round HG1-A (docs/HANG.md): the one-shot window shift at hang start,
    in PHYSICAL px. The pivot (the held hand's screen point) must end up
    under the cursor, so the window moves by (cursor - pivot) * dpr. Pure:
    the desktop applies it once via win.move(); the cursor's continued
    motion is carried by the system move started right after."""
    dx = (float(cursor_px[0]) - float(pivot_px[0])) * float(dpr or 1.0)
    dy = (float(cursor_px[1]) - float(pivot_px[1])) * float(dpr or 1.0)
    return dx, dy


def edge_y_css(monitor_bottom: float, window_top: float, dpr: float = 1.0) -> float:
    """The sit line in page CSS px: how far the window's TOP sits above the
    monitor's bottom edge, divided by devicePixelRatio when the numbers came
    from a physical-px source (hyprctl). A floating window may hang below
    the screen — then this is small, which is exactly the sitting case."""
    dpr = float(dpr) or 1.0
    return (float(monitor_bottom) - float(window_top)) / dpr


class SitWatcher:
    """Sit-on-edge state machine over repeated (hips_y, edge_y) samples
    (docs/TOUCH.md). Emits 'sit:<edge_y>' / 'stand' command strings; re-emits
    sit when the edge moved >= republish px. hips_y None = the page has not
    posted one yet — no verdict, no state change."""

    def __init__(self, sit_delta: float = SIT_DELTA, stand_gap: float = STAND_GAP,
                 republish: float = REPUBLISH_PX):
        self.sit_delta = float(sit_delta)
        self.stand_gap = float(stand_gap)
        self.republish = float(republish)
        self.sitting = False
        self.edge_y = None      # edge of the LAST emitted sit command

    def update(self, hips_y, edge_y):
        """-> None | 'sit:<int>' | 'stand'."""
        hips = _num(hips_y)
        edge = _num(edge_y)
        if hips is None or edge is None:
            return None
        if not self.sitting:
            if hips >= edge - self.sit_delta:
                self.sitting = True
                self.edge_y = edge
                return f"sit:{round(edge)}"
            return None
        if hips < edge - self.stand_gap:
            self.sitting = False
            self.edge_y = None
            return "stand"
        if self.edge_y is None or abs(edge - self.edge_y) >= self.republish:
            self.edge_y = edge
            return f"sit:{round(edge)}"
        return None


# ── hyprctl helpers (fixture-tested; NEVER run against the live session) ──
def monitor_from_hypr(monitors: list, window_at) -> dict | None:
    """{bottom, scale, name} for the monitor a hyprctl client position
    (window_at=[x,y]) lives on, from `hyprctl -j monitors` rows. Physical
    px: bottom = position.y + size.h; `scale` is the monitor scale so the
    caller can divide to CSS px. Same pick order as avatar_scale's
    monitor_rect_for: containing-rect first, largest overlap second."""
    try:
        wx, wy = float(window_at[0]), float(window_at[1])
    except (TypeError, ValueError, IndexError):
        return None
    cands = []
    for m in monitors or []:
        if not isinstance(m, dict) or m.get("disabled"):
            continue
        # both hyprctl shapes: nested position/size lists and flat x/y/w/h
        pos, size = m.get("position"), m.get("size")
        try:
            if isinstance(pos, (list, tuple)) and isinstance(size, (list, tuple)):
                x, y = float(pos[0]), float(pos[1])
                w, h = float(size[0]), float(size[1])
            else:
                x, y = float(m["x"]), float(m["y"])
                w, h = float(m["width"]), float(m["height"])
        except (KeyError, TypeError, ValueError, IndexError):
            continue
        try:
            scale = float(m.get("scale") or 1.0) or 1.0
        except (TypeError, ValueError):
            scale = 1.0
        cands.append((x, y, w, h, scale, str(m.get("name") or "")))
    if not cands:
        return None
    for x, y, w, h, scale, name in cands:
        if x <= wx < x + w and y <= wy < y + h:
            return {"bottom": y + h, "scale": scale, "name": name}
    best, best_area = None, 0.0
    for x, y, w, h, scale, name in cands:
        area = (max(0.0, min(wx, x + w) - max(wx, x)) *
                max(0.0, min(wy, y + h) - max(wy, y)))
        if area > best_area:
            best, best_area = {"bottom": y + h, "scale": scale, "name": name}, area
    return best


def edge_y_from_hypr(clients: list, monitors: list, match) -> float | None:
    """Sit line (window-CSS px, i.e. px of window height above the monitor's
    USABLE bottom) from `hyprctl -j clients` + `-j monitors` rows: find her
    floating client (match(client) true) and reuse avatar_scale's
    monitor_rect_for — the same logical-space pick the scroll-zoom uses
    (bars subtracted, scale divided). Hyprland happily keeps a floating
    window partly off-screen: a small edge_y IS the sitting case. None =
    not found / unknown monitor. Pure: rows come from a fixture, a fake
    runner, or desktop.py's live hyprctl — never from tests."""
    for c in clients or []:
        if not isinstance(c, dict) or not match(c):
            continue
        rect = monitor_rect_for(c, monitors or [])
        at = c.get("at")
        try:
            ay = float(at[1])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if rect is None:
            return None
        return float(rect[1] + rect[3] - ay)     # usable bottom - window top
    return None


# ── sit-on-window: candidates + state machine (docs/TOUCH.md round T2) ────
def hips_center_x_css(bbox) -> float | None:
    """Centre x (page CSS px) of the bbox post's `parts.hips` rect — the
    point a window's top edge must catch for her to sit on it. Rect may be
    [x,y,w,h] or {x,y,w,h}; junk -> None (window candidates are then simply
    off, the monitor bottom keeps working exactly as before)."""
    parts = (bbox or {}).get("parts")
    if not isinstance(parts, dict):
        return None
    rect = parts.get("hips")
    if isinstance(rect, dict):
        raw = [rect.get(k) for k in ("x", "y", "w", "h")]
    elif isinstance(rect, (list, tuple)) and len(rect) == 4:
        raw = list(rect)
    else:
        return None
    vals = [_num(v) for v in raw]
    if (any(v is None for v in vals) or vals[2] is None or vals[3] is None
            or vals[2] <= 0 or vals[3] <= 0):
        return None
    return vals[0] + vals[2] / 2.0


def _own_client_and_monitor(clients, monitors, match):
    """(own_row, usable_logical_rect, active_ws_id) for her client, or None.
    The rect is avatar_scale.monitor_rect_for — the same usable logical space
    client at/size live in (bars subtracted, monitor scale already divided
    out). active_ws_id is her monitor's activeWorkspace id, None when the
    monitor row itself is unknown (then only pinned windows can qualify)."""
    own = next((c for c in clients or []
                if isinstance(c, dict) and match(c)), None)
    if own is None:
        return None
    rect = monitor_rect_for(own, monitors or [])
    if rect is None:
        return None
    mid = own.get("monitor")
    ws_id = None
    if isinstance(mid, int) and not isinstance(mid, bool):
        for m in monitors or []:
            if isinstance(m, dict) and m.get("id") == mid:
                ws = m.get("activeWorkspace")
                ws_id = ws.get("id") if isinstance(ws, dict) else None
                break
    return own, rect, ws_id


def sit_edge_candidates(clients, monitors, match, hips_x_css=None,
                        min_overlap: float = SIT_WINDOW_MIN_OVERLAP) -> list:
    """Every sit line (window CSS px, exactly like edge_y_from_hypr: hyprctl
    LOGICAL px minus her window's top — the monitor scale is divided out by
    monitor_rect_for) from ONE hyprctl clients+monitors read, sorted top-down:

    * the top edge of every OTHER client that is mapped, not hidden, on her
      monitor's ACTIVE workspace (or pinned), not fullscreen (client or
      server-side), whose top lies inside her monitor's usable rect and
      whose span holds the hips centre `min_overlap` px inside BOTH its left
      and right edges (hips_x_css = `parts.hips` centre in page CSS px,
      shifted to screen px by her window's at[0]); and
    * the monitor's usable bottom (as today) — ALWAYS the last candidate,
      the fallback surface, so a picker never returns "nothing" while a
      monitor is known.

    A window fully behind her (maximised/tiled layout) still counts. Her own
    client is excluded by `match` itself, never by geometry. No candidates
    at all ([]): she or her monitor is unknown (strip mode, early startup).
    Geometry only — titles/classes are never read, only the match predicate
    the caller already holds."""
    picked = _own_client_and_monitor(clients, monitors, match)
    if picked is None:
        return []
    own, rect, ws_id = picked
    try:
        own_x, own_top = float(own["at"][0]), float(own["at"][1])
    except (TypeError, ValueError, IndexError, KeyError):
        return []
    rx, ry, rw, rh = (float(v) for v in rect)
    hx = _num(hips_x_css)
    screen_x = None if hx is None else own_x + hx
    try:
        ov = max(0.0, float(min_overlap))
    except (TypeError, ValueError):
        ov = SIT_WINDOW_MIN_OVERLAP
    out = []
    for c in clients or []:
        if not isinstance(c, dict) or match(c):
            continue
        if not c.get("mapped") or c.get("hidden"):
            continue
        if c.get("fullscreen") or c.get("fullscreenClient"):
            continue
        if not c.get("pinned"):
            ws = c.get("workspace")
            wsid = ws.get("id") if isinstance(ws, dict) else None
            if ws_id is None or wsid != ws_id:
                continue
        try:
            cx, ctop, cw = float(c["at"][0]), float(c["at"][1]), float(c["size"][0])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if cw <= 0 or not (ry <= ctop < ry + rh):
            continue
        if screen_x is None or screen_x < cx + ov or screen_x > cx + cw - ov:
            continue
        out.append({"kind": "window", "address": c.get("address"),
                    "edge": ctop - own_top})
    out.sort(key=lambda d: d["edge"])
    out.append({"kind": "monitor", "address": None, "edge": ry + rh - own_top})
    return out


def pick_sit_edge(candidates, hips_y, sit_delta: float = SIT_DELTA,
                  prev_hips_y=None, drop_through: float = DROP_THROUGH_PX):
    """The surface to sit on, among candidates sorted by sit_edge_candidates.

    Revised 2026-11-19 (docs/TOUCH.md 'Live fix'): a window edge is a sit
    candidate while her hips are inside its landing band
    [edge - sit_delta, edge + drop_through) while NOT moving up, or when
    the hips CROSSED the edge downward since the previous tick (previous
    hips above edge - sit_delta, current hips at/below the edge) — a 4 Hz
    tick can't be relied on to catch the hips inside an 8 px band, a drag
    moves 40-200 px between samples. An upward pass through the band never
    sits. Among candidates the edge NEAREST her hips wins (ties: the window
    over the monitor, then the higher edge). The monitor bottom keeps
    today's rule exactly: candidate whenever hips >= edge - sit_delta.

    prev_hips_y None (no previous sample yet — first tick ever): today's
    rule unchanged (first edge at/below hips - sit_delta, fallback last).
    Hips below every edge -> the last candidate (monitor bottom), matching
    'dragged off the bottom still sits'. None only when nothing qualifies
    while there is history."""
    hips = _num(hips_y)
    if hips is None or not candidates:
        return None
    delta = _num(sit_delta)
    delta = float(delta) if delta is not None else float(SIT_DELTA)
    prev = _num(prev_hips_y)
    if prev is None:
        for c in candidates:                       # legacy no-history path
            if c["edge"] >= hips - delta:
                return c
        return candidates[-1]
    drop = _num(drop_through)
    drop = float(drop) if drop is not None else float(DROP_THROUGH_PX)
    best = None                                    # (key, candidate)
    for c in candidates:
        edge = c["edge"]
        if c["kind"] != "window":
            ok = hips >= edge - delta              # monitor bottom, as today
        else:
            in_band = (edge - delta <= hips < edge + drop
                       and hips >= prev)           # landed / drifting down
            crossed = prev < edge - delta and hips >= edge
            ok = in_band or crossed
        if not ok:
            continue
        key = (abs(hips - edge), 1 if c["kind"] == "monitor" else 0, edge)
        if best is None or key < best[0]:
            best = (key, c)
    return best[1] if best else None


class WindowSitWatcher:
    """Sit state machine whose edge may now be ANY surface (docs/TOUCH.md
    round T2). Wraps SitWatcher, whose semantics are unchanged: sit when the
    picked edge comes within sit_delta of the hips, stand above stand_gap,
    re-emit when a MONITOR edge moves >= republish. On top:

    * window support + hips > edge + drop_through (only reachable while
      dragging — the glue only samples inside the drag window) -> 'stand',
      that window's edge is dropped for this drag (reset_drag() when a new
      one starts) and the next surface below applies;
    * window support that closed / hid / moved to another workspace / became
      fullscreen / moved its top >= republish (i.e. vanished from the
      candidates or shows a far edge) -> 'stand'; checked on EVERY update,
      which is also what the glue's slow `sit_window_poll_s` poll feeds.

    update() returns a LIST of page commands (0..2: a slip is 'stand' then
    maybe 'sit:<next>' once the hips reach the next surface). `support` is
    the candidate she sits on — the glue keeps its slow poll running only
    while that is a window. hips None / no candidates: no verdict, no state
    change (same rule as SitWatcher)."""

    def __init__(self, sit_delta: float = SIT_DELTA, stand_gap: float = STAND_GAP,
                 republish: float = REPUBLISH_PX, drop_through: float = DROP_THROUGH_PX):
        self.w = SitWatcher(sit_delta=sit_delta, stand_gap=stand_gap,
                            republish=republish)
        self.drop_through = float(drop_through)
        self.support = None      # candidate dict she is sitting on
        self._dropped = set()    # window edges slipped through this drag
        self._prev_hips = None   # previous hips sample (crossing detection)

    @property
    def sitting(self) -> bool:
        return self.w.sitting

    def reset_drag(self):
        """A NEW drag window: edges slipped through in the last one are back
        on the table (a continuous drag keeps re-arming and must NOT reset —
        the slipped edge stays gone until she lets go)."""
        self._dropped.clear()

    def _stand(self):
        self.w.sitting = False
        self.w.edge_y = None
        self.support = None

    def update(self, hips_y, candidates) -> list:
        hips = _num(hips_y)
        if hips is None or not candidates:
            return []
        prev = self._prev_hips
        self._prev_hips = hips
        cmds = []
        if self.w.sitting and self.support is not None:
            if self.support["kind"] != "window":
                # monitor bottom: exactly today's behaviour (republish on
                # >= republish moves, stand on lift, no drop-through)
                mon = next((c for c in candidates if c["kind"] == "monitor"), None)
                if mon is None:
                    return []
                self.support = mon
                cmd = self.w.update(hips, mon["edge"])
                if cmd == "stand":
                    self.support = None
                return [cmd] if cmd else []
            sup = next((c for c in candidates if c["kind"] == "window"
                        and c["address"] == self.support["address"]), None)
            if (sup is None
                    or abs(sup["edge"] - self.support["edge"]) >= self.w.republish):
                self._stand()          # closed / hidden / other workspace /
                return ["stand"]       # fullscreen / top moved >= republish
            if hips > self.support["edge"] + self.drop_through:
                self._dropped.add(self.support["address"])
                self._stand()
                cmds.append("stand")   # slipped: next surface below applies
            else:
                cmd = self.w.update(hips, self.support["edge"])
                if cmd == "stand":
                    self.support = None
                return [cmd] if cmd else []
        pool = [c for c in candidates
                if not (c["kind"] == "window" and c["address"] in self._dropped)]
        pick = pick_sit_edge(pool, hips, self.w.sit_delta,
                             prev_hips_y=prev, drop_through=self.drop_through)
        if pick is None:
            return cmds
        cmd = self.w.update(hips, pick["edge"])
        if cmd:
            self.support = pick
            cmds.append(cmd)
        return cmds
