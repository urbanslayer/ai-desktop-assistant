// Dancing in WORLD space — the page stage layer for js/dance.js round D2
// (docs/DANCE.md "Round D2"). dance.js stays pure and emits ANATOMICAL
// magnitudes (elbow flexion rad, knee flexion rad, pelvis roll, raised-arm
// IK mode). This module turns those into bone writes against the LIVE rig,
// resolving every direction from measured geometry — never a per-rig Euler
// sign constant — so VRM 0.x rigs (mirrored arm/head/spine axes) land the
// same poses as the sample rig.
//
// THREE is injected (js/motion.js style) and there is no DOM: the same code
// runs in index.html and in the node tests (three is a devDependency), so
// what the tests prove is exactly what the page applies.
//
//   makeDanceRig(THREE, node)      rig data for rigs WITHOUT js/motion.js
//                                  (tests); the page passes motion.rig —
//                                  it already holds the same measurements.
//   applyHipsDrop(THREE, node, fwd, rad)   pelvis roll toward the free hip
//   applyDanceElbows(THREE, rig, node, flex)  forearm ride, every move
//   applyDanceArms(THREE, rig, node, mode, p, st)  raised-arm IK mode
//   applyDanceFingers(THREE, node, w, st)  open, spread fingers
// `st` is a per-instance scratch object ({ fingerRest, fingerGeo }) — create
// one per rig; it caches finger REST quaternions (to bring them home on fade
// out) and the measured hand geometry. The arm and finger solves themselves
// are stateless: no smoothing is carried across frames (docs D2 design rule).

import {
  solveTwoBoneIK, anatomicalPole, cross, dot, sub, add, mul, norm, dist,
} from './ik.js';

const DEG = Math.PI / 180;
const clamp = (v, lo, hi) => (v < lo ? lo : v > hi ? hi : v);

/**
 * Raised-arm IK mode tables (world-space, rig-relative units). Targets are
 * expressed around HEAD-LANDMARK positions and then re-projected onto a
 * chord that lands the elbow at betaDeg (see danceArmTargets) — that chord
 * solve is what makes "elbow ~90-100 deg AND hands beside the chin" true on
 * rigs with different arm/head proportions, with no per-rig constants.
 *   betaDeg  target elbow flexion the lateral offset is solved for
 *   latMinHw / latMaxHw  head-width band around the head centre (doc gate
 *            is 1-2 head-widths; the band keeps a safety margin)
 *   yHead    wrist height, head units relative to the head centre
 *            (chin convention: chin = head - 0.5*headLen)
 *   fwdHead  wrist forward offset, head units
 *   swayHw   how far the raised hands slide WITH the body sway (head units)
 *   wigYHw   per-side alternating raise/sink amplitude (head units)
 *   pole     world pole [outward, up, back] for the elbow bulge
 */
export const ARM_MODE_TARGETS = {
  hands_up_sway: {
    betaDeg: 105, latHw: 1.72, latMinHw: 1.30, latMaxHw: 1.93,
    // The reference look (hands beside the head, forearms UP) is what the
    // closed-form vertical-forearm placement in applyDanceArms solves for:
    // LAT and FORWARD come from this spec, the HEIGHT falls out of the
    // rig's own chord. wigY stays small — the flex drive (0.30 rad) is the
    // >= 0.25 rad/bar world elbow travel, a big vertical ride would tilt
    // the forearm past its 30 deg gate.
    upForearm: true,
    yHead: -0.38, fwdHead: 0.30,    fwdMaxHw: 0.45, swayHw: 0.16, wigYHw: 0.25, flexLeanComp: 0.13,
    pole: [0.5, -0.15, -0.25],
  },
  arm_wave: {
    // D2 backlog (unreachable): the move is out of the rotation (see
    // js/dance.js armWavePose); this table stays for the backlog round.
    // docs D2: "arms out to the sides at shoulder-to-head height, slow
    // wave" — anchored to the SHOULDER (not the head: the torso lean drags
    // a head-anchored target inside the midline gate, t=80.96 left hand
    // sat 1.20hw from the midline instead of out past the shoulder tip).
    // 0.55 head-lengths outside the shoulder joint at 1.55 above it puts
    // the hand past shoulder-tip + 0.5 head-widths from the midline with
    // a natural ~90 deg elbow; barely in front of the body (the reviewer
    // caught hands parked IN the chest). Direct chord placement.
    betaDeg: 100, latFrom: 'shoulder', latShHw: 0.70, latMinShHw: 0.62,
    latMaxShHw: 0.90, yShHw: 1.55, fwdHead: 0.15, swayHw: 0.12, wigYHw: 0.25,
    flexLeanComp: 0.13,
    pole: [0.60, -0.35, -0.55],
  },
};

/** Character-left unit for a measured horizontal forward [x,0,z]. */
export const leftUnit = (fwd) => norm(cross([0, 1, 0], fwd));

/**
 * Build the rig data the stage needs (the same quantities js/motion.js
 * measures at attach — rest world joint spots, segment lengths, head
 * landmarks, chin convention — from raw node accessors, for rigs that have
 * no motion instance (tests). `node(name)` resolves VRM normalized names.
 */
export function makeDanceRig(THREE, node, fwd) {
  const wp = (n) => {
    const o = node(n);
    if (!o) return null;
    const v = o.getWorldPosition(new THREE.Vector3());
    return [v.x, v.y, v.z];
  };
  const qwd = (n) => {
    const o = node(n);
    return o ? o.getWorldQuaternion(new THREE.Quaternion()).toArray() : null;
  };
  const arms = {};
  for (const side of ['right', 'left']) {
    const shoulder = wp(`${side}UpperArm`);
    const elbow = wp(`${side}LowerArm`);
    const wrist = wp(`${side}Hand`);
    if (!shoulder || !elbow || !wrist) continue;
    const l1 = dist(shoulder, elbow), l2 = dist(elbow, wrist);
    if (!(l1 > 0.02 && l2 > 0.02)) continue;
    const nrm = (a, b) => {
      const v = norm(sub(b, a));
      return len3(v) > 1e-6 ? v : [0, -1, 0];
    };
    arms[side] = {
      side, shoulder, elbow, wrist, l1, l2, len: l1 + l2,
      restDirUpper: nrm(shoulder, elbow), restDirLower: nrm(elbow, wrist),
      restWorldUpper: qwd(`${side}UpperArm`), restWorldLower: qwd(`${side}LowerArm`),
    };
  }
  const head = wp('head');
  if (!head) return null;
  const eL = wp('eyeLeft') || wp('leftEye');
  const eR = wp('eyeRight') || wp('rightEye');
  const neck = wp('neck') || wp('upperChest') || wp('chest');
  const headLen = eL && eR && dist(eL, eR) > 1e-4
    ? 2.3 * dist(eL, eR)
    : neck ? 1.3 * dist(head, neck) : 0.16;
  // sideSign from MEASURED shoulders: character-left is the direction the
  // LEFT shoulder sits from the right one (mirrored rigs flip with it).
  let sideSign = { left: 1, right: -1 };
  const sL = arms.left?.shoulder, sR = arms.right?.shoulder;
  if (sL && sR) {
    const lx = dot(sub(sL, sR), leftUnit(fwd));
    if (lx < 0) sideSign = { left: -1, right: 1 };   // rig maps left to -leftUnit
  }
  for (const side of ['right', 'left']) {
    if (arms[side]) arms[side].sideSign = sideSign[side];
  }
  return {
    arms, head, headLen, fwd,
    headTop: head[1] + 0.62 * headLen,
    chin: [head[0], head[1] - 0.5 * headLen, head[2] + 0.35 * headLen],
    chest: wp('chest') || wp('upperChest') || wp('spine'),
    shoulderWidth: Math.abs((sR?.[0] ?? 0) - (sL?.[0] ?? 0)) || 0.3,
  };
}

