// legs.js — automatic hop legs for hips_y-driven keyframe animations
// (docs/SELF_ANIMATION.md, "Hops bend the legs" contract). Pure module: no
// three.js, plain [x,y,z] world-space arrays — runs unchanged in the page,
// in `node --test`, and in any harness.
//
// Why: a hop that only keys hips_y rises and lands with STRAIGHT legs. The
// player therefore derives the six leg bones from hips_y every frame (a doc
// that keys a leg bone always wins). Everything is solved in WORLD space
// from the attached rig's rest joint positions — bone local axis signs are
// per-rig (the cookbook in docs/SELF_ANIMATION.md proves the sample avatar
// is axis-mirrored vs the live model), so nothing here encodes an Euler
// convention; the pose layer (pose.js _autoLegs) turns these world targets
// into local rotations by pre-multiplying the REST WORLD quaternion.
//
// Contract behaviour (docs/SELF_ANIMATION.md):
//   hips_y < 0 (crouch / landing): FEET PLANTED — two-bone IK keeps each
//     foot at its rest world position while the hips sink, knees bend
//     toward their rest pole (straight rest legs: pole = character
//     forward, i.e. knees forward). If the dip is deeper than the joint
//     limits allow, the knee bends to its limit and the FOOT SINKS rather
//     than the leg over-rotating.
//   hips_y > 0 (airborne): feet ride with the body PLUS a tuck — knee flex
//     eases smoothly to ~95° at hips_y >= 0.10, thigh forward = 0.3 * knee,
//     the foot rides with the shin and points ~15° beyond it; L/R differ by
//     ~10 % so it does not look mechanical.
//   Both branches agree at hips_y = 0: exact rest (no pop).
//
// Geometric joint-limit clamps mirror the page's KEYFRAME_LIMITS angles
// (leftUpperLeg/rightUpperLeg 103°, leftLowerLeg/rightLowerLeg 126°); the
// pose layer additionally clamps the written local offset into the
// per-axis euler box before applying it.

import { sub, add, mul, dot, len, norm, dist, solveTwoBoneIK } from './ik.js';
import { sample as sampleDoc } from './keyframes.js';

const DEG = Math.PI / 180;
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const smoothstep = (u) => u * u * (3 - 2 * u);
const UP = [0, 1, 0];
const cross = (a, b) => [
  a[1] * b[2] - a[2] * b[1],
  a[2] * b[0] - a[0] * b[2],
  a[0] * b[1] - a[1] * b[0],
];

// ── contract numbers (tune here, not in the caller) ──────────
export const HOP_LEGS = {
  kneeDeg: 102,          // knee flex at full tuck (apex)
  fullY: 0.095,          // hips_y where the tuck is full
  thighFrac: 0.55,      // thigh forward = 0.55 * knee flex. KNEE-LEAD tuck:
                        // a real jump drives the thighs up and folds the
                        // shins under; at 0.30 the thigh stayed near the
                        // vertical while the shin swung up to 35 cm BEHIND
                        // the knee — legs visibly trail backwards through
                        // the whole flight (owner report: "her legs
                        // appeared to go backwards"). At 0.55 a 95 deg tuck
                        // = thigh +52 deg, shin -43 deg: knee up, foot
                        // tucked under the body.
  footPointDeg: 15,     // toe point beyond the shin line at full tuck
  asym: 0.10,           // L/R flex difference (fraction)
  kneeMaxDeg: 126,      // == KEYFRAME_LIMITS.*LowerLeg geometric cap
  thighMaxDeg: 103,     // == KEYFRAME_LIMITS.*UpperLeg geometric cap

  // landing cushion (owner reference video: feet touch down while the body
  // is still DESCENDING, then the knees absorb — head sinks ~9 % H below
  // standing within 0.2 s). A pure function of DOCUMENT time: the player
  // sinks the hips C metres under the doc curve around each touchdown, so
  // the planted IK bends real knees mid-descent instead of waiting for an
  // authored dip key. Tunable here, not in the caller.
  cushion: 0.09,        // C: max extra dip under the doc curve
  cushionFloor: -0.14,  // hipsEff never sinks below this (doc dip + cushion)
  cushionPre: 0.25,     // cushion starts rising this long BEFORE touchdown
  cushionRise: 0.12,    // reaches C this long AFTER touchdown
  cushionHold: 0.45,    // back to exactly 0 this long after touchdown
  riseMin: 0.05,        // airborne segment: peak hips_y >= this
  crossY: 0.01,         // touchdown: curve descends through this hips_y
  cushionHz: 120,       // doc sampling rate for touchdown detection
  cushionSinkPerFrame: 0.004,
                        // max hipsEff SINK per 60 fps frame (m): a knee near
                        // full extension is hypersensitive (acos cliff), so a
                        // 2 cm/frame sink pops >12 deg/frame; the reference
                        // landing takes ~0.2 s to absorb. Rise is uncapped on
                        // purpose (see landingEff).
  tuckEngageAirDegPerFrame: 8, // cap: max BLEND-INDUCED knee change per
                        // 60 fps frame while the hip is above the ground
                        // line (airborne). With the phi drive on top the
                        // world knee stays under the 15 deg/frame pop gate.
  kneeRatePerFrame: 3.6, // cap: max tuck-drive CHANGE per 60 fps frame
                        // (world knee angle tracks this at ~1.5x mid-ramp
                        // on twisted rigs, keeping per-frame knee change
                        // under 8 deg)
  tuckAnticip: 0.08,    // anticipation depth (m): the tuck drive counts a
                        // crouch of this depth as progress toward full tuck,
                        // so knees start folding DURING the push-off and full
                        // flex still arrives at the apex under the rate cap
  tuckAnticipLookback: 0.5, // s of doc history scanned for that dip
  pushOffBand: 0.08,   // hips_y (m) band below ground where a rising push-off
                        // releases the foot into the (pre-charged) tuck early:
                        // a planted foot dragged 60 mm up traces a knee-V of
                        // ~30 deg/frame; a heel lift is what a jump does.
  plantFlexPerM: 550,     // planted-branch knee deg per metre of cushioned sink
  tuckWorldFrac: 0.72,     // hinge-flex -> world knee angle factor (avg rig)
  handoverMarginDeg: 6,    // stay in tuck until planted knee is this deeper
  blendRate: 0.125,        // planted<->tuck weight ramp per 120 Hz sample
  landHandoverHi: -0.02,  // eff (m) band where descent hands the leg from
  landHandoverLo: -0.075, // tuck (foot rides) to planted (foot in ground)
  wFadeLo: 0.0,         // hips_y (m) band where the tuck branch hands the
  wFadeHi: 0.12,        // leg back to planted. WIDE on purpose: the descent
                        // runs at 355+ mm/s, so only a 12 cm fade keeps the
                        // branch gap times dw under the knee budget; the
                        // band bottom is continuous because the CUSHION has
                        // already sunk the planted knee to ~45 deg there
  tuckSeamY: 0.12,      // hips_y (m) above ground where the tuck branch has
                        // fully faded in (planted owns everything at or
                        // below 0; knees are hypersensitive in the band)
  kneePushOffFloorDeg: 45,
                        // BELOW the ground line, pre-charge the tuck this
                        // deep when a push-off precedes a hop (the blend
                        // curve releases the foot into it early; it must
                        // not start from zero). ABOVE the line there is NO
                        // floor: the 5.5 deg/frame unwind from the apex
                        // carries ~45 deg of tuck into touchdown by
                        // itself and hands off continuously into the
                        // cushioned planted bend — a floor there snaps the
                        // knee straight-ish then deep again mid-absorb.

  // planted pole: knees track over the TOES with a small OUTWARD splay;
  // the rest-knee perpendicular is trusted only when it is a REAL rest
  // bend (magnitude: a straight-leg perpendicular is matrix noise whose
  // direction is arbitrary — on the owner rig that noise pole read 25+ deg
  // lateral and swung the bend plane between crouch and landing) AND it
  // clearly points forward within a natural turn-out (dot 0.94 = 20 deg;
  // a knock-kneed rest rig must not keep bending into an X — owner
  // report: crossed shins in the crouch on the sample avatar).
  poleSplayDeg: 12.5,
  poleFwdDot: 0.94,
  poleRestMinFrac: 0.03,   // rest perp must exceed 3 % of the thigh to count

  // ── take-off anticipation crouch (docs/SELF_ANIMATION.md) ──────────
  // The owner's reference video holds a DEEP crouch ~0.4 s before the
  // push-off (head drop 14 % H). Docs that only dip -0.08 look like a
  // knee-nod, not a crouch-to-jump, so the player adds a STATELESS
  // doc-time dip a(t) before every detected take-off: hipsEff = doc - c
  // - a reaches the rig's own crouch geometry (knee ~= crouchKneeDeg)
  // regardless of how deep the doc author keyed. Docs with no airborne
  // rise get a == 0 (eff stays byte-identical to the doc curve).
  crouchKneeDeg: 95,    // planted knee flex aimed for at the crouch hold
  anticipMax: 0.26,     // deepest hipsEff under rest (m); depth cap
  anticipFloor: -0.30,  // hipsEff floor while anticipation is armed
  anticipHold: 0.18,    // s held at the deepest crouch before the push
  anticipPush: 0.22,    // s of push-off: deepest -> a == 0 at the take-off
  anticipSinkRate: 0.55, // reference crouch descent speed (m/s): the ramp
                         // in is at least depth/anticipSinkRate long (a
                         // 0.25 m crouch takes >= 0.45 s to fold down)
  anticipRampMin: 0.20, // ramp floor even for shallow rigs
  anticipLagMax: 0.012, // max eff lag under the doc curve (m): the old
                        // uncapped release at the ground line dumped up to
                        // 46 mm of capped rise in ONE sample (knee snapped
                        // ~26 deg/frame at take-off, "legs go backwards"
                        // flash). Bounding the lag bounds the release.
  kneeRiseCapDeg: 6.5,  // knee-space rise/fall cap: max planted KNEE change per
                        // 60 fps frame while rising below the heel-release
                        // band, and for ANTICIPATION-driven descents (same
                        // budget paces the crouch ramp). 5.0 could not fold
                        // a ~90 deg crouch inside a 0.3 s ramp window (hold
                        // bottom stalled at 89 deg); 6.5 reaches it while
                        // the world knee stays under the 8 deg/frame
                        // continuity budget. The mm equivalent is computed
                        // from the rig's own l1/l2, so deep-crouch
                        // push-offs run fast and near-extension ones crawl)
  leanDeg: 12,          // forward torso lean at full crouch envelope
                        // (within the spine KEYFRAME_LIMITS +/-15 rule)
  armBackDeg: 18,       // unkeyed upper arms swing back this much at full
                        // crouch (keyed arms always win)
};

