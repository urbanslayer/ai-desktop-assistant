// Touch: press classification, body-part hit-testing and the
// pat/poke/tickle recogniser. Pure module (no three.js, no DOM): the page
// feeds it raw pointer facts and acts on the returned events, so every rule
// here is unit-testable under `node --test` (see touch.test.js). Contract:
// docs/TOUCH.md.
//
// Press arbitration (docs/TOUCH.md §4):
//   - press moves > MOVE_SLOP px within HOLD_MS  -> 'window-drag' (the
//     desktop drags her window; the page never grabs; a later stroke of the
//     same press can still be recognised as pat/tickle);
//   - press held still >= HOLD_MS on a grabbable part -> 'grab-start'
//     (Ctrl+press grabs immediately, no hold needed);
//   - press held still >= HOLD_MS on torso/hips -> 'hold' (nothing special;
//     a later move drags the window);
//   - quick press (< HOLD_MS, barely moved) -> 'tap' for the recogniser.
//
// Recogniser:
//   pat    = a SINGLE tap on the head (HG1-B: one click is a headpat — the
//            old "2+ taps within TAP_GAP_MS" chain is gone), or a
//            back-and-forth stroke whose dominant part is the head; every
//            head tap re-triggers the visual reaction, and /control/touch
//            stays debounced by TouchPostGate (same part+kind <= 1 per
//            1.5 s) so the hub is never spammed;
//   poke   = a single quick tap on the body/arm (never the head);
//   tickle = rapid (<= RAPID_MS) back-and-forth on the torso/hips.
// A head still-hold >= HOLD_MS is still a head GRAB (PressTracker, unchanged).
// A stroke is a press that reverses direction >= 2 times (each leg >=
// REVERSAL_MIN_PX) while staying on her; the part visited most wins.
//
// Parts come from the same `parts` map the bbox POST carries (see index.html):
// {head, hand_l, hand_r, arm_l, arm_r, foot_l, foot_r, torso, hips} ->
// [x, y, w, h] window CSS px. Missing/absent rects are simply not hittable.

export const HOLD_MS = 250;          // still-hold that turns into a grab
export const MOVE_SLOP = 6;          // px of travel that keeps a press a window drag
export const TAP_MAX_MS = HOLD_MS;   // a press shorter than this is a tap candidate
export const STROKE_MAX_MS = 1600;   // a back-and-forth slower than this is nothing
export const RAPID_MS = 850;         // at/under this a stroke reads as "rapid" (tickle on torso)
export const REVERSAL_MIN_PX = 12;   // travel a direction leg needs to count
export const HOLD_GRACE_MS = 40;     // jitter allowance when testing "still"

// Small parts first: a tap over her hand must hit 'hand_l', not the arm or
// torso rect drawn underneath it. The three torso bands (TZ1) are disjoint;
// `lower_waist` sits AHEAD of the padded `hips` rect so a hover over the
// waist band reads 'lower_waist' (the zone cursor) instead of being shadowed
// by 'hips' (the drag cursor). `torso` stays last of the three bands.
export const PART_PRIORITY = [
  'hand_l', 'hand_r', 'foot_l', 'foot_r',
  'arm_l', 'arm_r', 'head',
  'upper_chest', 'lower_waist', 'hips', 'torso',
];

// Hover-cursor words for the touch zones (docs/TOUCH.md round TZ1 chunk 4):
// constants, never inline strings at the call sites.
export const CURSOR_HAND = 'pointer';   // head / upper_chest / lower_waist
export const CURSOR_DRAG = 'move';      // middle torso / hips
export const CURSOR_GRAB = 'grabbing';  // during a limb/torso drag

// TZ2 band boundaries as fractions of the torso capsule axis (t=0 at the
// HIP end, t=1 at the CHEST end): 0.3/0.7 puts `lower_waist` at the groin
// and `upper_chest` at the bust (TZ1 used the implicit 1/3 and 2/3).
export const UPPER_CHEST_START = 0.7;  // was 2/3
export const LOWER_WAIST_END = 0.3;    // was 1/3