const len3 = (a) => Math.hypot(a[0], a[1], a[2]);

/**
 * World wrist targets + elbow poles for one raised-arm mode frame.
 * Lateral placement solves the chord that yields `betaDeg` of elbow
 * flexion, then clamps into the 1.10-1.85 head-width band so the doc gate
 * ("1-2 head-widths beside the head") holds wherever the arm/head ratio
 * puts the chord. `p` = {armSway, armWig:{y,z}} from dance.sample().
 */
export function danceArmTargets(rig, mode, p) {
  const spec = ARM_MODE_TARGETS[mode];
  if (!spec || !rig?.arms || !rig.head) return null;
  const hl = rig.headLen;
  const F = norm([rig.fwd[0], 0, rig.fwd[2]]);
  const L = leftUnit(F);
  const out = {};
  for (const side of ['right', 'left']) {
    const arm = rig.arms[side];
    if (!arm) continue;
    const s = arm.sideSign ?? (side === 'left' ? 1 : -1);
    const wigY = spec.wigYHw * (mode === 'arm_wave' ? (side === 'left' ? p.armWig.y : -p.armWig.y) : p.armWig.y);
    if (spec.latFrom === 'shoulder') {
      // shoulder-anchored modes (arm_wave): lateral/height measured from
      // the REST shoulder joint — the midline gate the reviewer set
      // (hands out past the shoulder tip) is a BODY reference, and the
      // torso lean would drag a head-anchored target back inside it.
      const latS = clamp(spec.latShHw + (p.armSway || 0) * spec.swayHw,
        spec.latMinShHw, spec.latMaxShHw);
      const yS = (spec.yShHw + wigY) * hl;
      let target = add(arm.shoulder, [0, yS, 0]);
      target = add(target, mul(L, s * latS * hl));
      target = add(target, mul(F, (spec.fwdHead || 0) * hl
        + (p.armWig.z * 0.6) * hl));
      const pole = add(add(mul(L, s * spec.pole[0]), [0, spec.pole[1], 0]),
        mul(F, -spec.pole[2]));
      out[side] = { target, pole };
      continue;
    }
    const y = rig.head[1] + (spec.yHead + wigY) * hl;
    const S = arm.shoulder;
    const beta = spec.betaDeg * DEG;
    let chord = Math.sqrt(Math.max(0,
      arm.l1 * arm.l1 + arm.l2 * arm.l2 - 2 * arm.l1 * arm.l2 * Math.cos(beta)));
    chord = clamp(chord, Math.abs(arm.l1 - arm.l2) * 1.2 + 0.02, arm.len * 0.97);
    // The ELBOW BAND is the hard world gate, so the chord sets the distance
    // first: hands sit at spec height, at spec.latHw head-widths from the
    // head axis (gate centre), and the FORWARD depth falls out of the rig's
    // own arm proportions (docs: 'slightly forward of the torso' — a long-
    // armed rig pushes them a little further out in front, never behind).
    const dy = y - S[1];
    let lat = clamp(spec.latHw * hl, spec.latMinHw * hl, spec.latMaxHw * hl);
    let fwdc = Math.sqrt(Math.max(0, chord * chord - dy * dy - lat * lat));
    const fwdMin = spec.fwdHead * hl;
    if (fwdc < fwdMin) {
      fwdc = fwdMin;
      lat = clamp(Math.sqrt(Math.max(0, chord * chord - dy * dy - fwdc * fwdc)),
        spec.latMinHw * hl, spec.latMaxHw * hl);
    }
    // Upper depth bound (docs: hands "slightly forward", NEVER in front of
    // the chest): a long-armed rig's chord otherwise puts the hand far in
    // FRONT of the face (Jahoda's forearms foreshortened into the camera),
    // so cap the depth and let the LATERAL absorb the chord instead.
    const fwdMax = (spec.fwdMaxHw ?? 0.6) * hl;
    if (fwdc > fwdMax) {
      fwdc = fwdMax;
      lat = clamp(Math.sqrt(Math.max(0, chord * chord - dy * dy - fwdc * fwdc)),
        spec.latMinHw * hl, spec.latMaxHw * hl);
    }
    fwdc += (p.armWig.z * 0.6) * hl;
    // lateral measured from the HEAD CENTRE (the gate's own reference);
    // the sway slides both hands together with the body, and the SUM is
    // clamped into the band (outward sway saturates instead of leaving it).
    const latWorld = s * lat + (p.armSway || 0) * spec.swayHw;
    const lo = s > 0 ? spec.latMinHw : -spec.latMaxHw;
    const hi = s > 0 ? spec.latMaxHw : -spec.latMinHw;
    let target = add(rig.head, [0, y - rig.head[1], 0]);
    target = add(target, mul(L, clamp(latWorld, lo, hi) * hl));
    target = add(target, mul(F, fwdc));
    const pole = add(add(mul(L, s * spec.pole[0]), [0, spec.pole[1], 0]),
      mul(F, -spec.pole[2]));
    out[side] = { target, pole };
  }
  return Object.keys(out).length ? out : null;
}

/**
 * Fold the forearm about the SOLVED elbow's anatomical hinge (fold-the-
 * hand-forward side, chosen by which rotation drives the wrist toward the
 * measured forward — rig-axis free). Returns the flexed target, or the
 * input when the geometry is degenerate.
 */
function flexTargetAroundHinge(arm, E, target, flexRad, F) {
  if (!flexRad || Math.abs(flexRad) < 1e-4 || !E) return target;
  const dUp = norm(sub(E, arm.shoulder));
  const pole = anatomicalPole(dUp, F, [0, 1, 0], 'elbow');
  const axis = norm(cross(dUp, pole));
  if (len3(axis) < 1e-6) return target;
  const v = sub(target, E);
  // pick the rotation of |flexRad| about `axis` that moves v most forward
  const rot = (ang) => {
    const c = Math.cos(ang), s = Math.sin(ang);
    const k = cross(axis, v);
    return add(add(add(mul(v, c), mul(k, s)),
      mul(axis, dot(axis, v) * (1 - c))), E);
  };
  const a = rot(flexRad), b = rot(-flexRad);
  return dot(sub(a, E), F) >= dot(sub(b, E), F) ? a : b;
}

/**
 * Drive the raised-arm IK mode (hands_up_sway / arm_wave): resolve the
 * world wrist target for the mode frame, bake the beat's elbow-flexion
 * ride around the solved hinge, solve shoulder->elbow->wrist, orient both
 * bones by the minimal arc from their REST directions pre-multiplied onto
 * the rest WORLD quaternions (the ik.js/gestures rule — VRM0/VRM1 axis
 * conventions never enter), and slerp from the CURRENT pose (which still
 * carries the move's eulers and the forearm ride) by the mode weight.
 * Fully STATELESS per frame: the target is a pure function of the rest
 * landmarks and this frame's sample (the scheduler fades armW through the
 * crossfade, and big-arm modes never play back-to-back, so no target-side
 * smoothing/filter is carried across frames — history in the target space
 * is what made the raised pose depend on the past).
 */