/** Rotate v by angle (rad) around a UNIT axis (Rodrigues). */
export function rotAxis(v, axis, angle) {
  const c = Math.cos(angle), s = Math.sin(angle);
  const k = cross(axis, v);
  const d = dot(axis, v);
  return add(add(mul(v, c), mul(k, s)), mul(axis, d * (1 - c)));
}

/** Knee pole: character forward with a small OUTWARD splay per side (the
 *  same construction doPlanted uses). `axis` = forward x up = character
 *  right, so the left leg's outward is -axis. */
function splayPole(f, axis, side, limits) {
  const splay = limits.poleSplayDeg * DEG;
  const outward = side === 'left' ? mul(axis, -1)    // axis = character right
                  : side === 'right' ? axis : [0, 0, 0];
  return norm(add(mul(f, Math.cos(splay)), mul(outward, Math.sin(splay))));
}

/** Horizontal unit forward (falls back to +Z), and the sagittal hinge axis:
 *  normalize(forward x up) points toward the character's RIGHT, so rotating
 *  a downward-pointing bone by a POSITIVE angle about it swings that bone
 *  FORWARD — for any facing, on any rig, with no Euler convention. The
 *  CALLER must supply the rig's MEASURED forward (pose.js _rigFrame, from
 *  toes/eye landmarks): a scene-quaternion guess can be yawed up to 180 deg
 *  off the real facing (VRM0-vs-VRM1 axis conventions), which tilts this
 *  axis and swings the whole knee plane sideways (owner: on her live hop
 *  "her legs bent to the side when facing forwards"). */
export function hopFrame(forward) {
  const f = forward ? [forward[0], 0, forward[2]] : [0, 0, 1];
  const fl = len(f);
  const fu = fl > 1e-6 ? mul(f, 1 / fl) : [0, 0, 1];
  return { forward: fu, axis: norm(cross(fu, UP)) };
}

/**
 * Touchdown times (seconds, doc time) of the airborne segments of a doc:
 * maximal runs where the sampled hips_y curve is above `crossY` with a peak
 * >= `riseMin`; the touchdown is where the curve DESCENDS through `crossY`
 * after that peak (linear-interpolated between 120 Hz samples). A segment
 * still airborne at the last keyframe has no landing inside the doc and is
 * skipped (the cushion must be exactly 0 at the last keyframe). Pure in the
 * doc: no playback state, so seeking / QA sampling at any t is deterministic.
 */
export function landingTouchdowns(anim, limits = HOP_LEGS) {
  const out = [];
  const dur = Number(anim && anim.duration_s);
  if (!(dur > 0) || !Array.isArray(anim.keyframes) || anim.keyframes.length < 2) return out;
  const N = Math.max(8, Math.ceil(dur * limits.cushionHz));
  const dt = dur / N;
  const ys = new Array(N + 1);
  for (let i = 0; i <= N; i++) ys[i] = sampleDoc(anim, i * dt).hips_y;
  let i = 0;
  while (i <= N) {
    if (!(ys[i] > limits.crossY)) { i++; continue; }
    let j = i;
    while (j <= N && ys[j] > limits.crossY) j++;
    if (j <= N) {                         // run ends inside the doc = a landing
      let pk = i;
      for (let m = i + 1; m < j; m++) if (ys[m] > ys[pk]) pk = m;
      if (ys[pk] >= limits.riseMin) {
        const y0 = ys[j - 1], y1 = ys[j];
        const u = y0 > y1 ? (y0 - limits.crossY) / (y0 - y1) : 0;
        out.push(Math.min((j - 1 + clamp(u, 0, 1)) * dt, dur));
      }
    }
    i = j + 1;
  }
  return out;
}

/**
 * Landing cushion c(t) >= 0 for a doc: the extra metres the hips sink UNDER
 * the doc curve around each touchdown — smooth rise 0 -> C over
 * [t_td - cushionPre, t_td + cushionRise], decay C -> 0 by
 * min(t_td + cushionHold, duration). Exactly 0 at t = 0 and at the last
 * keyframe; docs with no airborne rise -> c == 0 everywhere (behaviour
 * byte-identical). Returns a PURE closure of doc time; overlapping windows
 * take the max.
 */
export function landingCushion(anim, limits = HOP_LEGS) {
  const dur = Number(anim && anim.duration_s) || 0;
  const tds = landingTouchdowns(anim, limits);
  if (!tds.length || !(dur > 0)) return () => 0;
  const win = tds.map((td) => ({
    start: Math.max(0, td - limits.cushionPre),
    mid: Math.min(td + limits.cushionRise, dur),
    end: Math.min(td + limits.cushionHold, dur),
  })).filter((w) => w.end > w.start);
  return (t) => {
    const tt = Number(t);
    if (!Number.isFinite(tt) || tt <= 0 || tt >= dur) return 0;
    let c = 0;
    for (const w of win) {
      if (tt <= w.start || tt >= w.end) continue;
      const up = smoothstep(clamp((tt - w.start) / Math.max(1e-9, w.mid - w.start), 0, 1));
      const hold = tt < w.mid ? 1
        : 1 - smoothstep(clamp((tt - w.mid) / Math.max(1e-9, w.end - w.mid), 0, 1));
      c = Math.max(c, limits.cushion * up * hold);
    }
    return c;
  };
}

/**
 * Take-off times (seconds, doc time) — the mirror of landingTouchdowns:
 * maximal runs where the sampled hips_y curve is above `crossY` with a peak
 * >= `riseMin` whose ASCENDING crossing of `crossY` happens INSIDE the doc
 * (a run already airborne at t = 0 has no crouch time before it). Pure in
 * the doc, same 120 Hz grid.
 */