/**
 * Which torso band an axial position falls in (docs/TOUCH.md TZ1/TZ2): t is
 * the position along the torso capsule from the HIP end (t=0) to the CHEST
 * end (t=1). t < LOWER_WAIST_END (0.3) -> 'lower_waist' (groin), t >
 * UPPER_CHEST_START (0.7) -> 'upper_chest' (bust), else 'torso'.
 * Out-of-range t is clamped. Pure.
 */
export function torsoBandAt(t) {
  const x = Number.isNaN(t) ? 0 : Math.min(1, Math.max(0, t));
  if (x < LOWER_WAIST_END) return 'lower_waist';
  if (x > UPPER_CHEST_START) return 'upper_chest';
  return 'torso';
}

/**
 * Which cursor word the page shows for a pointer over her (docs/TOUCH.md
 * TZ1 item 3): a drag in progress always shows CURSOR_GRAB; over head /
 * upper_chest / lower_waist the hand cursor invites a grab; over the
 * middle torso / hips (the drag band) it shows move; anything else —
 * null part, off-body — resets to '' (browser default). Pure.
 */
export function hoverCursorFor(part, grabbing) {
  if (grabbing) return CURSOR_GRAB;
  if (part === 'head' || part === 'upper_chest' || part === 'lower_waist') return CURSOR_HAND;
  if (part === 'torso' || part === 'hips') return CURSOR_DRAG;
  return '';
}

// Parts a still-hold grabs (docs/TOUCH.md: hand, forearm, foot, head).
export const GRABBABLE = new Set([
  'head', 'hand_l', 'hand_r', 'arm_l', 'arm_r', 'foot_l', 'foot_r',
]);

/** Which body-part rect contains (x, y)? Small parts win. null = empty space. */
export function hitTest(parts, x, y) {
  if (!parts) return null;
  for (const name of PART_PRIORITY) {
    const r = parts[name];
    if (!Array.isArray(r) || r.length < 4) continue;
    const [rx, ry, rw, rh] = r;
    if (!(rw > 0) || !(rh > 0)) continue;
    if (x >= rx && x <= rx + rw && y >= ry && y <= ry + rh) return name;
  }
  return null;
}

// ── TZ1 touch zones: pure reaction/pick resolution helpers ───────────────
// The page feeds these raw seam facts; every rule is unit-testable here.

/** The two torso bands that carry a /control/touch zone reaction (TZ1). */
export const ZONE_PARTS = new Set(['upper_chest', 'lower_waist']);

/** Is this part id a reaction zone? Pure. */
export function isZonePart(part) { return ZONE_PARTS.has(part); }

/**
 * The zone reaction config for a part (docs/TOUCH.md TZ1 + R2):
 * zonesCfg[part] = {enabled, expression, animation, prompt, speak,
 * hub_event, cooldown_ms}. Inert values ('', 'None', 'NONE', 'off',
 * 'false', 'null', false, null, missing) all normalise to null; real
 * strings keep their ORIGINAL casing (the hub decides case-sensitivity).
 * `speak` is a bool: true, or the strings 'true'/'on'/'yes'
 * (case-insensitive). R3: speak no longer gates the /control/touch post —
 * an ENABLED zone always posts, carrying speak (see zonePostExtras); the
 * hub decides whether she answers (its Settings → Touch zone reply
 * verbatim line, or speak:true). `enabled` is the master switch: true when absent
 * (zones ship enabled-but-inert), false only for false/'false'/'off'/'no'
 * or the inert spellings. `hub_event` normalises like expression.
 * `cooldown_ms` is the per-zone hub debounce in ms: 2000 when absent or
 * invalid (non-numeric, negative, non-finite). Non-zone parts -> null.
 * `kind` ('poke'/'pat'/'tickle') is kept for call-site symmetry; the
 * config is kind-independent today. Pure.
 */