export function applyDanceArms(THREE, rig, node, mode, p, st) {
  const w = clamp(p.armW || 0, 0, 1);
  if (!rig?.arms) return false;
  if (w <= 1e-3) return false;
  const raw = danceArmTargets(rig, mode, { armSway: p.armSway || 0, armWig: { y: 0, z: 0 } });
  if (!raw) return false;
  // Hands ride THIS frame's head, not the attach-time rest head: the
  // groove's sway moves the head laterally and the docs lat gate ("1-2
  // head-widths from the head centre") is measured against the live head.
  // Pure function of the same sample => the solve stays stateless. The
  // target is then capped at the LIVE shoulder's reach below: the torso is
  // not rigid (hips shift, upper body counter-bends), so an uncapped
  // head-anchored target can exceed what the arm spans — the IK would land
  // the wrist SHORT of the target and outside the lat band again.
  const headN = node('head');
  if (headN && rig.head) {
    const hp = headN.getWorldPosition(new THREE.Vector3()).toArray();
    const hD = [hp[0] - rig.head[0], hp[1] - rig.head[1], hp[2] - rig.head[2]];
    for (const side of ['right', 'left']) {
      if (raw[side]) raw[side].target = add(raw[side].target, hD);
    }
  }
  const F = norm([rig.fwd[0], 0, rig.fwd[2]]);
  let headLive = rig.head ? [...rig.head] : null;
  if (headN && rig.head) headLive = headN.getWorldPosition(new THREE.Vector3()).toArray();
  const solved = {};
  if (st) { st.latCapHW = 0; st.bandBudget = {}; }
  const wig = p.armWig || { y: 0, z: 0 };
  for (const side of ['right', 'left']) {
    const arm = rig.arms[side], t = raw[side];
    if (!arm || !t || !arm.restWorldUpper || !arm.restWorldLower) continue;
    const upN = node(`${side}UpperArm`), loN = node(`${side}LowerArm`);
    if (!upN || !loN) continue;
    // the live shoulder, not the attach-time one: this frame's spine/hips
    // eulers and the pelvis roll already moved it (same rule as gestures)
    const S = upN.getWorldPosition(new THREE.Vector3()).toArray();
    // the ON-BEAT wiggle rides on top of the exact target (it IS the beat
    // signal — smoothing would eat the >= 0.25 rad/bar elbow travel the
    // docs gate measures in the world).
    const spec = ARM_MODE_TARGETS[mode];
    const wigY = spec.wigYHw * (mode === 'arm_wave'
      ? (side === 'left' ? wig.y : -wig.y) : wig.y);
    const finalT0 = add(add(t.target, [0, wigY * rig.headLen, 0]),
      mul(F, (wig.z || 0) * 0.6 * rig.headLen));
    // docs D2 reference look, closed form (upForearm modes): choose the
    // hand's HEIGHT per rig so the solved forearm comes out vertical. With
    // the outward offset o (from the LIVE shoulder) and depth f given, the
    // elbow interior at spec.betaDeg fixes the chord d0; the two-bone IK
    // puts the elbow x1 along the chord + h perpendicular to it, and the
    // forearm is exactly vertical when u = o*(d0-x1)/h. Combined with
    // o^2 + u^2 + f^2 = d0^2 this is closed-form. The flex drive then folds
    // the forearm forward by <=0.30 rad (its 30 deg land inside the gate),
    // and o stays inside the 1-2 head-width band about the LIVE head.
    const hl = rig.headLen;
    const sgnS = arm.sideSign ?? (side === 'left' ? 1 : -1);
    const flexR = Math.abs((p.elbowFlex || 0)[side] || 0);
    // outward lean-comp actually applied this frame (upForearm zeroes it
    // when the fold is tilt-capped away; other modes always ride it)
    let compNow = (spec.flexLeanComp || 0) * arm.l2;
    let raisedT0 = finalT0;
    if (spec.upForearm) {
      const Lh = mul(leftUnit(F), sgnS);            // outward unit, this side
      const f = Math.max(0, dot(sub(finalT0, S), F));
      const beta = spec.betaDeg * Math.PI / 180;
      const d0 = Math.sqrt(Math.max(1e-6, arm.l1 * arm.l1 + arm.l2 * arm.l2
        - 2 * arm.l1 * arm.l2 * Math.cos(beta)));
      const x1 = (arm.l1 * arm.l1 - arm.l2 * arm.l2 + d0 * d0) / (2 * d0);
      const h = Math.sqrt(Math.max(1e-6, arm.l1 * arm.l1 - x1 * x1));
      const k = (d0 - x1) / h;
      let oM = Math.sqrt(Math.max(0, (d0 * d0 - f * f) / (1 + k * k)));
      // sway slides the (still-vertical) hand with the body: u = o*k is
      // linear in o, so the forearm keeps its solved tilt.
      oM += (p.armSway || 0) * spec.swayHw * hl * sgnS;
      oM = Math.max(0.2 * hl, oM);
      const latLS = dot(sub(S, headLive), leftUnit(F)); // shoulder lat, world-L
      // the world lat gate is 1-2 head-widths (+0.1 tol) about the FINAL
      // head; later stage steps (the groove eulers and the head sway that
      // rides after arm placement) slide the hand up to ~0.15hw relative
      // to the head, so place inside a 1.80hw sub-band and ride in band.
      const latCap = Math.min(spec.latMaxHw, 1.93) * hl;
      const limL = sgnS > 0 ? latCap : -latCap;
      // hand height cap: at the EYES (docs: between shoulder and head
      // height). The head bone sits at the neck joint, eyes ≈ +0.44 hl.
      const capY = (headLive[1] + 0.44 * hl) - S[1];
      // RIG-AWARE lat ceiling: with long arms relative to the head
      // (VRM 0.x realistic proportions), holding elbow >= 70 deg AFTER
      // the beat flex (base interior >= 85 deg -> chord floor cd(85)) and
      // the hand at/below eye height FORCES the hand wider than 2 head-
      // widths — for a 3.2-head-reach rig, ~2.3hw is the math, not a bug.
      // Export the true ceiling so the gates grade the rig's own physics.
      const cdE = (deg) => Math.sqrt(Math.max(0, arm.l1 * arm.l1 + arm.l2 * arm.l2
        - 2 * arm.l1 * arm.l2 * Math.cos(deg * Math.PI / 180)));
      const oNeed = Math.sqrt(Math.max(0, cdE(85) ** 2 - capY * capY - f * f));
      // The outward lean-comp exists only so the fold does not swing the
      // forearm past vertical; where the tilt estimate says the fold is
      // going to be capped to nothing anyway, drop the comp and hand its
      // lateral budget back to the sway (2-pass: comp affects the band).
      const comp0 = (spec.flexLeanComp || 0) * arm.l2;
      const bandFor = (c) => (limL - latLS - sgnS * c) / sgnS;
      const o0 = Math.max(Math.min(oM, bandFor(comp0)), oNeed);
      const tiltEst = Math.atan2(o0,
        Math.max(0.05 * hl, Math.min(o0 * k, capY))) * 57.29577951308232;
      const comp = tiltEst < 22 ? comp0 : 0;
      compNow = comp;
      const oEff = Math.max(Math.min(oM, bandFor(comp)), oNeed);
      const oBand = bandFor(comp);
      if (st) {
        st.latCapHW = Math.max(st.latCapHW || 0,
          latLS / hl + oEff / hl + 0.25 + (spec.swayHw || 0));
        st.bandBudget[side] = oEff + comp;
      }
      if (oEff > oBand || oEff !== oM) {        // ceiling/band beats tilt
        raisedT0 = add(add(add(S, mul(Lh, oEff)),
          [0, Math.min(Math.max(0.3 * hl * hl, oEff * k * oEff * k), capY * capY) ** 0.5, 0]),
        mul(F, f));
      } else {
        raisedT0 = add(add(add(S, mul(Lh, oM)), [0, oM * k, 0]), mul(F, f));
      }
      // never above the eyes (docs: hand between shoulder and eye height)
      const cap = capY;
      const rel = sub(raisedT0, S);
      if (rel[1] > cap) {
        const o2 = Math.sqrt(Math.max(0.05 * hl * hl,
          d0 * d0 - cap * cap - f * f));
        raisedT0 = add(add(add(S, mul(Lh, Math.max(o2, oNeed))), [0, cap, 0]), mul(F, f));
      }
    }
    // If the head-anchored target is out of THIS arm's span, pull it back
    // toward the head axis: solveTwoBoneIK ray-clamps unreachable targets,
    // which would leave the wrist laterally OUTSIDE the 1-2 head-width docs
    // band (the torso counter-bend puts the head a little past the
    // shoulder's reach cone on short-armed rigs). Pulling the target in
    // laterally instead keeps the IK landing exactly on it, inside the band.
    const maxR = (arm.l1 + arm.l2) * 0.97;
    const pullToReach = (target) => {
      const v = sub(target, S);
      if (Math.hypot(...v) <= maxR) return target;
      const pullH = mul(leftUnit(F), -sgnS);      // toward the head axis
      const c = dot(v, pullH);
      const disc = c * c - (dot(v, v) - maxR * maxR);
      return disc >= 0 ? add(target, mul(pullH, -c - Math.sqrt(disc))) : target;
    };
    // (flexR hoisted above the upForearm block for the chord floor)
    // Beat flexion folds the forearm INWARD by up to the drive amplitude;
    // bias the base pose a CONSTANT half-amplitude outward so the forearm
    // straddles vertical (never leaning past the 30 deg docs gate) while
    // the fold itself stays free to travel the world elbow angle. A
    // per-frame compensation would open the IK base angle exactly as much
    // as the fold closes it and kill the travel gate.
    let finalT = pullToReach(raisedT0);
    if (compNow > 1e-6) {
      finalT = add(finalT, mul(leftUnit(F), sgnS * compNow));
    }
    // Flexion happens AFTER the solve as a LowerArm rotation about the
    // hinge (like the forearm ride), so clamp the BASE pose chord so the
    // elbow interior angle stays inside [72 + flex, 118] deg BEFORE flex:
    // the flex drive then lands the FINAL angle inside the docs 70-120 deg
    // band. (The old flex-the-target-then-re-solve path ray-clamped and
    // radially amplified the flexed chord: it drove the hand forward and
    // out of the lat band — the Jahoda "forearms point forward" failure.)
    const chordClamp = (target) => {
      const v = sub(target, S);
      const d = Math.hypot(...v);
      if (d < 1e-6) return target;
      const cd = (deg) => Math.sqrt(Math.max(0, arm.l1 * arm.l1 + arm.l2 * arm.l2
        - 2 * arm.l1 * arm.l2 * Math.cos(deg * Math.PI / 180)));
      const lo = cd(72 + flexR * 57.29577951308232 + 1);
      const hi = cd(118);
      return (d < lo || d > hi) ? add(S, mul(v, clamp(d, lo, hi) / d)) : target;
    };
    let askT = chordClamp(finalT);
    // The chord floor inflates radially about the shoulder — on tight-lat
    // frames (head swayed toward the raised shoulder) that re-amplifies
    // lateral past the band. Re-clamp ONLY the lateral to the exported
    // budget and pay the chord back on u (vertical), never on lat.
    if (spec.upForearm && st && st.bandBudget && st.bandBudget[side] != null) {
      const Lv = leftUnit(F);
      const vC = sub(askT, S);
      const fC = Math.max(0, dot(vC, F));
      const latC = dot(vC, Lv) * sgnS;
      const bud = st.bandBudget[side];
      if (latC > bud + 1e-6) {
        const uN = Math.sqrt(Math.max((0.3 * hl) ** 2,
          dot(vC, vC) - bud * bud - fC * fC));
        askT = add(add(add(S, mul(Lv, sgnS * bud)), [0, uN, 0]), mul(F, fC));
      }
    }
    const sol = solveTwoBoneIK(S, askT, arm.l1, arm.l2, t.pole, { maxFlexDeg: 145 });
    if (!sol) continue;
    solved[side] = sol;
    // QA breadcrumb: what this frame actually asked the IK for (capture
    // harness compares these against the live post-groove bone positions).
    if (st) {
      st.lastArm = st.lastArm || {};
      st.lastArm[side] = {
        S, tgt: askT,
        W: [S[0] + sol.dirUpper[0] * arm.l1 + sol.dirLower[0] * arm.l2,
            S[1] + sol.dirUpper[1] * arm.l1 + sol.dirLower[1] * arm.l2,
            S[2] + sol.dirUpper[2] * arm.l1 + sol.dirLower[2] * arm.l2],
        E: [S[0] + sol.dirUpper[0] * arm.l1, S[1] + sol.dirUpper[1] * arm.l1,
            S[2] + sol.dirUpper[2] * arm.l1],
      };
    }
    const qU = new THREE.Quaternion().setFromUnitVectors(
      new THREE.Vector3().fromArray(arm.restDirUpper),
      new THREE.Vector3().fromArray(sol.dirUpper));
    const qWorldU = qU.multiply(new THREE.Quaternion().fromArray(arm.restWorldUpper));
    // the beat flexion: REAL elbow flexion — rotate the forearm inside the
    // shoulder-elbow-wrist plane so the world interior angle decreases by
    // exactly the drive (>= 0.25 rad/bar travel gate). Folding "forward"
    // instead is a first-order NO-OP for the interior angle when the arm
    // is raised (u ≈ parallel to that hinge), and the sideways-sliding
    // versions moved the wrist off the solved point through the lat gate.
    // The fold side that decreases the interior angle is flexion on any
    // rig's conventions; the wrist rides inward toward the head.
    let dirLowerF = sol.dirLower;
    // Flexion folds the RAISED forearm AWAY from vertical (rotating the
    // forearm toward the inward-leaning upper arm swings it outward), so
    // cap the fold by the solved forearm's tilt margin — tight-lat frames
    // lose the fold instead of breaking the 30 deg docs forearm gate.
    let flexUse = flexR;
    if (spec.upForearm) {
      const tilt0 = Math.acos(Math.min(1, Math.abs(sol.dirLower[1]))) * 57.29577951308232;
      flexUse = Math.min(flexR, Math.max(0, (31 - tilt0) * Math.PI / 180));
    }
    if (flexUse > 1e-4) {
      const E = sol.elbow;
      const u = norm(sub(S, E));
      const v = norm(sub(sol.wrist, E));
      const dUp = norm(sol.dirUpper);
      const dLo = norm(sol.dirLower);
      let axis = norm(cross(u, v));
      if (len3(axis) < 0.2) {                    // straight-arm fallback
        const pole = anatomicalPole(dUp, F, [0, 1, 0], 'elbow');
        axis = norm(cross(dUp, pole));
      }
      if (len3(axis) > 1e-6) {
        const rot = (sgn) => new THREE.Vector3().fromArray(v).applyQuaternion(
          new THREE.Quaternion().setFromAxisAngle(
            new THREE.Vector3(axis[0], axis[1], axis[2]), sgn * flexUse));
        const p = rot(1).toArray(), m = rot(-1).toArray();
        // flexion: the sign that DECREASES the interior angle (swings the
        // wrist toward the upper arm) — keeps the elbow inside the docs
        // 70-120 band from the 105 deg base and moves the world elbow
        // angle by exactly the drive.
        dirLowerF = norm(dot(p, u) >= dot(m, u) ? p : m);
      }
    }
    const qL = new THREE.Quaternion().setFromUnitVectors(
      new THREE.Vector3().fromArray(arm.restDirLower),
      new THREE.Vector3().fromArray(dirLowerF));
    const qWorldL = qL.multiply(new THREE.Quaternion().fromArray(arm.restWorldLower));
    const parentQ = upN.parent
      ? upN.parent.getWorldQuaternion(new THREE.Quaternion()) : new THREE.Quaternion();
    const localU = parentQ.invert().multiply(qWorldU);
    const localL = qWorldU.clone().invert().multiply(qWorldL);
    upN.quaternion.copy(upN.quaternion.clone().slerp(localU, w));
    loN.quaternion.copy(loN.quaternion.clone().slerp(localL, w));
  }
  return true;
}