export function hopTakeoffs(anim, limits = HOP_LEGS) {
  const out = [];
  const dur = Number(anim && anim.duration_s);
  if (!(dur > 0) || !Array.isArray(anim.keyframes) || anim.keyframes.length < 2) return out;
  const N = Math.max(8, Math.ceil(dur * limits.cushionHz));
  const dt = dur / N;
  const ys = new Array(N + 1);
  for (let i = 0; i <= N; i++) ys[i] = sampleDoc(anim, i * dt).hips_y;
  let i = 0;
  while (i <= N) {
    if (!(ys[i] > limits.crossY)) { i++; continue; }
    let j = i;
    while (j <= N && ys[j] > limits.crossY) j++;
    if (i > 0 && ys[i - 1] <= limits.crossY) {   // crossed UP inside the doc
      let pk = i;
      for (let m = i + 1; m < j; m++) if (ys[m] > ys[pk]) pk = m;
      if (ys[pk] >= limits.riseMin) {
        const y0 = ys[i - 1], y1 = ys[i];
        const u = y1 > y0 ? (limits.crossY - y0) / (y1 - y0) : 0;
        out.push(Math.max(0, (i - 1 + clamp(u, 0, 1)) * dt));
      }
    }
    i = j + 1;
  }
  return out;
}

/**
 * Crouch depth (m under rest) that folds the MEASURED rig's planted knee to
 * HOP_LEGS.crouchKneeDeg: restDist - |hip-ankle| at that flex, minus the 6 mm
 * ankle-lean shift doPlanted applies at full pin. Shorter leg wins; 0 when no
 * leg rest data. This is why depth is computed from the rig, not a constant:
 * -0.13 only reaches ~60 deg of flex on these leg proportions — the gate
 * wants 90-115 deg, which on this body means hips ~ -0.25.
 */
export function crouchDepth(legRest, limits = HOP_LEGS) {
  let d = 0;
  if (legRest && Number.isFinite(legRest.l1) && Number.isFinite(legRest.l2)
      && Number.isFinite(legRest.restDist)) {
    const sides = [{ l1: legRest.l1, l2: legRest.l2, rest: legRest.restDist }];
    for (const s of sides) {
      if (s.l1 > 0.05 && s.l2 > 0.05 && s.rest > 0.1) {
        const b = limits.crouchKneeDeg * DEG;
        const dFlex = Math.sqrt(Math.max(0,
          s.l1 * s.l1 + s.l2 * s.l2 - 2 * s.l1 * s.l2 * Math.cos(Math.PI - b)));
        d = Math.max(0, s.rest - dFlex - 0.006);
      }
    }
    return Math.min(d, limits.anticipMax);
  }
  for (const side of ['left', 'right']) {
    const leg = legRest && legRest[side];
    if (!leg || !(leg.l1 > 0.05 && leg.l2 > 0.05) || !leg.hip || !leg.ankle) continue;
    const rest = dist(leg.hip, leg.ankle);
    const b = limits.crouchKneeDeg * DEG;
    const dFlex = Math.sqrt(Math.max(0,
      leg.l1 * leg.l1 + leg.l2 * leg.l2 - 2 * leg.l1 * leg.l2 * Math.cos(Math.PI - b)));
    const dd = rest - dFlex - 0.006;
    if (dd > 0.02) d = d === 0 ? dd : Math.min(d, dd);
  }
  return Math.min(d, limits.anticipMax);
}

/**
 * Anticipation crouch a(t) >= 0 for a doc — PURE closure of doc time, the
 * stateless mirror of landingCushion, but on the TAKE-OFF side: before each
 * hopTakeoffs() time the hips dip UNDER the doc curve so hipsEff reaches
 * -depth (knee ~= crouchKneeDeg), HOLD ~anticipHold, then spring (a -> 0
 * exactly at the take-off, where hipsEff == doc again — the airborne phase
 * never shifts). Shape per window: ramp in (>= depth/anticipSinkRate,
 * compressing to whatever time the doc leaves before the take-off), hold,
 * smoothstep out over anticipPush. Amplitude accounts for the doc's own
 * dip: A = depth + min(doc over the hold..take-off span), so doc - a hits
 * -depth without double-counting an authored crouch. Docs with no airborne
 * rise -> a == 0 everywhere (byte-identical pass-through).
 */
export function anticipationCurve(anim, depth, limits = HOP_LEGS) {
  const dur = Number(anim && anim.duration_s) || 0;
  const tos = (depth > 0.02 && dur > 0 && Array.isArray(anim.keyframes)
    && anim.keyframes.length >= 2) ? hopTakeoffs(anim, limits) : [];
  if (!tos.length) return () => 0;
  const N = Math.max(8, Math.ceil(dur * limits.cushionHz));
  const dt = dur / N;
  const ys = new Array(N + 1);
  for (let i = 0; i <= N; i++) ys[i] = sampleDoc(anim, i * dt).hips_y;
  const tds = landingTouchdowns(anim, limits);
  const wins = [];
  for (const tt of tos) {
    // The window must fit AFTER the previous landing: a doc that lands and
    // re-jumps (multi-hop / legacy_leap) must not crouch THROUGH the
    // preceding flight — the old unclamped window reached back over the
    // first hop's apex and pinned eff under the ground line for the whole
    // airborne phase (doc +0.12, eff -0.12: no airborne rise at all, then
    // a 17 deg/frame pop when it released).
    const prevTd = tds.filter((td) => td < tt - 0.02).pop();
    const t0 = prevTd !== undefined ? Math.max(0, prevTd) : 0;
    const avail = tt - t0;
    if (avail < 0.12) continue;      // no room between landing and take-off
    // geometry budget: ramp-in (reference crouch speed), push-off, hold.
    // Too-early take-offs compress everything into the available time
    // (ramp-first: the crouch must still reach depth before the push).
    const rampWant = Math.min(
      Math.max(limits.anticipRampMin, depth / limits.anticipSinkRate), avail * 0.62);
    const pushWant = Math.min(limits.anticipPush, Math.max(0, avail - rampWant) * 0.45);
    const holdWant = Math.min(limits.anticipHold,
      Math.max(0, avail - rampWant - pushWant) * 0.6);
    const ramp = Math.min(rampWant, Math.max(0, avail - pushWant - holdWant));
    const push = Math.min(pushWant, Math.max(0, avail - ramp - holdWant));
    const hold = Math.max(0, avail - ramp - push);
    const holdStart = Math.max(t0, tt - push - hold);
    const rampStart = Math.max(t0, holdStart - ramp);
    const holdEnd = tt - push;
    let dmin = 0;
    for (let k = Math.round(holdStart / dt); k <= Math.round(tt / dt); k++) {
      if (k >= 0 && k <= N) dmin = Math.min(dmin, ys[k]);
    }
    const A = Math.max(0, Math.min(depth + dmin, depth));
    if (A > 0.001 && tt > rampStart) wins.push({ rampStart, holdStart, holdEnd, end: tt, A });
  }
  if (!wins.length) { const z = () => 0; z.env = () => 0; return z; }
  // shape(t) in 0..1: the crouch ENVELOPE, independent of how deep this
  // particular window got. The torso-lean / arm-swing driver uses the
  // shape (a full load-up must lean fully, even when the doc's own dip
  // key already sank part of the crouch); the hips curve uses A * shape.
  const shape = (t) => {
    const tt = Number(t);
    if (!Number.isFinite(tt) || tt <= 0 || tt >= dur) return 0;
    let a = 0;
    for (const w of wins) {
      if (tt <= w.rampStart || tt >= w.end) continue;
      const up = smoothstep(clamp((tt - w.rampStart)
        / Math.max(1e-9, w.holdStart - w.rampStart), 0, 1));
      const out = tt < w.holdEnd ? 1
        : 1 - smoothstep(clamp((tt - w.holdEnd) / Math.max(1e-9, w.end - w.holdEnd), 0, 1));
      a = Math.max(a, Math.min(up, out));
    }
    return a;
  };
  const fn = (t) => {
    const tt = Number(t);
    if (!Number.isFinite(tt) || tt <= 0 || tt >= dur) return 0;
    let a = 0;
    for (const w of wins) {
      if (tt <= w.rampStart || tt >= w.end) continue;
      const s = shape(tt);
      a = Math.max(a, w.A * s);
    }
    return a;
  };
  fn.env = shape;
  return fn;
}

/**
 * Effective hips_y curve for the player — PURE function of doc time:
 *   outside landing windows: exactly the doc's hips_y (byte-identical;
 *   docs with no airborne rise are a pass-through).
 *   inside a landing window [t_td - cushionPre, t_td + cushionHold]:
 *   max(hips_y - c(t), cushionFloor) — the body sinks UNDER the doc curve
 *   while descending so the planted IK bends real knees (problem 1) —
 *   then a two-pass rate limit (forward + backward over the 120 Hz grid)
 *   caps the sink at cushionSinkPerFrame per 60 fps frame: a knee near
 *   full extension is hypersensitive, an uncapped 2 cm/frame sink pops
 *   ~15 deg/frame at touchdown. Values outside windows are untouched, so
 *   the crouch key reaches its authored depth exactly.
 */