export function zoneReaction(zonesCfg, part, kind) {
  if (!isZonePart(part)) return null;
  const z = zonesCfg?.[part] || {};
  const normStr = (v) => {
    if (v == null || v === false) return null;
    const s = String(v).trim();
    const low = s.toLowerCase();
    if (!low || low === 'none' || low === 'off' || low === 'false' || low === 'null') return null;
    return s;                      // preserve original casing
  };
  const speakRaw = z.speak;
  const speak = speakRaw === true
    || ['true', 'on', 'yes'].includes(String(speakRaw ?? '').trim().toLowerCase());
  // enabled: absent -> true (ship enabled-but-inert); explicit false, 0 or
  // an inert/falsey spelling -> false; anything else -> true.
  const enabledRaw = z.enabled;
  const enabled = enabledRaw === undefined || enabledRaw === null
    ? true
    : enabledRaw === false
      ? false
      : typeof enabledRaw === 'number'
        ? enabledRaw !== 0
        : !['false', 'off', 'no', 'none', 'null', ''].includes(
            String(enabledRaw).trim().toLowerCase());
  const cdRaw = z.cooldown_ms == null || String(z.cooldown_ms).trim() === ''
    ? NaN : Number(z.cooldown_ms);
  const cooldown_ms = Number.isFinite(cdRaw) && cdRaw >= 0 ? cdRaw : 2000;
  return {
    enabled,
    expression: normStr(z.expression),
    animation: normStr(z.animation),
    prompt: normStr(z.prompt),
    speak,
    hub_event: normStr(z.hub_event),
    cooldown_ms,
  };
}

/**
 * Per-zone hub_event debounce (docs/TOUCH.md R2): true when the zone's
 * hub_event may fire NOW — and stamps `now` into lastMap[part]; false
 * while `now - lastMap[part] < cooldownMs`. lastMap is a plain object the
 * page owns (one entry per zone part, e.g. `_zoneHubLast`). An invalid
 * cooldownMs (non-numeric, negative, non-finite) falls back to the
 * zoneReaction default of 2000 ms. Pure apart from the map write.
 * R2 review fix: the stamp is consumed at CHECK time, so a post that
 * never goes out (touchMode 'off' or the _touchGate debounce eating it
 * in postTouch) would burn the zone's cooldown for nothing. The caller
 * (index.html pointerup) therefore captures the previous stamp and calls
 * zoneHubRestore() when postTouch returns false — the stamp only stands
 * when the post actually went out.
 */
export function zoneHubDue(lastMap, part, now, cooldownMs) {
  const cd = Number.isFinite(cooldownMs) && cooldownMs >= 0 ? cooldownMs : 2000;
  const last = lastMap[part];
  if (last != null && now - last < cd) return false;
  lastMap[part] = now;
  return true;
}

/**
 * Undo a zoneHubDue stamp whose post never went out (docs/TOUCH.md R2
 * review fix): restore `prev` — the value captured before the due check —
 * or delete the entry when there was none. Pure map write; the caller
 * pairs it with `postTouch(...) === false`.
 */
export function zoneHubRestore(lastMap, part, prev) {
  if (prev == null) delete lastMap[part];
  else lastMap[part] = prev;
}

/**
 * R3 post rule (docs/TOUCH.md "R3 client notes"): the extra /control/touch
 * payload for a recognised press — or null when the press must NOT post.
 * - Non-zone parts (zr null): post unconditionally as today (TZ1) — only
 *   strokes carry the reversal count; no speak key ever rides them.
 * - An ENABLED zone ALWAYS posts, carrying speak (the zone's bool) so the
 *   desktop forwards it and the hub decides whether she answers (its
 *   Settings → Touch zone reply verbatim line, or speak:true). hub_event
 *   folds in only when the per-zone cooldown is due (hubDue — the caller
 *   gates it on zr.hub_event too).
 * - A DISABLED zone never posts -> null (the caller skips postTouch, so
 *   the zoneHubDue stamp it already took is restored by zoneHubRestore).
 * Pure. The kind is the recogniser's ev.kind (a zone tap reads 'poke');
 * nothing forces it.
 */