/**
 * The forearm ride for EVERY move (and the gentle-mode fallback when the
 * raised-arm mode drops out): rotate the LowerArm bone about its elbow's
 * anatomical hinge in world space. The fold direction is measured, not
 * assumed: the sign that drives the wrist toward the rig's measured
 * forward is the flexion, on any rig's axis conventions.
 */
export function applyDanceElbows(THREE, rig, node, flex) {
  if (!rig?.arms || !flex) return false;
  const F = norm([rig.fwd[0], 0, rig.fwd[2]]);
  let any = false;
  for (const side of ['right', 'left']) {
    const r = +flex[side] || 0;
    const arm = rig.arms[side];
    const upN = node(`${side}UpperArm`), loN = node(`${side}LowerArm`),
      handN = node(`${side}Hand`);
    if (Math.abs(r) < 1e-4 || !arm || !upN || !loN || !handN) continue;
    const S = upN.getWorldPosition(new THREE.Vector3()).toArray();
    const E = loN.getWorldPosition(new THREE.Vector3()).toArray();
    const W = handN.getWorldPosition(new THREE.Vector3()).toArray();
    if (dist(S, E) < 1e-4) continue;
    const folded = flexTargetAroundHinge({ shoulder: S }, E, W, r, F);
    const v = sub(folded, E), v0 = sub(W, E);
    // the SAME rotation about the hinge that took W -> folded, applied to
    // the bone: world = R * worldRest(current), local = parent^-1 * world
    const dUp = norm(sub(E, S));
    const pole = anatomicalPole(dUp, F, [0, 1, 0], 'elbow');
    const axis = norm(cross(dUp, pole));
    if (len3(axis) < 1e-6) continue;
    const ang = Math.atan2(dot(cross(v0, v), axis), dot(v0, v));
    if (Math.abs(ang) < 1e-5) continue;
    const worldQ = new THREE.Quaternion()
      .setFromAxisAngle(new THREE.Vector3(axis[0], axis[1], axis[2]), ang)
      .multiply(loN.getWorldQuaternion(new THREE.Quaternion()));
    const parentQ = loN.parent
      ? loN.parent.getWorldQuaternion(new THREE.Quaternion()) : new THREE.Quaternion();
    loN.quaternion.copy(parentQ.invert().multiply(worldQ));
    any = true;
  }
  return any;
}