export function landingEff(anim, limits = HOP_LEGS, rig = null) {
  const dur = Number(anim && anim.duration_s) || 0;
  const tds = landingTouchdowns(anim, limits);
  // rig present (measured leg lengths) arms the take-off crouch + the
  // knee-space rise cap; without it this stays the legacy cushion curve.
  const rigOk = !!(rig && rig.l1 > 0.05 && rig.l2 > 0.05 && rig.restDist > 0.1);
  const hasAnticip = rigOk && anticipationActive(anim, limits, rig);
  const anticip = hasAnticip
    ? anticipationCurve(anim, crouchDepth(rig, limits), limits) : null;
  if ((!tds.length || !(dur > 0)) && !hasAnticip) {
    return (t) => (Number.isFinite(Number(t)) ? sampleDoc(anim, Number(t)).hips_y : 0);
  }
  const cush = tds.length && dur > 0 ? landingCushion(anim, limits) : () => 0;
  const N = Math.max(8, Math.ceil(dur * limits.cushionHz));
  const dt = dur / N;
  const step = limits.cushionSinkPerFrame * (60 / limits.cushionHz); // m per sample
  const riseStep = 0.006 * (60 / limits.cushionHz); // m per sample below 0
  const floor = hasAnticip ? limits.anticipFloor : limits.cushionFloor;
  const win = tds.map((td) => [td - limits.cushionPre, Math.min(td + limits.cushionHold, dur)]);
  const inWin = (t) => win.some(([a, b]) => t > a && t < b);
  // Rate-limit the CUSHION component itself (rise direction — the cushion
  // deepens — at cushionSinkPerFrame/frame; its decay is already gentle).
  // Capping the whole curve instead would fight the doc's own descent and
  // visibly lag the hop. The cushion arriving ~2 frames late is a feature:
  // it IS the reference-video absorb.
  const doc = new Array(N + 1);
  const cRaw = new Array(N + 1);
  for (let i = 0; i <= N; i++) {
    const t = i * dt;
    doc[i] = sampleDoc(anim, t).hips_y;
    cRaw[i] = inWin(t) ? Math.min(cush(t), doc[i] - limits.cushionFloor) : 0;
  }
  const cEff = new Array(N + 1);
  for (let i = 0; i <= N; i++) {
    cEff[i] = i === 0 ? cRaw[0] : Math.min(cRaw[i], cEff[i - 1] + step);
  }
  for (let i = N - 1; i >= 0; i--) {
    if (cEff[i] > cEff[i + 1] + step) cEff[i] = cEff[i + 1] + step;  // deadline
  }
  // Knee-space rise budget: mm/sample that folds/opens the planted knee by
  // at most kneeRiseCapDeg per 60 fps frame at the CURRENT hip-ankle
  // distance (rig truth). Deep crouch -> generous (a real push-off is
  // fast); near full extension -> tiny (the acos cliff). Without a rig the
  // legacy flat riseStep below 0 is kept byte-identical.
  const kneeCap = (prevEff) => {
    if (!rigOk) return prevEff < 0 ? riseStep : Infinity;
    const l1 = rig.l1, l2 = rig.l2;
    const d = Math.max(1e-4, rig.restDist + prevEff);  // prevEff <= 0 = sink
    const cosB = clamp((d * d - l1 * l1 - l2 * l2) / (2 * l1 * l2), -1, 1);
    const beta = Math.acos(cosB);   // knee FLEX from this distance (0 = straight)
    const db = limits.kneeRiseCapDeg * DEG * (60 / limits.cushionHz);
    const dNext = Math.sqrt(Math.max(0, l1 * l1 + l2 * l2
      + 2 * l1 * l2 * Math.cos(Math.max(0, beta - db))));
    return Math.max(0, dNext - d);
  };
  // Descent (crouch / cushion) mirror: hip drop limited so knee FLEX GAINS
  // stay <= kneeRiseCapDeg per sample too — the same natural fold budget,
  // loose near extension and tight at full fold. A flat m/s cap cannot
  // reach a 0.25 m crouch in time before a 0.43 s take-off.
  const kneeFallCap = (prevEff) => {
    const l1 = rig.l1, l2 = rig.l2;
    const d = Math.min(l1 + l2 - 1e-4, Math.max(1e-4, rig.restDist + prevEff));
    const cosB = clamp((d * d - l1 * l1 - l2 * l2) / (2 * l1 * l2), -1, 1);
    const beta = Math.acos(cosB);
    const db = limits.kneeRiseCapDeg * DEG * (60 / limits.cushionHz);
    const dNext = Math.sqrt(Math.max(0, l1 * l1 + l2 * l2
      + 2 * l1 * l2 * Math.cos(Math.min(Math.PI - 1e-3, beta + db))));
    return Math.max(0, d - dNext);
  };
  const eff = new Array(N + 1);
  eff[0] = Math.max(doc[0] - cEff[0] - (hasAnticip ? anticip(0) : 0), floor);
  for (let i = 1; i <= N; i++) {
    const raw = Math.max(doc[i] - cEff[i] - (hasAnticip ? anticip(i * dt) : 0), floor);
    // Below the ground line a fast RISE collapses the planted knee at ~1
    // deg/mm (the acos cliff near full extension) — cap it. The cap used to
    // stop AT the ground line, which let the lag it accumulated (up to 46
    // mm on a 0.22 m push-off) release in ONE sample: the knee snapped
    // ~26 deg/frame at take-off — the intermittent "legs go backwards"
    // flash (owner report). With a rig the cap runs in KNEE space through
    // the heel-release band, and the lag under the doc is hard-bounded by
    // anticipLagMax so no release can dump a step bigger than the budget.
    // Rig-less (legacy / pure-test) path: byte-identical flat cap.
    if (!rigOk) {
      eff[i] = (raw >= eff[i - 1] && raw < 0)
        ? Math.min(raw, eff[i - 1] + riseStep) : raw;
      continue;
    }
    if (raw >= eff[i - 1]) {
      const gap = raw - eff[i - 1];
      // Knee-space budget below the release band (bounded lag drain on
      // top); plus PROPORTIONAL tracking (45% of the gap per sample) so
      // flight catch-up converges smoothly onto doc instead of an instant
      // snap — a 60 mm hips teleport in one 8 ms frame reads as a jitter
      // exactly at take-off, and a hard speed cap halves the hop height.
      // The 45% term belongs ABOVE the release band only (the release band
      // itself drains bounded lag via the anticipLagMax term): applied
      // under the band it reclaimed the anticipation descent's own rate-cap
      // lag every sample, so the crouch followed raw and the acos cliff
      // popped the knee ~10 deg/frame at onset.
      const budget = kneeCap(eff[i - 1]) + (raw < limits.pushOffBand
        ? Math.min(Math.max(0, gap - limits.anticipLagMax) * 0.25, 2 * riseStep)
        : 0);
      const allow = raw < limits.pushOffBand
        ? budget : Math.max(budget, gap * 0.45);
      eff[i] = eff[i - 1] + Math.min(gap, allow);
    } else {
      // Descent: rig path caps the SINK rate at cushionSinkRate (the landing
      // cushion's own budget) — a doc falling through the ground line at
      // ~1.4 m/s otherwise folds the planted knee ~19 deg per 60fps frame
      // (the mirror image of the take-off snap the owner reported). The
      // cushion curve then carries the last bit into the touchdown sink.
      // AIRBORNE (eff >= 0, the tuck branch draws the legs) hips fall freely:
      // only a SINKING planted knee needs the fold budget (a knee cannot
      // gain > cap deg per frame). Capping flight descent makes her land
      // 10+ cm too late. The budget is applied STRICTLY below the line
      // (legacy 4*riseStep floor and the first-sample Infinity both
      // defeated it): 2 mm of hip drop on the acos cliff near full
      // extension folds ~9 deg of knee (measured), which popped the
      // anticipation crouch onset ~10 deg/frame.
      // The hard knee-space budget is for ANTICIPATION-driven descents (the
      // crouch ramp pushing eff under the doc line while doc itself may be
      // rising — it crosses the acos cliff at doc's own speed). The landing
      // cushion's authored sink keeps its original budget: it is designed
      // to reach the dip depth on schedule, and starving it left the leg
      // only 60% through the handover band at touchdown+0.05, floating the
      // just-planted feet ~11 mm (planted-foot test).
      const anticipDriven = hasAnticip && i > 0
        && anticip(i * dt) > anticip((i - 1) * dt) + 1e-9;
      const fall = eff[i - 1] <= 0
        ? (anticipDriven ? kneeFallCap(eff[i - 1])
          : Math.max(4 * riseStep, kneeFallCap(eff[i - 1])))
        : Infinity;
      eff[i] = rigOk ? Math.max(raw, eff[i - 1] - fall) : raw;
    }
  }
  return (t) => {
    const tt = Number(t);
    if (!Number.isFinite(tt) || tt <= 0 || tt >= dur) {
      return tt >= dur ? sampleDoc(anim, dur).hips_y : (tt <= 0 ? sampleDoc(anim, 0).hips_y : 0);
    }
    return eff[clamp(Math.round(tt / dt), 0, N)];
  };
}