export function zonePostExtras(zr, hubDue, kind, reversals = 0) {
  if (!zr) return kind === 'stroke' ? { strokes: reversals } : {};
  if (!zr.enabled) return null;
  const extras = { speak: !!zr.speak };
  if (hubDue && zr.hub_event) extras.hub_event = zr.hub_event;
  if (kind === 'stroke') extras.strokes = reversals;
  return extras;
}

// R6: the zone rects in the deterministic order inZoneRect checks them —
// upper_chest first, matching ZONE_PARTS/PART_PRIORITY, so a point inside
// BOTH overlapping zone rects always resolves to upper_chest.
const ZONE_RECT_ORDER = ['upper_chest', 'lower_waist'];

/**
 * R6: which zone rect contains (x, y) — 'upper_chest' | 'lower_waist' |
 * null. Inclusive containment [x, x+w] x [y, y+h], exactly like hitTest
 * and the desk's zone_at (riko/touch_desk.py): the desk arbitrates the
 * press on the POSTED rects, so the page must agree with it. Only the two
 * zone rects are checked (PART_PRIORITY is ignored — a hand rect over the
 * groin must not shadow the zone); zero-size/junk rects are skipped, not
 * hittable. If BOTH rects contain the point, upper_chest wins — the
 * deterministic ZONE_RECT_ORDER matches ZONE_PARTS/PART_PRIORITY.
 * parts null/missing -> null. Pure.
 */
export function inZoneRect(parts, x, y) {
  if (!parts) return null;
  for (const name of ZONE_RECT_ORDER) {
    const r = parts[name];
    if (!Array.isArray(r) || r.length < 4) continue;
    const [rx, ry, rw, rh] = r;
    if (!(rw > 0) || !(rh > 0)) continue;
    if (x >= rx && x <= rx + rw && y >= ry && y <= ry + rh) return name;
  }
  return null;
}

/**
 * Resolve the part id for a press from a raycast hit OR the 2D rects:
 * - a limb ray (part in GRABBABLE: head/hands/arms/feet) passes through
 *   unchanged — the capsule decides;
 * - a 'torso' or 'hips' ray hit INSIDE a zone rect acts on that zone (R6):
 *   the desk arbiter lets the press through on the posted rects, so the
 *   page must agree — without this the pelvis/upper-leg capsules ('hips')
 *   shadow the lower_waist zone and the groin tap never fires;
 * - otherwise today's behaviour: a torso ray hit keeps its axial `band`
 *   (TZ1 — a band outside every zone rect stays that band), any other ray
 *   hit passes through; with no ray hit, fall back to the 2D hitTest.
 * Pure.
 */
export function resolvePickPart(rayHit, parts, x, y) {
  if (rayHit) {
    if (GRABBABLE.has(rayHit.part)) return rayHit.part;
    if (rayHit.part === 'torso' || rayHit.part === 'hips') {
      const zone = inZoneRect(parts, x, y);
      if (zone) return zone;
    }
    return rayHit.part === 'torso' && rayHit.band ? rayHit.band : rayHit.part;
  }
  return hitTest(parts, x, y);
}

/**
 * One press, start to end. Feed it pointer facts (ms = performance.now()-ish,
 * x/y = window CSS px); it returns zero or one event per call:
 *   {type:'grab-start', part, ctrl}  the hold landed: the page starts IK
 *   {type:'window-drag', part}        early big move: the window drags, not her
 *   {type:'press-end', part, holdMs, movedPx, ctrl, kind}
 *       kind = 'tap' (quick, still: feed the recogniser),
 *              'stroke' (direction reversals: feed the recogniser, see
 *                        strokeSummary), 'grab-release' (was grabbed),
 *              'hold' (still on torso/legs: nothing)
 * Only ONE press at a time; a second down() before up() replaces it.
 */
export class PressTracker {
  constructor() {
    this.p = null;
  }

  get active() { return !!this.p; }

  /** {type:'grab-start'} when Ctrl+press lands on a grabbable part. */
  down(x, y, ms, { ctrl = false } = {}) {
    this.p = {
      x0: x, y0: y, t0: ms, part: null, movedPx: 0,
      grabbed: false, windowDrag: false, ctrl: !!ctrl,
      reversals: 0, lastDir: 0, legPx: 0, parts: [null],
    };
    // the page resolves the hit part right after down() via setPart();
    // Ctrl+press on a grabbable part returns grab-start from there
    return null;
  }