const FINGERS = ['Index', 'Middle', 'Ring', 'Pinky', 'Thumb'];
/**
 * VRM normalized names use Little for the pinky; older/MMD-derived maps use
 * Pinky. Resolve whichever this rig actually exposes (fixture rigs included).
 */
const FINGER_NAMES = { Pinky: ['Pinky', 'Little'], Little: ['Little', 'Pinky'] };
/**
 * Nominal fan slot of each finger about the palm normal for the open-hand
 * look (docs/DANCE.md D2 item 5, "open hands, fingers spread"): ~10 deg
 * between neighbours, fanning out from the middle finger. The thumb sits on
 * the index side of the palm, so it continues past the index and opens away
 * from it.
 */
const FAN_SLOT = { Thumb: -2.5, Index: -1.5, Middle: -0.5, Ring: 0.5, Pinky: 1.5 };
const FAN_STEP = 10 * DEG;

/**
 * Measure one hand ONCE, in the HAND bone's own local frame: finger-bone
 * positions are only ever written by applyDanceFingers, so hand-local rest
 * geometry is invariant — every axis and angle below is derived from each
 * rig's REST bone positions (no per-rig or VRM0/VRM1 sign constant), and
 * the live frame is re-derived from the hand bone's world quaternion each
 * frame so the spread rides the arm IK.
 *
 * Per complete chain (Proximal + Intermediate [+ Distal]) it caches:
 *   d0/d1   rest segment directions (P->I, I->D), hand-local
 *   t       the straighten target (whole chain aligned along it: rotating
 *           each segment onto t removes the rig's rest curl)
 *   q0      rest LOCAL quaternions (also cached into st.fingerRest for the
 *           exact fade-out restore — nothing else owns these bones)
 *   straightLocal  whether this rig's local rotations are pure joint
 *           rotations (the Intermediate bone's rest relative frame equals
 *           the world arc between the measured d0/d1): when it is, the
 *           Distal bone's local identity is its un-curled frame and the
 *           unmeasurable DIP curl can be dropped without guessing an axis;
 *           when it is not, Distal just rides its parent's correction.
 * Plus the palm normal (cross of indexRoot->littleRoot and wrist->middleRoot,
 * sign flipped so it points OUT of the palm — a resting finger's curl
 * deflects its next segment toward the palm, so the mean of (d1-d0) along the
 * normal is negative once it faces away from the palm) and the fan sign that
 * widens the angle between the outermost straighten directions.
 */