// anticipationCurve returns a fresh closure per call, so identity compare
// does not work; cheap explicit probe instead (one sample mid-ramp).
function anticipationActive(anim, limits, rig) {
  const depth = crouchDepth(rig, limits);
  if (!(depth > 0.02)) return false;
  const tos = hopTakeoffs(anim, limits);
  return tos.some((tt) => tt > 0.02);
}

/**
 * Tuck-drive curve phi(t) (knee flex, degrees) for a doc — a PURE closure
 * of doc time like the cushion. Raw drive is the height smoothstep of the
 * EFFECTIVE hips_y (landingEff); a two-pass rate limit (forward then
 * backward over the 120 Hz grid) caps knee speed at `kneeRatePerFrame` per
 * 60 fps frame: a doc with a violent push-off (hips_y 0.22 m in 0.3 s)
 * would otherwise swing the knees ~25 deg in one frame mid-ramp. Rate
 * limit only ever lowers phi; docs whose tuck ramp is already gentle
 * enough are untouched (phi == raw).
 */
export function tuckCurve(anim, limits = HOP_LEGS, anticipDepth = () => 0) {
  const dur = Number(anim && anim.duration_s) || 0;
  if (!(dur > 0) || !Array.isArray(anim.keyframes) || anim.keyframes.length < 2) {
    return () => 0;
  }
  const N = Math.max(8, Math.ceil(dur * limits.cushionHz));
  const dt = dur / N;
  const maxStep = limits.kneeRatePerFrame * (60 / limits.cushionHz); // deg per sample
  const lookN = Math.round(limits.tuckAnticipLookback * limits.cushionHz);
  const looping = !!anim.loop;
  const landWin = landingTouchdowns(anim, limits).map(
    (td) => [td - limits.cushionPre, td + limits.cushionHold]);
  // The tuck DRIVE tracks the doc's authored hips_y, never the cushioned
  // eff: the cushion sinks the rig's planted geometry at the ground line,
  // it must not eat the apex knee (or fake a descent) mid-air.
  const y = new Array(N + 1);
  for (let i = 0; i <= N; i++) y[i] = sampleDoc(anim, i * dt).hips_y;
  const wrap = (j) => (looping ? ((j % N) + N) % N : Math.min(N, Math.max(0, j)));
  const phi = new Array(N + 1);
  for (let i = 0; i <= N; i++) {
    // Anticipation needs BOTH a dip in the recent past (energy stored)
    // AND an airborne moment in the near future (somewhere to spend it) —
    // otherwise standing-after-the-last-landing would pre-bend forever.
    const tNow = i * dt;
    let riseAhead = false;
    for (let j = i; j <= i + lookN; j++) {
      if (y[wrap(j)] > 0) { riseAhead = true; break; }
    }
    let nearLanding = false;
    for (const [a, b] of landWin) {
      if (b >= tNow && a <= tNow + limits.tuckAnticipLookback) { nearLanding = true; break; }
    }
    // Below the ground line the floor applies only BEFORE the window opens
    // (push-off ramp-up). After touchdown the planted branch owns the knee
    // and a blended tuck would lift the planted foot off the ground.
    let preLanding = false;
    for (const [a] of landWin) {
      if (a > tNow && a <= tNow + limits.tuckAnticipLookback) { preLanding = true; break; }
    }
    let m = 0;
    for (let j = Math.max(0, i - lookN); j <= i; j++) m = Math.min(m, y[looping ? wrap(j) : j]);
    // The anticipation crouch is NOT in the doc curve — credit its actual
    // depth too. Without it the tuck drive starts flight at the push-off
    // floor and ramps 3.6 deg/frame while the BLEND weight ramps 0.10/frame:
    // knee = w * tuckFlex gained BOTH ramps at once and the world knee
    // jumped ~10 deg/frame at t = apex on mild rigs (take-off reads as a leg
    // snap). Crediting the crouch starts the flight with the tuck already
    // near full, so the knee arrives pre-folded and the blend carries
    // almost no angle.
    // doc-dip credit stays capped; the anticipation crouch gets its OWN
    // headroom on top (capped only by the thigh cap geometry) — with the
    // sum under the same 0.08 cap the crouch credit was invisible whenever
    // the doc already had its own -0.08 dip.
    const pre = clamp(-m, 0, limits.tuckAnticip);
    // The doc-dip drive keeps its classic formula — the landing handover
    // was tuned against it (tuck flexion converges to the planted knee as
    // the descent goes through the ground line; changing that pops the
    // touchdown knee). The ANTICIPATION crouch gets an ADDITIVE credit:
    // its depth is sized from leg geometry, so crouching D maps onto the
    // knee of a tuck folded D/0.30 of the way to full. Without it the
    // drive starts the flight at ~50 deg while the planted knee sits at
    // ~90, and no blend ramp can then reach the apex flexion inside the
    // flight window without busting the per-frame knee budget.
    const drive = limits.kneeDeg * clamp((y[i] + pre) / (limits.fullY + pre)
      + clamp(anticipDepth(tNow), 0, 0.30) / 0.30, 0, 1);
    if (y[i] > 0) {
      phi[i] = drive;   // no floor above the line (see kneePushOffFloorDeg)
    } else if (preLanding && y[i] <= -0.05) {
      // pre-charge the tuck for the push-off heel-lift, but only from a
      // real crouch: a gentle shallow rise never releases the foot and
      // lets the planted branch ride up smoothly on its own.
      // push-off ramp-up below the ground line: invisible to the rig — the
      // hard branch switch keeps the planted foot exact, and this only
      // pre-charges the tuck so the apex depth arrives inside the flight
      // window under the rate cap.
      phi[i] = Math.max(drive, limits.kneePushOffFloorDeg);
    } else if (riseAhead && pre > 0) {
      phi[i] = drive;
    } else {
      // ground phase after touchdown (or with no hop ahead): planted branch
      // owns the knee; a blended tuck would lift the planted foot
      phi[i] = 0;
    }
  }
  for (let i = 1; i <= N; i++) {
    phi[i] = clamp(phi[i], phi[i - 1] - maxStep, phi[i - 1] + maxStep);
  }
  for (let i = N - 1; i >= 0; i--) {
    phi[i] = clamp(phi[i], phi[i + 1] - maxStep, phi[i + 1] + maxStep);
  }
  return (t) => {
    const tt = Number(t);
    if (!Number.isFinite(tt) || tt <= 0 || tt >= dur) return 0;
    return phi[clamp(Math.round(tt / dt), 0, N)];
  };
}