  /** Page resolves the hit part (hitTest on the live `parts` map) and
   *  re-drives the press start. Returns grab-start for an instant Ctrl grab. */
  setPart(part) {
    if (!this.p || this.p.part != null) return null;
    this.p.part = part ?? null;
    this.p.parts[0] = this.p.part;
    if (this.p.ctrl && GRABBABLE.has(this.p.part)) {
      this.p.grabbed = true;
      return { type: 'grab-start', part: this.p.part, ctrl: true };
    }
    return null;
  }

  move(x, y, ms) {
    const p = this.p;
    if (!p) return null;
    const dx = x - (p.x1 ?? p.x0), dy = y - (p.y1 ?? p.y0);
    p.x1 = x; p.y1 = y;
    const step = Math.hypot(dx, dy);
    p.movedPx = Math.max(p.movedPx, Math.hypot(x - p.x0, y - p.y0));
    // direction-reversal bookkeeping for stroke recognition (relative to the
    // last reversal point, horizontal axis — strokes read as back-and-forth)
    this._trackStroke(p, dx);
    if (!p.windowDrag && !p.grabbed) {
      if (p.movedPx > MOVE_SLOP && ms - p.t0 <= HOLD_MS + HOLD_GRACE_MS) {
        p.windowDrag = true;              // the window drags; never a grab
        return { type: 'window-drag', part: p.part };
      } else if (ms - p.t0 >= HOLD_MS && GRABBABLE.has(p.part)) {
        p.grabbed = true;                 // still-hold on a limb: grab it
        return { type: 'grab-start', part: p.part, ctrl: p.ctrl };
      }
    }
    return null;
  }

  up(ms) {
    const p = this.p;
    if (!p) return null;
    this.p = null;
    const holdMs = ms - p.t0;
    const movedWhileStill = p.movedPx <= MOVE_SLOP + HOLD_GRACE_MS;
    let kind;
    if (p.grabbed) kind = 'grab-release';
    else if (holdMs < TAP_MAX_MS && movedWhileStill) kind = 'tap';
    else if (p.reversals >= 2 && holdMs <= STROKE_MAX_MS) kind = 'stroke';
    else if (p.windowDrag) kind = 'drag';
    else kind = 'hold';
    return {
      type: 'press-end', kind, part: p.part,
      holdMs, movedPx: p.movedPx, ctrl: p.ctrl,
      reversals: p.reversals,
    };
  }

  /** Current grab state (mid-hold), for the page's pointerup fallback. */
  get grabbed() { return this.p?.grabbed ? this.p.part : null; }

  _trackStroke(p, dx) {
    const dir = dx > 0.5 ? 1 : dx < -0.5 ? -1 : 0;
    if (dir === 0) return;
    if (p.lastDir === 0) { p.lastDir = dir; p.legPx = Math.abs(dx); return; }
    if (dir === p.lastDir) { p.legPx += Math.abs(dx); return; }
    if (p.legPx >= REVERSAL_MIN_PX) {
      p.reversals++;
      p.lastDir = dir;
      p.legPx = Math.abs(dx);
    } else {
      // noise wobble inside the current leg; keep accumulating
      p.legPx += Math.abs(dx);
    }
  }
}

/**
 * Pat / poke / tickle recogniser. Pure over completed presses:
 *   tap(part, ms)     -> event | null
 *   stroke(part, ms, reversals) -> event | null
 * Events: {kind:'pat'|'poke'|'tickle', part}. Since HG1-B a SINGLE head tap
 * is a pat (one click = headpat): EVERY head tap returns pat and each one
 * re-triggers the page's visual reaction; /control/touch stays debounced by
 * TouchPostGate (same part+kind <= 1 per 1.5 s), so the hub is not spammed.
 * A lone body/arm tap is a poke; a head still-hold >= HOLD_MS is a grab
 * (PressTracker, unchanged). `ms` is kept in the signatures for call-site
 * compatibility; the recogniser is now stateless.
 */