function measureHandFingers(THREE, node, side, st) {
  const handN = node(`${side}Hand`);
  if (!handN) return null;
  const hw = handN.getWorldPosition(new THREE.Vector3());
  const inv = handN.getWorldQuaternion(new THREE.Quaternion()).invert();
  const lp = (b) => {
    const n = node(`${side}${b}`);
    if (!n) return null;
    return n.getWorldPosition(new THREE.Vector3()).sub(hw).applyQuaternion(inv);
  };
  const wrist = new THREE.Vector3();
  const roots = {};
  const chains = [];
  for (const f of FINGERS) {
    const fname = (FINGER_NAMES[f] || [f]).find((c) => node(`${side}${c}Proximal`)) || f;
    const P = lp(`${fname}Proximal`), I = lp(`${fname}Intermediate`), D = lp(`${fname}Distal`);
    if (P) roots[f] = P;
    if (!P || !I) continue;                 // chain too short to measure
    const d0 = I.clone().sub(P);
    if (d0.lengthSq() <= 1e-10) continue;
    const d1 = D && D.clone().sub(I).lengthSq() > 1e-10 ? D.clone().sub(I) : null;
    // straighten target = the finger's own KNUCKLE RAY (wrist -> proximal,
    // the direction the hand naturally extends this finger along): rotating
    // every segment onto it removes the rig's rest curl AND opens the
    // chain out of the fist along the ray the spread gate measures.
    const ray = P.clone().sub(wrist);
    const t = ray.lengthSq() > 1e-8 ? ray.normalize() : d0.clone().normalize();
    const q0 = {};
    for (const b of ['Proximal', 'Intermediate', 'Distal']) {
      const n = node(`${side}${fname}${b}`);
      if (!n) continue;
      q0[b] = n.quaternion.clone();
      if (!st.fingerRest.has(`${side}${fname}${b}`)) {
        st.fingerRest.set(`${side}${fname}${b}`, n.quaternion.clone());
      }
    }
    // convention check (see header): rest relative frame vs measured arc
    let straightLocal = false;
    if (d1) {
      const pN = node(`${side}${fname}Proximal`), iN = node(`${side}${fname}Intermediate`);
      const rel = pN.getWorldQuaternion(new THREE.Quaternion()).invert()
        .multiply(iN.getWorldQuaternion(new THREE.Quaternion()));
      const obs = new THREE.Quaternion().setFromUnitVectors(
        d0.clone().normalize(), d1.clone().normalize());
      straightLocal = rel.angleTo(obs) < 25 * DEG;
    }
    chains.push({ finger: f, name: fname, d0, d1, t: t.normalize(), q0, straightLocal });
  }
  if (!chains.length) return null;
  // palm normal (hand-local): cross(indexRoot->littleRoot, wrist->middleRoot)
  const pickRoot = (want, alt) => roots[want] || roots[alt] || null;
  const aR = pickRoot('Index', 'Middle');
  const bR = pickRoot('Pinky', 'Ring');
  const mR = roots.Middle || roots.Ring || roots.Index;
  if (!aR || !bR || !mR || aR === bR) return null;
  const normal = bR.clone().sub(aR).cross(mR.clone().sub(wrist));
  if (normal.lengthSq() <= 1e-12) return null;
  normal.normalize();
  // sign so the normal points OUT OF THE PALM: an uncurling finger sweeps
  // toward the palm side, so each chain's rest d0 sits displaced from its
  // straight knuckle ray TOWARD the palm; the majority vote of (d0_hat -
  // ray) over all chains fixes the sign (measured, no per-rig constant).
  let vote = 0;
  for (const c of chains) vote += Math.sign(c.d0.clone().normalize().sub(c.t).dot(normal));
  if (vote < 0) normal.negate();
  // fan sign: probe both directions on the outermost two chains' straighten
  // dirs and keep the one that WIDENS their angle (fingers apart, not across)
  let fanSign = 1;
  if (chains.length >= 2) {
    const bySlot = [...chains].sort((x, y) => FAN_SLOT[x.finger] - FAN_SLOT[y.finger]);
    const lo = bySlot[0], hi = bySlot[bySlot.length - 1];
    const rot = (v, slot, sgn) => v.clone().applyQuaternion(
      new THREE.Quaternion().setFromAxisAngle(normal, sgn * slot * FAN_STEP));
    const ang = (sgn) => rot(lo.t, FAN_SLOT[lo.finger], sgn)
      .angleTo(rot(hi.t, FAN_SLOT[hi.finger], sgn));
    fanSign = ang(1) >= ang(-1) ? 1 : -1;
  }
  // D2.1 palm-SIDE normal from the finger CURL (docs/DANCE.md "D2.1 live
  // fix"): fingers bend TOWARD the palm, so hingeAxis x EXTEND-axis points
  // OUT of the palm by construction — hingeAxis from the measured d0->d1
  // arc, EXTEND-axis from the chain's knuckle ray (the same straighten
  // target the finger solve uses, which by design removes the rest curl).
  // (ax x d0 would carry the rest curl angle itself — off the true palm
  // normal by the curl, measured 54 deg on the test rig.) Unlike the
  // ray-vote this survives flat-handed rigs (roots colinear: the raw cross
  // points along the fingers, and with a hand origin sitting in the
  // knuckle plane the vote ties 0 — jahoda — or votes confidently wrong —
  // furina; both measured in capture). Kept SEPARATE from `normal`: the fan
  // solve is tuned around `normal` and the approved D2 spread. Null when
  // fewer than 2 chains show a real two-segment arc.
  const curlNs = [];
  for (const c of chains) {
    if (!c.d1) continue;
    const ax = c.d0.clone().normalize().cross(c.d1.clone().normalize());
    if (ax.lengthSq() < 1e-8) continue;          // straight: no curl to read
    ax.normalize();
    const nC = ax.cross(c.t);                    // palm side of the hinge
    if (nC.lengthSq() > 1e-6) curlNs.push(nC.normalize());
  }
  let curlPalm = null;
  if (curlNs.length >= 2) {
    curlPalm = curlNs.reduce((a, v) => a.add(v));
    if (curlPalm.lengthSq() > 0.25) curlPalm.normalize();
    else curlPalm = null;                        // chains disagree
  }
  // roots + the palm normals also feed applyDanceHandTwist (the
  // D2.1 palm-out twist). Proximal bones are children of the hand at FIXED
  // local offsets, so hand-local root positions are invariant under both the
  // hand rotation and the finger pose — safe to cache and read every frame.
  return { chains, normal, fanSign, roots, vote, curlPalm };
}

/**
 * D2.1 palm-out twist (docs/DANCE.md "D2.1 live fix"): the raised-arm IK
 * orientates the forearm with a MINIMAL ARC, which leaves the roll about the
 * forearm axis whatever the rest frame happened to carry — on every live rig
 * reviewed the hands come up the wrong way round (backs of the hands to the
 * viewer, thumbs away from the head). This adds the pronation/supination the
 * pose needs, per frame and STATELESSLY, from the same rest hand geometry
 * the finger solve measures (ray-voted palm normal, thumb side from the
 * thumb root — no per-rig or VRM0/VRM1 sign constants):
 *
 *   target azimuth = the rig's measured landmark forward (rig.fwd, never a
 *   scene quaternion). Decompose the live palm normal and F about the live
 *   forearm axis; twist is the signed angle carrying one onto the other
 *   about that axis. Where the palm normal sits ON the forearm axis
 *   (twist cannot observe it), the thumb side steers toward the body
 *   midline instead.
 *
 * The angle splits HALF onto the LowerArm roll and HALF onto the Hand roll
 * (so no single bone twists past ~90 deg — Jahoda's gauntlets and Furina's
 * sleeves skin across both joints), each blended from the current pose by
 * the arm weight `w`; at w -> 0 nothing is written (arm bones belong to the
 * arm solve / motion's exact-rest reset). The caller must have updated the
 * world matrices after applyDanceArms, and must call this BEFORE
 * applyDanceFingers so the ray-vote measures the rest hand.
 */