export function kneeBlendCurve(anim, limits = HOP_LEGS, rig = null,
  anticipDepth = () => 0) {
  const dur = Number(anim && anim.duration_s) || 0;
  if (!(dur > 0)) return () => 0;
  const N = Math.max(8, Math.ceil(dur * limits.cushionHz));
  const dt = dur / N;
  const lookN = Math.round(limits.tuckAnticipLookback * limits.cushionHz);
  const looping = !!anim.loop;
  // TUCK keeps the foot riding with the body (airborne mode) — descent
  // included, because during a fast fall a "planted" foot at rest height
  // is fiction: the knee would have to fake a 35 deg mid-air crouch and
  // then snap. The foot hands over to the planted branch exactly when the
  // cushion has carried it INTO the ground (eff below landHandoverLo),
  // where the sinking planted knee already sits at the same ~40-45 deg the
  // unwinding tuck carries in — the cushion is the handover bridge.
  // RISING frames (push-off, standing after the last landing) keep the
  // doc-height fade so the planted foot owns the ground phase.
  const effC = landingEff(anim, limits, rig);
  const y = new Array(N + 1);
  const e = new Array(N + 1);
  for (let i = 0; i <= N; i++) {
    y[i] = sampleDoc(anim, i * dt).hips_y;
    e[i] = effC(i * dt);
  }
  // Knee flexion the PLANTED branch would hold at effective hip height ev
  // (law of cosines on the rig's own leg) — used to size the blend crawl
  // in knee space below.
  const plantedFlexDeg = (ev) => {
    if (!rig || !(rig.l1 > 0.05 && rig.l2 > 0.05)) return 0;
    const d = clamp(rig.restDist + ev, Math.abs(rig.l1 - rig.l2) + 1e-6,
      rig.l1 + rig.l2 - 1e-6);
    return 180 - Math.acos(clamp((rig.l1 * rig.l1 + rig.l2 * rig.l2 - d * d)
      / (2 * rig.l1 * rig.l2), -1, 1)) / DEG;
  };
  const wrap = (j) => (looping ? ((j % N) + N) % N : Math.min(N, Math.max(0, j)));
  const plantW = (ev) => 1 - smoothstep(clamp((ev - limits.landHandoverHi)
    / (limits.landHandoverLo - limits.landHandoverHi), 0, 1));
  // The tuck branch may only own a frame while it has drive to show for it:
  // with phi ~ 0 the tuck pose IS a straight leg riding off the ground, and
  // handing the final stand-up (shallow sink, phi unwound) to it would snap
  // the knee from ~20 deg to rest in one frame. Gate by phi itself.
  const tuck = tuckCurve(anim, limits, anticipDepth);
  const w = new Array(N + 1);
  for (let i = 0; i <= N; i++) {
    const g = clamp((tuck(i * dt) - 2) / 8, 0, 1); // phi gate, see above
    const rising = y[i] > y[Math.max(0, i - 8)] + 0.006;
    if (!rising) { w[i] = plantW(e[i]) * g; continue; }
    // A RISING DOC while the anticipation/eff curve is still far below the
    // ground line is a lie (multi-hop docs climb on paper while the rig is
    // mid-crouch for the NEXT take-off). Key the tuck ownership off the
    // body's ACTUAL height: releasing the planted foot at -14 cm snaps the
    // riding ankle ~40 cm up in one blend ramp. With no anticipation the
    // eff curve rides the doc curve and yE == y (unchanged behaviour).
    const yE = Math.min(y[i], e[i]);
    const base = yE >= limits.wFadeHi ? 1 : yE <= limits.wFadeLo ? 0
      : smoothstep(clamp((yE - limits.wFadeLo)
        / (limits.wFadeHi - limits.wFadeLo), 0, 1));
    // On rising frames the planted branch only owns the leg down to a much
    // shallower sink than the landing handover band: a push-off crouch that
    // is on its way UP has no business being 60% planted at -43 mm, because
    // the planted knee then free-falls ~30 deg/frame through the ground
    // line before the release catches up. Landing/standing still uses the
    // full handover band below.
    const wr = 1 - smoothstep(clamp((e[i] + 0.045)
      / (limits.landHandoverLo + 0.045), 0, 1));
    w[i] = Math.min(base, wr);
    // Heel-lift pre-release for the push-off. Must fire ONLY while the
    // body is RISING toward take-off: eff[i] > eff[i-1] is the push-off
    // signature. During a landing descent (eff still falling, cushion under
    // the line) the same doc geometry — a dip key with a rise ahead —
    // otherwise opens the release at touchdown+0.05 and floats the freshly
    // planted feet ~11 mm before the real push-off arrives.
    const risingNow = i === 0 ? false : e[i] > e[i - 1] + 1e-9;
    // On a RISING frame the tuck branch is eligible as soon as it has
    // drive (g), even while the body is still deep under the ground line:
    // at the crouch bottom planted and tuck hold the SAME knee (the crouch
    // depth is sized from leg geometry), so the crossfade there costs the
    // knee almost nothing, and the knee-space slew below paces the rest of
    // the climb. Waiting for the height-based release (pushOffBand) instead
    // starts the crossfade where the two poses are 50+ deg apart, and the
    // knee then can neither follow the tuck to the apex in time (apex flex
    // test) nor stay under the per-frame budget (continuity test) — the
    // two gates fight each other. Where they do NOT match — a doc whose
    // next apex is small (multi-hop), so phi decays below the deep-crouch
    // knee — releasing deep would drag the knee off the planted value at
    // w' * gap, so the floor waits for the flexions to converge instead.
    // Docs without a real push-off never reach this with g > 0 (tuckCurve
    // floors phi at 0 outside take-off windows).
    if (risingNow && tuck(i * dt) + 6 >= plantedFlexDeg(e[i])) {
      w[i] = Math.max(w[i], g);
    }
    if (risingNow && base < 1 && yE > -limits.pushOffBand && yE < limits.tuckSeamY) {
      let riseAhead = false;
      for (let j = i; j <= i + lookN; j++) {
        if (y[wrap(j)] > 0.01) { riseAhead = true; break; }
      }
      if (riseAhead) {
        // Heel-lift release on a rising push-off (see kneePushOffFloorDeg in
        // tuckCurve for who pre-charges phi). The g gate below already keeps
        // a shallow rise (phi near zero) planted, so no separate readiness
        // factor is needed here.
        w[i] = Math.max(w[i], smoothstep(
          clamp((yE + limits.pushOffBand) / limits.pushOffBand, 0, 1)));
      }
    }
    // Above the cushion line the tuck always owns the leg regardless of
    // which way the hips are moving — otherwise the rising-flag detector
    // flickering near the crossing would make w stutter across the branch.
    // Ramps over the first 4 cm so releasing straight at the ground line
    // cannot out-run the knee budget.
    w[i] = Math.max(w[i], clamp(e[i] / 0.04, 0, 1));
    w[i] *= g;
  }
  // Slew-limit the weight itself: the knee angle gap between the two poses
  // can be tens of degrees, so an instantaneous branch flip would pop the
  // world knee even when both poses are individually smooth. 0.08/sample at
  // 120 Hz crosses the full blend in ~0.2 s — invisible for a hop, and it
  // keeps dKnee/dt under the 8 deg/frame budget at every handover. Pure
  // forward pass over the 120 Hz grid: still a pure function of doc time.
  for (let i = 1; i <= N; i++) {
    // Asymmetric: releasing INTO the tuck (plant->tuck, foot leaves the
    // ground) crosses a wide pose gap and must crawl; handing over TO the
    // planted branch at touchdown crosses a nearly-closed gap (the cushion
    // matched the poses) and must be quick so the absorb owns the landing.
    // The crawl rate is sized in KNEE space: engagement moves the knee
    // dW * (tuckFlex - plantedFlex) deg per sample, so with a 70-deg gap a
    // fixed 0.05/sample ramp delivers 7 deg/frame all by itself and the
    // tuck drive on top of it blew the 8 deg/frame budget at apex entry.
    let upCap = 0.05;
    if (rig && rig.l1 > 0.05 && rig.l2 > 0.05) {
      const gap = tuck(i * dt) - plantedFlexDeg(e[i]);
      if (gap > 1) {
        // UNDER the ground line the crawl paces the planted knee budget
        // (3.6 deg/frame drives world knee ~1.5x). ABOVE it the leg is
        // airborne: nothing anchors the foot, so the only contract left is
        // the no-pop gate (<=15 deg/frame at 60 fps). Pacing the crawl at
        // tuckEngageAirDegPerFrame (+ the phi drive riding on top) reaches
        // full tuck inside a 0.2-0.3 s flight window — the ground-line
        // pace needed ~0.55 s and the apex arrived under-flexed (55-65 deg
        // where the owner wants 70-110).
        const rate = e[i] > 0
          ? limits.tuckEngageAirDegPerFrame : limits.kneeRatePerFrame;
        upCap = Math.min(0.12, Math.max(0.008,
          rate * (60 / limits.cushionHz) / gap));
      }
    }
    w[i] = clamp(w[i], w[i - 1] - 0.25, w[i - 1] + upCap);
  }
  return (t) => {
    const tt = Number(t);
    if (!Number.isFinite(tt)) return 0;
    const x = clamp(tt, 0, dur) / dur * N;
    const i = Math.min(N - 1, Math.floor(x));
    return w[i] + (w[i + 1] - w[i]) * (x - i);
  };
}