export class TouchRecogniser {
  tap(part, ms) {
    if (part === 'head') return { kind: 'pat', part: 'head' };
    if (part == null) return null;
    // single quick click on the body/arm (not the head) -> poke
    return { kind: 'poke', part };
  }

  stroke(part, ms, reversals = 0) {
    if (!part || reversals < 2) return null;
    if (part === 'head') return { kind: 'pat', part };        // stroking her head
    if (part === 'torso' || part === 'hips') {
      // rapid back-and-forth on the torso is tickling; a slow one is a pat-ish
      // stroke the spec only defines for the head — say nothing
      return ms <= RAPID_MS ? { kind: 'tickle', part } : null;
    }
    return null;
  }

  // No-op since HG1-B: there is no pending lone head tap left to expire
  // (the first tap pats immediately). Kept so the page's call sites stand.
  expire(ms) {}
}

/**
 * /control/touch debouncer (docs/TOUCH.md): same part+kind at most once per
 * DEBOUNCE_MS; grab/release always pass. touch-mode 'off' mutes everything.
 */
export const TOUCH_DEBOUNCE_MS = 1500;

export class TouchPostGate {
  constructor({ debounceMs = TOUCH_DEBOUNCE_MS, now = () => Date.now() } = {}) {
    this.debounceMs = debounceMs;
    this.now = now;
    this.last = new Map();   // "part:kind" -> ms
  }

  allow(part, kind) {
    if (kind === 'grab' || kind === 'release') return true;
    const key = `${part}:${kind}`;
    const ms = this.now();
    const at = this.last.get(key);
    if (at != null && ms - at < this.debounceMs) return false;
    this.last.set(key, ms);
    return true;
  }
}

/**
 * /control/bbox seam diff (docs/TOUCH.md §parts): did the payload move by
 * >= minPx in ANY component? prev/next = {x,y,w,h,hips_y,feet_y,
 * parts:{name:[x,y,w,h],...}}. unknown <-> known counts as a change (the
 * desktop must learn about a part the moment it becomes known).
 */
export function bboxSeamChanged(prev, next, minPx = 2) {
  if (!prev || !next) return true;
  const num = (v) => (typeof v === 'number' && Number.isFinite(v) ? v : null);
  const diff = (a, b) => {
    if (a === null || b === null) return a !== b;
    return Math.abs(a - b) >= minPx;
  };
  for (const k of ['x', 'y', 'w', 'h', 'hips_y', 'feet_y']) {
    if (diff(num(prev[k]), num(next[k]))) return true;
  }
  const pa = prev.parts || {}, pb = next.parts || {};
  for (const k of new Set([...Object.keys(pa), ...Object.keys(pb)])) {
    const ra = Array.isArray(pa[k]) ? pa[k] : null;
    const rb = Array.isArray(pb[k]) ? pb[k] : null;
    if (!ra || !rb) { if (pa[k] !== pb[k]) return true; continue; }
    for (let i = 0; i < 4; i++) if (diff(num(ra[i]), num(rb[i]))) return true;
  }
  return false;
}

/**
 * Non-roam desktop posting policy for the touch seam (docs/TOUCH.md): the
 * caller samples at ~10 Hz; a payload POSTS when it differs from the last
 * posted one by >= minPx px, on a repostS heartbeat (so the desktop can
 * never act on stale rects), or on the very first sample.
 */
export class SeamPostPolicy {
  constructor({ minPx = 2, repostS = 1.0 } = {}) {
    this.minPx = minPx;
    this.repostS = repostS;
    this.prev = null;
    this.postedAt = -Infinity;
  }

  shouldPost(payload, nowS) {
    if (this.prev !== null
        && nowS - this.postedAt < this.repostS
        && !bboxSeamChanged(this.prev, payload, this.minPx)) return false;
    this.prev = payload;
    this.postedAt = nowS;
    return true;
  }

  reset() {
    this.prev = null;
    this.postedAt = -Infinity;
  }
}