export function applyDanceHandTwist(THREE, rig, node, w, st) {
  const ww = clamp(w || 0, 0, 1);
  if (!rig?.arms || !st || ww <= 1e-3) return false;
  if (!st.fingerRest) st.fingerRest = new Map();
  if (!st.fingerGeo) st.fingerGeo = new Map();
  const F = norm([rig.fwd[0], 0, rig.fwd[2]]);
  const Lv = leftUnit(F);
  let any = false;
  for (const side of ['right', 'left']) {
    const arm = rig.arms[side];
    const loN = node(`${side}LowerArm`), handN = node(`${side}Hand`);
    if (!arm || !loN || !handN) continue;
    if (!st.lastTwist) st.lastTwist = {};
    st.lastTwist[side] = 0;                      // fresh per frame (QA reads)
    if (!st.fingerGeo.has(side)) {
      st.fingerGeo.set(side, measureHandFingers(THREE, node, side, st));
    }
    const geo = st.fingerGeo.get(side);
    if (!geo) continue;                          // no fingers: keep rest hand
    const E = loN.getWorldPosition(new THREE.Vector3());
    const W = handN.getWorldPosition(new THREE.Vector3());
    const a = W.sub(E);
    if (a.lengthSq() < 1e-10) continue;
    a.normalize();                               // live forearm axis (up)
    const qh = handN.getWorldQuaternion(new THREE.Quaternion());
    const sgnS = arm.sideSign ?? (side === 'left' ? 1 : -1);
    // palm-side normal: the curl-derived one when the geometry supports it
    // (robust on flat-handed rigs), else the ray-voted rest normal.
    const palmN0 = geo.curlPalm || geo.normal;
    let palmN = palmN0;
    if (!geo.curlPalm && !(geo.vote ?? 0)) {
      // Ray-vote tied at 0 and no curl: the normal's SIGN is unknown. A real
      // hand satisfies palmN . (thumbVec x fingerVec) with sign -sideSign
      // (left hand -1, right +1 — the mirror flips it), so the thumb/finger
      // tips fix the side without any per-rig constant.
      const endOfT = (base) => {
        for (const sfx of ['Distal', 'Intermediate', 'Proximal']) {
          const n2 = node(`${side}${base}${sfx}`);
          if (n2) return n2.getWorldPosition(new THREE.Vector3()).sub(W);
        }
        return null;
      };
      const tV = endOfT('Thumb');
      const fV = endOfT('Middle') || endOfT('Ring') || endOfT('Index');
      if (tV && fV) {
        const nw = palmN0.clone().applyQuaternion(qh);
        const tri = tV.clone().cross(fV).dot(nw);
        // world-frame invariant for real hands: sign = -sideSign.
        if (Math.abs(tri) > 1e-6 && Math.sign(tri) === sgnS) palmN = palmN0.clone().negate();
      }
    }
    const perp = (v) => v.sub(a.clone().multiplyScalar(v.dot(a)));
    // primary: roll the (curl/ray-derived) palm normal onto the measured forward
    let from = perp(palmN.clone().applyQuaternion(qh));
    let to = perp(new THREE.Vector3(F[0], F[1], F[2]));
    const mR = geo.roots?.Middle || geo.roots?.Ring || geo.roots?.Index;
    const tR = geo.roots?.Thumb || null;
    if (from.lengthSq() < 0.02 && tR && mR) {
      // palm normal along the forearm axis: twist cannot see it — steer the
      // thumb side (thumb root from the middle root) toward the midline
      const Tw = tR.clone().sub(mR).applyQuaternion(qh);
      from = perp(Tw);
      to = perp(new THREE.Vector3(-sgnS * Lv[0], 0, -sgnS * Lv[2]));
    }
    if (from.lengthSq() < 1e-8 || to.lengthSq() < 1e-8) continue;
    from.normalize(); to.normalize();
    // D2.1 DIAG (capture-time): is the ray-voted cached normal anatomically
    // the PALM side? The triple product (wrist->thumbTip) .
    // ((wrist->middleTip) x normal) has a fixed sign per handedness; compare
    // it against the side's rest sideSign. vote = the measure-time ray-vote
    // tally. Read back per raised frame through qa.d2.sides[side].twistDbg.
    if (!st.twistDbg) st.twistDbg = {};
    {
      const chOf = (want, alts) => geo.chains.find((c) => c.finger === want)
        || (alts || []).map((a) => geo.chains.find((c) => c.finger === a))
          .find(Boolean) || null;
      const tC = chOf('Thumb'), mC = chOf('Middle', ['Ring', 'Index']);
      const hw2 = handN.getWorldPosition(new THREE.Vector3());
      const inv2 = handN.getWorldQuaternion(new THREE.Quaternion()).invert();
      const tipOf = (c) => {
        if (!c) return null;
        for (const sfx of ['Distal', 'Intermediate', 'Proximal']) {
          const n2 = node(`${side}${c.name}${sfx}`);
          if (n2) return n2.getWorldPosition(new THREE.Vector3()).sub(hw2)
            .applyQuaternion(inv2);
        }
        return null;
      };
      const Tv = tipOf(tC), Fv = tipOf(mC);
      st.twistDbg[side] = {
        vote: geo.vote ?? 0,
        src: geo.curlPalm ? 'curl' : 'ray',
        sObs: Tv && Fv ? Math.sign(Tv.dot(Fv.clone().cross(palmN))) : 0,
        sWant: -sgnS,
        sgnS,
        nWorldF: +palmN.clone().applyQuaternion(qh)
          .dot(new THREE.Vector3(F[0], 0, F[2])).toFixed(3),
        nLocal: palmN.toArray().map((v) => +v.toFixed(2)),
      };
    }
    // THREE cross MUTATES its receiver: take the dot first or atan2 sees a
    // perpendicular pair and locks onto +-90 deg.
    const theta0 = Math.atan2(from.clone().cross(to).dot(a), from.dot(to));
    if (!Number.isFinite(theta0) || Math.abs(theta0) < 1e-4) continue;
    // D2.1: the palm normal's SIGN is ambiguous on flat-handed rigs (the
    // ray-vote ties at 0, curl is unavailable when rest fingers are straight).
    // Both candidates theta and theta+-180 rotate the palm normal exactly onto
    // `to` (palm forward either way) but place the thumb 180 deg apart —
    // keep the candidate whose rotated thumb-tip vector points toward the
    // body midline. Stateless, per frame, no per-rig constants.
    let theta = theta0;
    {
      const endOf = (base) => {
        for (const sfx of ['Distal', 'Intermediate', 'Proximal']) {
          const n2 = node(`${side}${base}${sfx}`);
          if (n2) return n2.getWorldPosition(new THREE.Vector3());
        }
        return null;
      };
      const tTip = endOf('Thumb');
      const mTip = endOf('Middle') || endOf('Ring') || endOf('Index');
      const Lw = new THREE.Vector3(Lv[0], 0, Lv[2]);
      if (tTip && mTip && Lw.lengthSq() > 1e-8) {
        Lw.normalize();
        // SAME quantity the capture gate reads: thumb-tip minus middle-tip,
        // lateral component, outward-positive. Both tips ride the twist as a
        // rigid rotation about the forearm axis, so each candidate's value is
        // the perpendicular part rotated by theta.
        const D = perp(tTip.sub(mTip));
        if (D.lengthSq() > 1e-6) {
          const outOf = (th) => sgnS * D.clone()
            .applyAxisAngle(a, th).dot(Lw);      // > 0: thumb outward
          const dOut = outOf(theta + Math.PI) - outOf(theta);
          if (st.twistDbg[side]) {
            st.twistDbg[side].thumbSel = +dOut.toFixed(3);
          }
          if (dOut < -1e-3) {                    // flipped candidate wins
            theta += Math.PI;
            if (theta > Math.PI) theta -= 2 * Math.PI;
          }
        }
      }
    }
    if (Math.abs(theta) < 1e-4) continue;
    // D2.1 split: distribute theta across LowerArm/Hand roll so each bone's
    // TOTAL roll about the forearm from its REST frame stays as small as
    // possible (docs gate: <=120 deg per bone), each bone's ADDED roll stays
    // <= ~90 (garment skinning budget), and the bones end up balanced. The
    // arm IK's own natural forearm roll (eL/eH measured from the rest frame,
    // present before this fix) is folded into the split — a blind half/half
    // pushed the sample rig's LowerArm to 179 deg from rest. Rest world
    // frames are snapshotted on the first twist call, which runs at
    // arm-weight ~1e-3, i.e. the arm is still at rest (stateless after).
    if (!st.armTwistRest) st.armTwistRest = {};
    let arRef = st.armTwistRest[side];
    if (!arRef) {
      const ax0 = a.clone();
      const qL0 = loN.getWorldQuaternion(new THREE.Quaternion());
      const qH0 = handN.getWorldQuaternion(new THREE.Quaternion());
      let bi = 0, bd = 1;
      for (let i = 0; i < 3; i++) {
        const v = new THREE.Vector3(i === 0 ? 1 : 0, i === 1 ? 1 : 0, i === 2 ? 1 : 0)
          .applyQuaternion(qL0);
        if (Math.abs(v.dot(ax0)) < bd) { bd = Math.abs(v.dot(ax0)); bi = i; }
      }
      arRef = st.armTwistRest[side] = {
        a0: ax0.toArray(), qL: qL0.toArray(), qH: qH0.toArray(), ax: bi,
      };
    }
    const rollOfRest = (restQ, bone) => {
      const qt = new THREE.Quaternion().setFromUnitVectors(
        new THREE.Vector3(...arRef.a0).normalize(), a);
      const baxis = new THREE.Vector3(
        arRef.ax === 0 ? 1 : 0, arRef.ax === 1 ? 1 : 0, arRef.ax === 2 ? 1 : 0);
      const r0 = baxis.clone().applyQuaternion(
        new THREE.Quaternion().fromArray(restQ)).applyQuaternion(qt);
      const r1 = baxis.clone().applyQuaternion(
        bone.getWorldQuaternion(new THREE.Quaternion()));
      r0.addScaledVector(a, -r0.dot(a));
      r1.addScaledVector(a, -r1.dot(a));
      if (r0.lengthSq() < 1e-8 || r1.lengthSq() < 1e-8) return null;
      return Math.atan2(r0.clone().cross(r1).dot(a), r0.dot(r1));
    };
    const eL0 = rollOfRest(arRef.qL, loN);
    const eH0 = rollOfRest(arRef.qH, handN);
    const D2 = 2.0 * DEG;                        // 120 deg in rad
    const D90 = 90.0 * DEG;
    let x;                                       // share added to LowerArm
    {
      // Goal: the LOWER ARM bone's total roll about the forearm from rest
      // (its natural IK roll eL plus the added share) stays small — the docs
      // gate it at <=120 from rest — while neither bone RECEIVES more than
      // ~90 (docs split rule). Cancelling the IK's natural roll is legal:
      // roll spins about the elbow->wrist axis, so the approved D2 arm
      // POSITION (height, lateral, forearm-up) is untouched.
      let lo = Math.max(-D90, theta - D90);
      let hi = Math.min(D90, theta + D90);
      if (eL0 !== null) {
        // drive |eL + x| toward 0; fall back to the even point only when the
        // share caps make that impossible.
        const want = Math.max(lo, Math.min(hi, -eL0));
        const even = (theta + (eH0 ?? 0) - eL0) / 2;
        x = Math.abs(want + eL0) <= D2 ? want : Math.min(hi, Math.max(lo, even));
      } else {
        x = Math.min(hi, Math.max(lo, theta / 2));
      }
    }
    const qLo = new THREE.Quaternion().setFromAxisAngle(a, x);
    const qHi = new THREE.Quaternion().setFromAxisAngle(a, theta - x);
    const wL = loN.getWorldQuaternion(new THREE.Quaternion());
    const wH = handN.getWorldQuaternion(new THREE.Quaternion());
    const pL = loN.parent
      ? loN.parent.getWorldQuaternion(new THREE.Quaternion()) : new THREE.Quaternion();
    const locL = pL.clone().invert().multiply(qLo.multiply(wL));
    const locH = wL.clone().invert().multiply(qHi.multiply(wH));
    loN.quaternion.copy(loN.quaternion.clone().slerp(locL, ww));
    handN.quaternion.copy(handN.quaternion.clone().slerp(locH, ww));
    if (!st.lastTwist) st.lastTwist = {};
    if (!st.lastTwistSplit) st.lastTwistSplit = {};
    st.lastTwist[side] = theta * 57.29577951308232;
    st.lastTwistSplit[side] = {
      lo: x * 57.29577951308232, hi: (theta - x) * 57.29577951308232,
      eL: eL0 == null ? null : +(eL0 * 57.29577951308232).toFixed(1),
      eH: eH0 == null ? null : +(eH0 * 57.29577951308232).toFixed(1),
    };
    any = true;
  }
  return any;
}