export function solveHopLeg({ hip, knee, ankle, forward, hipsY, side = null,
                              tuckFlexDeg = null, blendW = null,
                              hipLive = null, sideScale = 1, limits = HOP_LEGS,
                              extraFlexDeg = 0, toe = null,
                              heelLiftCapM = 0.020 }) {
  if (!hip || !knee || !ankle || !Number.isFinite(hipsY)) return null;
  const l1 = dist(hip, knee), l2 = dist(knee, ankle);
  if (!(l1 > 0.05 && l2 > 0.05)) return null;
  const { forward: f, axis } = hopFrame(forward);
  const u0 = norm(sub(knee, hip));            // rest thigh world direction
  const w0 = norm(sub(ankle, knee));          // rest shin world direction
  const H0 = [hip[0], hip[1] + hipsY, hip[2]]; // hips at this frame's offset
  const H = hipLive ? [hipLive[0], hipLive[1], hipLive[2]] : H0;
  const sway = hipLive ? sub(H, H0) : [0, 0, 0];  // non-hips_y hip offset
  let mode, thighDir, shinDir, kneePos, anklePos, footArc, pole = null,
      thighAngle = null, shinAngle = null, heelLiftM = 0;

  const doTuck = () => {
    // ── airborne: ride + tuck (feet leave the ground WITH the body) ──
    // Drive: precomputed doc-time curve (rate-limited, with crouch
    // anticipation) when the player supplies it, else the pure height
    // smoothstep (QA / unit default).
    const phi = Number.isFinite(tuckFlexDeg)
      ? clamp(tuckFlexDeg, 0, limits.kneeMaxDeg) * DEG * clamp(sideScale, 0, 2)
      : limits.kneeDeg * DEG * clamp(sideScale, 0, 2)
        * smoothstep(clamp(hipsY / limits.fullY, 0, 1));
    const tf = clamp(phi / (limits.kneeDeg * DEG), 0, 1);
    const th = limits.thighFrac * phi;        // thigh forward
    const gl = th - phi;                      // shin world swing (negative = heel back)
    const tDir = rotAxis(u0, axis, th);
    const sDir = rotAxis(w0, axis, gl);
    const kPos = add(H, mul(tDir, l1));
    const aPos = add(kPos, mul(sDir, l2));
    // knee bulge direction of the SOLVED leg (twist-lock reference for the
    // pose layer, ik.js quatFromFrames): perpendicular of the knee from the
    // hip->ankle line; degenerate near-straight tuck -> the splay pole.
    const ln = norm(sub(aPos, H));
    const koT = sub(kPos, H);
    const bp = sub(koT, mul(ln, dot(koT, ln)));
    const poleT = len(bp) > 1e-3 ? norm(bp) : splayPole(f, axis, side, limits);
    // foot rides with the shin and POINTS beyond it (toe drops as the shin
    // swings back; +point curls the toe further down = plantar flex)
    return { mode: 'tuck', thighDir: tDir, shinDir: sDir, kneePos: kPos,
      anklePos: aPos, thighAngle: th, shinAngle: gl, pole: poleT,
      footArc: { axis, angle: gl - limits.footPointDeg * DEG * tf } };
  };

  const doPlanted = () => {
    let liftM = 0;
    // ── crouch / landing: feet planted, hips sink, knees forward ──
    // planted target: rest ankle spot, softened toward the PASSIVE foot
    // (sway-following) as hips_y approaches 0 so the branch is exactly
    // continuous there; fully pinned by |hips_y| = 0.01 (a crouch). Long-
    // legged rigs only reach ~49 deg of flex from a pure 8 cm dip — a real
    // crouch also rolls the weight forward (heels lift), so the ankle
    // target leans back 8 mm as the crouch sets in: +2-3 deg of knee flex
    // for an 8 mm xz shift (the contract drift gate is 2 cm).
    const pin = smoothstep(clamp(-hipsY / 0.010, 0, 1));
    let baseT = add(add(ankle, mul(sway, 1 - pin)), mul(f, -0.008 * pin));
    // D2 one-knee bend: the free knee folds while the foot stays planted,
    // so the planted target rises — a real heel lift, capped at
    // heelLiftCapM (docs/DANCE.md "heel lift <= 3 cm on the bent leg").
    // The cap bounds the ANKLE rise: the heel levers off the planted toe
    // at ~(toe+heel)/toe ≈ 1.4x, so 2 cm of ankle rise stays under the
    // 3 cm heel number on real foot proportions.
    // Closed form: |H - (baseT + up*L)| = chord(extraFlexDeg), first root.
    if (extraFlexDeg > 1e-4) {
      const phi = clamp(extraFlexDeg * DEG, 0, limits.kneeMaxDeg * DEG);
      const dFlex = Math.sqrt(Math.max(0, l1 * l1 + l2 * l2 + 2 * l1 * l2 * Math.cos(phi)));
      const v = sub(baseT, H);
      const vy = v[1], d2 = dot(v, v);
      const horiz2 = Math.max(0, d2 - vy * vy);
      const disc = dFlex * dFlex - horiz2;
      if (disc >= 0) {
        const L = -vy - Math.sqrt(disc);
        if (L > 0) {
          liftM = Math.min(L, heelLiftCapM);
          baseT = add(baseT, [0, liftM, 0]);
        }
      }
    }
    // D2 ball-of-foot radius: the TOE is the planted pivot, so a lifted
    // ankle must also roll FORWARD along `f` keeping |toe - target| at the
    // rest ball radius (heel-up drives the ankle up and over the ball —
    // the ankle never stretches away from it). Without this the rigid foot
    // levers the toe ~1.5 cm off its spot for every 2 cm of ankle rise.
    if (toe && liftM > 1e-4) {
      const w = sub(toe, baseT);
      const dt = sub(toe, ankle);
      const c = dot(w, w) - dot(dt, dt);
      const b = -2 * dot(w, f);          // |w - f m|^2 = r^2, a = 1
      const discB = b * b - 4 * c;
      if (discB >= 0) {
        const sq = Math.sqrt(discB);
        const cand = [(-b + sq) / 2, (-b - sq) / 2]
          .filter((m) => m >= -1e-4)
          .sort((a2, b2) => Math.abs(a2) - Math.abs(b2));
        if (cand.length) baseT = add(baseT, mul(f, Math.min(0.05, cand[0])));
      }
      // The roll-forward nudged |H - target| off the phi chord; re-solve
      // the vertical rise so the REALIZED joint angle still equals phi
      // (a 22 deg knee when the drive asked for 15 breaches the 15-45
      // world band at the top of the range otherwise).
      if (extraFlexDeg > 1e-4) {
        const phi = clamp(extraFlexDeg * DEG, 0, limits.kneeMaxDeg * DEG);
        const dFlex = Math.sqrt(Math.max(0, l1 * l1 + l2 * l2 + 2 * l1 * l2 * Math.cos(phi)));
        const v2 = sub(baseT, H);
        const hz2 = v2[0] * v2[0] + v2[2] * v2[2];
        const sq2 = dFlex * dFlex - hz2;
        if (sq2 >= 0) {
          // keep |T - H| on the chord: final T.y = H.y - sqrt(dFlex^2 - hz^2)
          const dY = Math.min((H[1] - Math.sqrt(sq2)) - baseT[1],
            heelLiftCapM - liftM);   // total rise still respects the cap
          baseT = add(baseT, [0, dY, 0]);
          liftM += dY;
        }
      }
    }
    const d = dist(H, baseT);
    // knee flex the geometry demands for hips->planted-ankle distance d
    const cosB = clamp((d * d - l1 * l1 - l2 * l2) / (2 * l1 * l2), -1, 1);
    let beta = Math.acos(cosB);
    // joint limits: the knee cap is direct; the thigh cap bites when the
    // far segment would swing the thigh past its limit (l2 >> l1 rigs)
    let betaMax = limits.kneeMaxDeg * DEG;
    const s = (d * Math.sin(limits.thighMaxDeg * DEG)) / l2;
    if (s < 1) betaMax = Math.min(betaMax, Math.asin(s));
    let target = baseT;
    if (beta > betaMax) {
      // deeper than the legs can fold: bend ONLY to the limit and let the
      // foot sink below its planted rest height (no over-rotation)
      beta = betaMax;
      const dEff = Math.sqrt(Math.max(0, l1 * l1 + l2 * l2 + 2 * l1 * l2 * Math.cos(betaMax)));
      const dir = norm(sub(baseT, H));
      target = add(H, mul(dir, dEff));
    }
    // pole: knees track over the TOES — character forward with a small
    // OUTWARD splay per side. The rest knee's perpendicular around the
    // hip->ankle line is used only when it clearly points FORWARD
    // (dot > poleFwdDot): a knock-kneed rest rig must NOT keep bending
    // its shins into an X (owner report: crossed shins in the crouch).
    // Straight rest legs have no perpendicular and always take the splay.
    // D2: the perpendicular is extracted around the REST line — the live
    // line shears with the swaying pelvis and a 1.3 cm hip slide would
    // otherwise twist the shin ~10 deg and swing the planted toe sideways.
    const line = norm(sub(baseT, H));
    const line0 = norm(sub(ankle, hip));
    const ko = sub(knee, hip);
    const perp = sub(ko, mul(line0, dot(ko, line0)));
    let pole = splayPole(f, axis, side, limits);
    if (len(perp) > Math.max(0.004, limits.poleRestMinFrac * l1)
        && dot(norm(perp), f) > limits.poleFwdDot) {
      pole = norm(perp);                                // bent-forward rest: keep it
    }
    const sol = solveTwoBoneIK(H, target, l1, l2, pole);
    if (!sol) return null;
    // D2 toe plant: the foot must stay FLAT in the world while planted.
    // The composed shin carries the foot bone through g (its rotation about
    // the ankle's world side axis), so the planted foot counter-rotates by
    // -g; with a heel lift and a known toe landmark, the exact angle that
    // maps the carried toe vector back onto rest-toe-minus-ankle instead.
    const g = Math.atan2(dot(cross(w0, sol.dirLower), axis), dot(w0, sol.dirLower));
    let footAngle = -g * pin;   // pin-scaled: 0 at hips_y = 0 (branch is the
                                // rest pose there — continuity contract holds)
    let footArcAxis = axis;     // replaced by the exact 3D axis on heel lift
    if (toe && liftM > 1e-4) {
      const vCur = rotAxis(sub(toe, ankle), axis, g);
      const vT = sub(toe, sol.wrist);
      // EXACT 3D correction (not restricted to the knee axis): the minimal
      // rotation vCur -> vT plants the toe to float precision even when a
      // bent knee puts out-of-plane twist into the composed shin.
      const cr = cross(vCur, vT);
      const cl = len(cr);
      const cang = Math.atan2(cl, dot(vCur, vT));
      footArcAxis = cl > 1e-9 ? norm(cr) : axis;
      footAngle = cang;
    }
    return { mode: 'planted', thighDir: sol.dirUpper, shinDir: sol.dirLower,
      kneePos: sol.elbow, anklePos: sol.wrist, pole,
      heelLiftM: liftM,
      footArc: { axis: footArcAxis, angle: footAngle } };
  };

  // Cross-fade: the planted branch owns the leg at or below the ground
  // line (the pose consumes directions only — no translation possible —
  // so any tuck share below 0 lifts the planted foot off the ground
  // plane and fails the <=1 cm plant gate). Above 0 the tuck fades in
  // over tuckSeamY, so the crossing is continuous from both sides and
  // the airborne tuck still reaches full depth by hips_y = +seam.
  const seam = limits.tuckSeamY;
  const w = Number.isFinite(blendW) ? clamp(blendW, 0, 1)
    : hipsY >= limits.wFadeHi ? 1 : hipsY <= limits.wFadeLo ? 0
      : smoothstep(clamp((hipsY - limits.wFadeLo)
        / (limits.wFadeHi - limits.wFadeLo), 0, 1));
  const plantedPart = w < 1 ? doPlanted() : null;
  let tuckPart = w > 0 ? doTuck() : null;
  const part = !tuckPart ? plantedPart : !plantedPart ? tuckPart : null;
  if (part) {
    if (!part) return null;
    ({ mode, thighDir, shinDir, kneePos, anklePos, footArc, pole,
      thighAngle, shinAngle } = part);
    heelLiftM = part.heelLiftM || 0;
  } else {
    if (!plantedPart) return null;               // degenerate IK
    mode = w >= 0.5 ? 'tuck' : 'planted';
    // Blend in HINGE space, not direction space. The planted pose splits
    // the knee flex "knee forward" (thigh fwd + beta/2, shin back beta/2)
    // while the tuck splits it "heel back" — nlerping their bone directions
    // passes through poses whose flex collapses or overshoots (measured
    // 24 deg/frame swings, flex past 150 deg) even when both endpoints are
    // identical. Signed rotations about the shared knee axis ARE each
    // pose's hinge state: flex = f(thetaShin - thetaThigh), so lerping the
    // two signed rotations lerps flex monotonically (exactly for a
    // straight rest leg, ~linearly for the mild natural bends real rigs
    // have). The tuck flex may not sit BELOW the planted flex while they
    // cross-fade: the heel-lift weight ramps at the kneeBlendCurve slew,
    // and a planted 90 deg crouch fading into the 45 deg push-off
    // pre-charge would otherwise swing the knee ~gap*slew (~10 deg/frame)
    // with no doc motion behind it. By w = 1 the hips are above the
    // release band, beta has collapsed toward straight, the floor is
    // inactive, and the pure tuck is continuous across the seam.
    const sAng = (a, b) => Math.atan2(dot(cross(a, b), axis), dot(a, b));
    const aDeg = (a, b) => Math.acos(clamp(dot(a, b), -1, 1)) / DEG;
    const thP = sAng(u0, plantedPart.thighDir);
    const glP = sAng(w0, plantedPart.shinDir);
    let thT = sAng(u0, tuckPart.thighDir);
    let glT = sAng(w0, tuckPart.shinDir);
    const flexGap = aDeg(plantedPart.thighDir, plantedPart.shinDir)
      - aDeg(tuckPart.thighDir, tuckPart.shinDir);
    if (flexGap > 0) glT -= Math.min(flexGap, 45) * DEG;
    // Rotate the PLANTED directions (not the rest axes) so the rig's
    // out-of-plane leg splay / bend survives the cross-fade: rebuilding
    // from u0/w0 would snap the leg into the pure sagittal plane the
    // instant w left 0 (measured 19 deg flex snap at blend entry).
    thighDir = rotAxis(plantedPart.thighDir, axis, (thT - thP) * w);
    shinDir = rotAxis(plantedPart.shinDir, axis, (glT - glP) * w);
    kneePos = add(H, mul(thighDir, l1));
    anklePos = add(kneePos, mul(shinDir, l2));
    pole = splayPole(f, axis, side, limits);
    footArc = { axis, angle: plantedPart.footArc.angle * (1 - w) + tuckPart.footArc.angle * w };
    thighAngle = tuckPart.thighAngle * w;
    shinAngle = tuckPart.shinAngle * w;
  }

  const angDeg = (a, b) => Math.acos(clamp(dot(a, b) / (len(a) * len(b)), -1, 1)) / DEG;
  return {
    mode, thighDir, shinDir, kneePos, anklePos, footArc, heelLiftM,
    pole: pole || splayPole(f, axis, side, limits),
    kneeFlexDeg: angDeg(thighDir, shinDir),   // 0 = straight (matches the
    thighFlexDeg: angDeg(u0, thighDir),       // pose.debug legAngles gate)
    thighAngle, shinAngle,                    // tuck-branch hinge angles (rad)
  };
}

/**
 * Both legs of one rig for one frame.
 *   legs: { left: {hip,knee,ankle}, right: {hip,knee,ankle} }  (missing side
 *         -> that side is null; never throws — rigs may lack bones)
 * Returns { left, right } (each a solveHopLeg result or null). Left keeps
 * full tuck, right flexes (1 - asym) of it: the ~10 % L/R difference the
 * contract asks for so a hop does not read mechanical.
 */
export function solveHopLegs({ legs, forward, hipsY, tuckFlexDeg = null,
                               blendW = null, limits = HOP_LEGS }) {
  const out = { left: null, right: null };
  if (!legs) return out;
  const scales = { left: 1, right: 1 - clamp(limits.asym, 0, 0.5) };
  for (const side of ['left', 'right']) {
    const leg = legs[side];
    if (!leg) continue;
    out[side] = solveHopLeg({ ...leg, forward, hipsY, side, tuckFlexDeg, blendW,
                              sideScale: scales[side], limits });
  }
  return out;
}