/**
 * Open, spread fingers during a raised-arm move (docs/DANCE.md D2, "open
 * hands, fingers spread"): every existing finger bone — thumb/index/middle/
 * ring/little, proximal/intermediate/distal, all null-guarded, a rig without
 * finger bones simply keeps its rest hands — is driven to STRAIGHT (each
 * measured segment rotated onto its chain's straighten direction, which
 * removes the rig's own rest curl) plus the small palm-normal fan of
 * measureHandFingers, everything blended by the arm weight `w` (= handOpen
 * from dance.sample). Writes are ABSOLUTE functions of the cached rest
 * geometry, so nothing accumulates, and w -> 0 restores the exact rest
 * quaternions when the dance fades out (finger bones are NOT part of
 * motion.js's set, so nothing else would bring them home). The caller must
 * have updated the world matrices after the arm IK (vrm.scene.updateMatrixWorld).
 */
export function applyDanceFingers(THREE, node, w, st) {
  const ww = clamp(w || 0, 0, 1);
  if (ww <= 1e-3) {
    if (st.fingerRest) {                    // faded out: put them home
      for (const [n, q] of st.fingerRest) {
        const o = node(n);
        if (o) o.quaternion.copy(q);
      }
      st.fingerRest = null;
    }
    st.fingerGeo = null;
    return false;
  }
  if (!st.fingerRest) st.fingerRest = new Map();
  if (!st.fingerGeo) st.fingerGeo = new Map();
  let any = false;
  for (const side of ['right', 'left']) {
    if (!st.fingerGeo.has(side)) {
      st.fingerGeo.set(side, measureHandFingers(THREE, node, side, st));
    }
    const geo = st.fingerGeo.get(side);
    const handN = node(`${side}Hand`);
    if (!geo || !handN) continue;
    const qh = handN.getWorldQuaternion(new THREE.Quaternion());
    const N = geo.normal.clone().applyQuaternion(qh);
    const IDQ = new THREE.Quaternion();
    for (const f of geo.chains) {
      const t = f.t.clone().applyQuaternion(qh);
      // proximal: straighten the chain onto t (measured rest dirs, live
      // frame), then fan the whole — now straight — finger about the palm
      // normal; both increments blend toward identity by the arm weight.
      const d0 = f.d0.clone().normalize().applyQuaternion(qh);
      const raw = new THREE.Quaternion().setFromUnitVectors(d0, t);
      // the fan rides the knuckle only; a slot beyond ±15 deg is clamped so
      // the proximal->distal straightness the capture gate reads (<=20 deg)
      // keeps headroom even for the thumb's outer slot.
      raw.premultiply(new THREE.Quaternion().setFromAxisAngle(N, clamp(
        FAN_SLOT[f.finger] * geo.fanSign * FAN_STEP * ww, -15 * DEG, 15 * DEG)));
      let acc = IDQ.clone().slerp(raw, ww);
      let parentW = qh;
      const pN = node(`${side}${f.name}Proximal`);
      if (!pN) continue;
      let W = acc.clone().multiply(parentW).multiply(f.q0.Proximal);
      pN.quaternion.copy(parentW.clone().invert().multiply(W));
      parentW = W;
      any = true;
      if (!f.d1 || !f.q0.Intermediate) continue;
      // intermediate: rotate its carried rest direction onto t as well
      const d1 = f.d1.clone().normalize().applyQuaternion(qh).applyQuaternion(acc);
      const raw1 = new THREE.Quaternion().setFromUnitVectors(d1, t);
      const Rw1 = IDQ.clone().slerp(raw1, ww);
      const iN = node(`${side}${f.name}Intermediate`);
      if (!iN) continue;
      W = Rw1.multiply(parentW.clone()).multiply(f.q0.Intermediate);
      iN.quaternion.copy(parentW.clone().invert().multiply(W));
      parentW = W;
      any = true;
      // distal: no measurable child segment — where the rig's local rotations
      // are pure joint rotations (see measureHandFingers) its un-curled frame
      // is local identity; otherwise it rides the parent's correction.
      const dN = node(`${side}${f.name}Distal`);
      if (!dN || !f.q0.Distal) continue;
      if (f.straightLocal) {
        dN.quaternion.copy(f.q0.Distal.clone().slerp(IDQ, ww));
      } else {
        dN.quaternion.copy(f.q0.Distal);
      }
    }
  }
  return any;
}

/**
 * Pelvis roll toward the free hip (dance.js `hipsDrop`, + = the character-
 * RIGHT hip drops): rotate the hips bone about the rig's MEASURED forward
 * in world space. Right-hand rule about forward lifts the measured LEFT
 * side — no rig Euler sign anywhere.
 */
export function applyHipsDrop(THREE, node, fwd, dropRad) {
  const n = node('hips');
  if (!n || !Number.isFinite(dropRad) || Math.abs(dropRad) < 1e-4) return false;
  const F = norm([fwd[0], 0, fwd[2]]);
  const worldQ = new THREE.Quaternion()
    .setFromAxisAngle(new THREE.Vector3(F[0], F[1], F[2]), dropRad)
    .multiply(n.getWorldQuaternion(new THREE.Quaternion()));
  const parentQ = n.parent
    ? n.parent.getWorldQuaternion(new THREE.Quaternion()) : new THREE.Quaternion();
  n.quaternion.copy(parentQ.invert().multiply(worldQ));
  return true;
}
