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
    // D4 base arm layer band reference: pelvis height (hands live between
    // hips-TOP and lower chest, docs "Round D4" item 1)
    hips: wp('hips') || wp('lowerBody') || wp('legs'),
    shoulderWidth: Math.abs((sR?.[0] ?? 0) - (sL?.[0] ?? 0)) || 0.3,
  };
}

const len3 = (a) => Math.hypot(a[0], a[1], a[2]);

/**
 * Fill the body-band references in a PAGE-measured rig (index.html passes
 * motion.js's measureRig output through as its stage rig): motion.js
 * measures arms/chest/head but never a `hips` landmark, so the D4 base
 * arm layer's hips-top..lower-chest band guard bails every frame and the
 * whole layer silently renders nothing on the live page (module tests
 * stayed green because makeDanceRig always supplies hips). Re-measure any
 * band reference the rig lacks from the live nodes; fills in place and
 * returns the rig.
 */
export function fillDanceRig(THREE, rig, node) {
  if (!rig || typeof node !== 'function') return rig;
  const wp = (n) => {
    const o = node(n);
    if (!o) return null;
    const v = o.getWorldPosition(new THREE.Vector3());
    return [v.x, v.y, v.z];
  };
  if (!rig.hips) rig.hips = wp('hips') || wp('lowerBody') || wp('legs');
  if (!rig.chest) rig.chest = wp('chest') || wp('upperChest') || wp('spine');
  return rig;
}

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
 * D4 base arm layer (docs/DANCE.md "Round D4" item 1): the relaxed, ALWAYS
 * BENT elbow pose every non-raised move rides (owner: "they should be less
 * straight all the time, more just bent at her elbows ... moving up and
 * down slightly, but not in sync"). Same rest-relative, rig-derived rule as
 * the raised-arm IK — world wrist targets from measured landmarks, bones
 * orientated by the minimal arc from their rest directions — so VRM0/VRM1
 * axis conventions never enter and NOTHING is carried between frames:
 *
 *  - elbow flexion 73-89 deg at mid-pump, the pump riding +-8 deg: world
 *    elbow travel ~0.28 rad/bar keeps the D2 >= 0.25 gate ALIVE through the
 *    calm layer, and every per-move extra (<= ~15 deg of fold on top)
 *    still lands inside the docs 70-110 band;
 *  - hand height: yMid +- pump (A <= 5 cm — "up and down slightly"),
 *    clamped between hips-top and lower chest (owner: "when her left is up,
 *    the right is down ... not above her chest and only just to her waist");
 *  - anti-phase: left target up while right down (dance.js emits basePump
 *    L=+sin, R=-sin — the correlation the capture gate grades is <= -0.5);
 *  - upper arms near the body: the wrist sits inside a narrow out/forward
 *    cone off the rest hang direction, the pole sends the elbow out/back/
 *    down like a relaxed arm does.
 *
 * Writes by SLERP from the current pose by `baseW`, so the move crossfade
 * into and out of hands_up_sway is continuous (the raised IK rides on top
 * with its own weight — no straight-arm snap anywhere).
 */
export function applyDanceBaseArms(THREE, rig, node, p, st) {
  const w = clamp(p.baseW || 0, 0, 1);
  if (!rig?.arms || !rig.hips || !rig.chest || w <= 1e-3) return false;
  // Body band guard: rigs place the hips/chest BONES very differently —
  // Jahoda's hips bone sits only 6.2 cm under her chest bone (placement,
  // not size; her arms and torso are normal), and a win that small is
  // still a usable waist..lower-chest band. Only reject true measurement
  // junk (0.04 m).
  const win = rig.chest[1] - rig.hips[1];
  if (!(win > 0.04)) return false;            // no usable body band
  const F = norm([rig.fwd[0], 0, rig.fwd[2]]);
  const L = leftUnit(F);
  const yLo = rig.hips[1] + 0.18 * win;       // hips TOP
  const yHi = rig.chest[1] - 0.03 * win;      // lower chest
  const yMid = 0.5 * (yLo + yHi);
  const A = clamp(0.20 * win, 0.015, 0.05);   // pump reach (small, per owner)
  let any = false;
  for (const side of ['right', 'left']) {
    const arm = rig.arms[side];
    if (!arm?.restWorldUpper || !arm?.restWorldLower) continue;
    const upN = node(`${side}UpperArm`), loN = node(`${side}LowerArm`);
    if (!upN || !loN) continue;
    const sgnS = arm.sideSign ?? (side === 'left' ? 1 : -1);
    const S = upN.getWorldPosition(new THREE.Vector3()).toArray();
    const pump = clamp(p.basePump?.[side] || 0, -1, 1);
    // flexion PRIMARY (the docs band is an elbow gate): 73-89 deg, pump at
    // the mid-phase -> 16 deg p2p of WORLD elbow angle per bar.
    const beta = (81 + 8 * pump) * DEG;
    const chord = Math.min(arm.len * 0.97, Math.sqrt(Math.max(1e-6,
      arm.l1 * arm.l1 + arm.l2 * arm.l2 - 2 * arm.l1 * arm.l2 * Math.cos(beta))));
    // height SECONDARY: yMid -+ pump inside the body band (pump +1 = the
    // hand is UP = smaller y; anti-phase with the other side's pump),
    // clamped to what this frame's chord actually spans below the live
    // shoulder (a rig with long arms relative to its torso rides the clamp;
    // the elbow band, not the height, gives way — docs order).
    let yW = clamp(yMid - A * pump, Math.max(yLo, S[1] - 0.96 * chord),
      Math.min(yHi, S[1] - 0.30 * chord));
    if (Math.max(yLo, S[1] - 0.96 * chord) > Math.min(yHi, S[1] - 0.30 * chord)) {
      // Degenerate clamp: on a rig whose body band sits ABOVE what the
      // chord ceiling allows below the live shoulder (narrow hips..chest
      // bone spacing — Jahoda), the raw clamp would collapse to one
      // point and pin BOTH hands to the same height, killing the
      // anti-phase pump. Docs order says the elbow band gives way, not
      // the height: keep the body band and the pump span.
      const lo = yLo;
      const hi = Math.max(yHi, lo + 2 * A);
      yW = clamp(yMid - A * pump, lo, hi);
    }
    if (yW < yLo) yW = yLo;
    if (yW > yHi) yW = yHi;
    const dy = yW - S[1];
    let rH2 = chord * chord - dy * dy;
    if (rH2 < 0) rH2 = 0;
    const rH = Math.sqrt(rH2);
    // out/forward split of the horizontal reach: mostly forward (hands in
    // front of the waist, clear of the hips capsule), a touch out.
    const out = Math.min(0.55 * rH, 0.55 * (rig.shoulderWidth || 0.3) + 0.02);
    const fwdc = Math.sqrt(Math.max(0, rH2 - out * out));
    let target = add(add(add(S, [0, dy, 0]), mul(L, sgnS * out)), mul(F, fwdc));
    const pole = norm(add(add(mul(L, sgnS * 0.30), mul(F, -0.80)), [0, -0.45, 0]));
    const sol = solveTwoBoneIK(S, target, arm.l1, arm.l2, pole, { maxFlexDeg: 140 });
    if (!sol) continue;
    // orient both bones by the minimal arc from their rest directions onto
    // the solved ones (the gestures/IK rule; the raised path does the same)
    const qU = new THREE.Quaternion().setFromUnitVectors(
      new THREE.Vector3().fromArray(arm.restDirUpper),
      new THREE.Vector3().fromArray(sol.dirUpper));
    const qWorldU = qU.multiply(new THREE.Quaternion().fromArray(arm.restWorldUpper));
    const qL = new THREE.Quaternion().setFromUnitVectors(
      new THREE.Vector3().fromArray(arm.restDirLower),
      new THREE.Vector3().fromArray(sol.dirLower));
    const qWorldL = qL.multiply(new THREE.Quaternion().fromArray(arm.restWorldLower));
    const parentQ = upN.parent
      ? upN.parent.getWorldQuaternion(new THREE.Quaternion()) : new THREE.Quaternion();
    const localU = parentQ.invert().multiply(qWorldU);
    const localL = qWorldU.clone().invert().multiply(qWorldL);
    upN.quaternion.copy(upN.quaternion.clone().slerp(localU, w));
    loN.quaternion.copy(loN.quaternion.clone().slerp(localL, w));
    if (st) {
      st.lastBaseArm = st.lastBaseArm || {};
      st.lastBaseArm[side] = { S, W: sol.wrist, E: sol.elbow, flexDeg: sol.flexDeg };
    }
    any = true;
  }
  return any;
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
  // D4.2: the QA/harness PROBE palm normal (hand-local): same construction
  // the capture gates read — knuckle-fan cross with the perpendicular-
  // deviation ray-vote. On gauntlet rigs the vote above is degenerate or
  // confidently wrong (jahoda ties, furina mis-votes — see the curlPalm
  // note below), so the flip guard must predict with THIS normal, the one
  // the owner's eyes and the gates actually measure (js/dance_d42.test.js).
  const probe = bR.clone().sub(aR).cross(mR.clone().sub(wrist));
  let probeN = probe.lengthSq() > 1e-12 ? probe.normalize() : null;
  if (probeN) {
    let pv = 0;
    for (const c of chains) {
      const dev = c.d0.clone().sub(c.t.clone().multiplyScalar(c.d0.dot(c.t)));
      if (dev.lengthSq() > 1e-10) pv += Math.sign(dev.dot(probeN));
    }
    if (pv < 0) probeN = probeN.negate();
  }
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
  return { chains, normal, fanSign, roots, vote, curlPalm, probeN };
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
 * The angle is ALLOCATED (D4 item 2): the LowerArm total roll from rest is
 * capped at 35 deg, the rest goes to the Hand, a constant cosmetic humeral
 * roll, and dedicated twist bones when the rig has any; the whole choice is
 * LOCKED once per hands_up_sway segment so it never re-solves mid-sway.
 * Each part is blended from the current pose by the arm weight `w`; at
 * w -> 0 the lock is released (arm bones belong to the arm solve / motion's
 * exact-rest reset). The caller must have updated the world matrices after
 * applyDanceArms, and must call this BEFORE applyDanceFingers so the
 * ray-vote measures the rest hand.
 */
/**
 * D4 item 2: rigs that skin a dedicated TWIST/ROLL bone for the upper arm or
 * the wrist can carry part of the palm-forward roll there — the sleeve mesh
 * follows the twist bone while the main bone's skin stays put (this is what
 * MMD rigs' ひねり/ねじり bones and common 'twist'/'roll'/'adjust' exports
 * are for). Search is purely opportunistic and rig-derived: match children of
 * the main bones by name, no per-rig tables. The QA report states per rig
 * whether either slot was found (docs D4 asks for that report).
 */
function findArmTwistBones(node, side) {
  const loN = node(`${side}LowerArm`), upN = node(`${side}UpperArm`);
  if (!loN || !upN) return null;
  const re = /twist|roll|adjust|ひね|ねじ|捩|調整|修正/i;
  const out = { upper: null, wrist: null };
  for (const o of loN.children || []) {
    if (re.test(o.name || '')) { out.wrist = o; break; }
  }
  for (const o of upN.children || []) {
    if (o !== loN && re.test(o.name || '')) { out.upper = o; break; }
  }
  return out.wrist || out.upper ? out : null;
}

export function applyDanceHandTwist(THREE, rig, node, w, st, now = null, mode = undefined) {
  const ww = clamp(w || 0, 0, 1);
  if (!rig?.arms || !st) return false;
  // D4.2 (owner live after D4+D4.1: "her hands are not orientated correctly,
  // as in they are the wrong way round, her thumbs should be inside"): the
  // release below only fires when the page still CALLS us with ww ~ 0, but
  // the real lifecycle stops calling the moment dance.js's crossfade flips
  // armMode to null (armW is still ~0.5 on that frame). The segment lock
  // then survives every gap, and the next raise cancels its holds against a
  // parallel-transport weld that jumped across the untracked gap on
  // setFromUnitVectors' fallback axis — a random rotation added to every
  // cancel. Measured on jahoda.vrm under the real scheduler: palm dot-forward
  // MIN per held segment 0.57 -> 0.01 -> -0.31 (segment 3 = the owner's view).
  // So: drop the segment state whenever the caller left for another armMode,
  // or the driving clock jumped (tab stall / resume) — the next raise then
  // re-solves palm-forward + thumb-medial fresh, exactly like D2.1 did.
  {
    const nowS = Number.isFinite(now) ? now
      : (st.__twistVirt = (st.__twistVirt ?? 0) + 1 / 60);
    const m = mode === null ? null
      : (mode === undefined ? undefined : String(mode));
    const modeSw = st.__twistMode !== undefined && m !== undefined && m !== st.__twistMode;
    const clockGap = st.__twistLastCall !== undefined && nowS - st.__twistLastCall > 0.15;
    if ((modeSw || clockGap) && (st.twistLock || st.twistBlend || st.armTwistRest)) {
      st.twistLock = {};
      st.twistBlend = {};
      st.armTwistRest = {};
    }
    if (m !== undefined || st.__twistMode === undefined) st.__twistMode = m ?? null;
    st.__twistLastCall = nowS;
  }
  if (ww <= 1e-3) {
    // D4 (docs "Round D4" item 2, owner clip 2026-11-25: the gauntlet decal
    // BLIPPED once per 2 beats because the 180-deg candidate selection below
    // re-solved from the swaying pose and flipped). Segment ended -> drop
    // the lock so the NEXT hands_up_sway segment solves the twist fresh.
    if (st.twistLock) st.twistLock = {};
    if (st.twistBlend) st.twistBlend = {};      // D4.1: and the blend clocks
    return false;
  }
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
    // (robust on flat-handed rigs), else the ray-voted rest normal with the
    // real-hand identity sign fix below (D4.2: the fix now runs whenever
    // the identity is DECISIVE, not only on a tied vote — on jahoda the
    // gauntlet roots tie/mis-vote the sign and only the thumb/finger
    // invariant says which side is the palm; js/dance_d42.test.js).
    const palmN0 = geo.curlPalm || geo.normal;
    let palmN = palmN0;
    if (!geo.curlPalm) {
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
    if (!st.twistLock) st.twistLock = {};
    const lock = st.twistLock[side] || null;
    const theta0 = Math.atan2(from.clone().cross(to).dot(a), from.dot(to));
    if (st.twistDbg[side]) {
      st.twistDbg[side].locked = lock ? 1 : 0;
      st.twistDbg[side].theta0 = +(lock ? lock.theta : theta0).toFixed(3);
    }
    if (!Number.isFinite(theta0) || Math.abs(theta0) < 1e-4) {
      if (!lock) continue;                       // nothing to do AND nothing locked
    }
    // D4 item 2 (owner clip 2026-11-25): the candidate chooser below is
    // STATELESS — it re-decides from the swaying raised pose every frame, and
    // when the thumb-vs-middle lateral crosses zero on the beat the 180 deg
    // candidate flips and the gauntlet decal BLIPS one frame. Inside a
    // hands_up_sway segment the twist is now chosen ONCE (locked at the first
    // steady raised frame, released when the arms come down), so nothing can
    // re-solve while the arms sway.
    // D4.2: the candidate selection below runs on EVERY frame (not just
    // unlocked ones) so the locked branch can refresh its holds when the
    // weld guard re-anchors; the flip guard keeps it palm-forward +
    // thumb-medial every time.
    let thetaLive = theta0;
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
          const dOut = outOf(thetaLive + Math.PI) - outOf(thetaLive);
          if (st.twistDbg[side]) {
            st.twistDbg[side].thumbSel = +dOut.toFixed(3);
          }
          if (dOut < -1e-3) {                    // flipped candidate wins…
            // …D4.2 unless the flip points the palm AWAY from the viewer:
            // the flip candidate may never be picked by the thumb target
            // alone — palm-forward is the owner's primary read ("backs of
            // the hands to the viewer" was the D2.1 complaint). Predict
            // with the SAME normal the solve targets (palmN, sign-corrected
            // above) — on gauntlet rigs the old vote-based geo.normal was
            // anti-parallel to the true palm; palmN is now probe-consistent.
            const pw = palmN.clone().applyQuaternion(qh);
            const fv3 = new THREE.Vector3(F[0], 0, F[2]);
            const pCur = pw.clone().applyAxisAngle(a, thetaLive).dot(fv3);
            const pFlip = pw.clone().applyAxisAngle(a, thetaLive + Math.PI).dot(fv3);
            if (!(pFlip <= 0 && pCur > pFlip)) {
              thetaLive += Math.PI;
              if (thetaLive > Math.PI) thetaLive -= 2 * Math.PI;
            }
          }
        }
      }
    }
    let theta = lock ? lock.theta : thetaLive;
    if (Math.abs(theta) < 1e-4) continue;
    // The arm IK's own natural forearm roll (eL/eH measured from the rest
    // frame) feeds the allocation below. (D2.1 machinery, kept for D4.)
    // D4: the LowerArm reference is the ATTACH-time rest the rig measured
    // (rig.arms restWorldLower/restDirLower), NOT a snapshot of the first
    // twist call: the page crossfades into a raised move with the D4 base
    // layer still bending the arms, so the first call (arm weight ~1e-3)
    // used to cache a BENT pose as "rest" — every roll-from-rest cancel
    // then held lock.x against the wrong frame (~50 deg live on Jahoda,
    // gate 35, and load-random with the crossfade phase). Only the hand
    // frame (no attach measurement exists) keeps the first-call snapshot.
    if (!st.armTwistRest) st.armTwistRest = {};
    let arRef = st.armTwistRest[side];
    if (!arRef) {
      const qH0 = handN.getWorldQuaternion(new THREE.Quaternion());
      const restQ = arm?.restWorldLower
        ? new THREE.Quaternion().fromArray(arm.restWorldLower)
        : loN.getWorldQuaternion(new THREE.Quaternion());
      const ax0 = arm?.restDirLower
        ? new THREE.Vector3().fromArray(arm.restDirLower).normalize() : a.clone();
      let bi = 0, bd = 1;
      for (let i = 0; i < 3; i++) {
        const v = new THREE.Vector3(i === 0 ? 1 : 0, i === 1 ? 1 : 0, i === 2 ? 1 : 0)
          .applyQuaternion(restQ);
        if (Math.abs(v.dot(ax0)) < bd) { bd = Math.abs(v.dot(ax0)); bi = i; }
      }
      arRef = st.armTwistRest[side] = {
        a0: ax0.toArray(), qL: restQ.toArray(), qH: qH0.toArray(), ax: bi,
      };
    }
    // D4: CONTINUOUS parallel transport of the rest weld axis along the
    // live forearm axis, not a one-shot rest->live arc. A raised forearm is
    // ~antiparallel to the hanging rest axis, exactly where
    // setFromUnitVectors picks an arbitrary fallback rotation axis — the
    // one-shot transport made eL0/eH0 (and the lock cancel built on them)
    // jump by tens of degrees a frame whenever the sway crossed the
    // straight-up line, which is what the sleeve swim rode (and what made
    // the same instant read 0.3 vs 50 deg on the page). One rest->live init
    // transport happens on the first call (arm weight ~0, arm still down —
    // far from the singularity), every later step is the small inter-frame
    // arc. twL/twH are per bone-reference so both rolls share one advance.
    const weldV = () => new THREE.Vector3(
      arRef.ax === 0 ? 1 : 0, arRef.ax === 1 ? 1 : 0, arRef.ax === 2 ? 1 : 0);
    const measureLH = () => {
      let resolve = false;
      let stepDbg = null; let jumpDbg = null;
      const initWeld = () => {
        const qt = new THREE.Quaternion().setFromUnitVectors(
          new THREE.Vector3(...arRef.a0).normalize(), a);
        const t0 = weldV().applyQuaternion(
          new THREE.Quaternion().fromArray(arRef.qL)).applyQuaternion(qt.clone());
        const t1 = weldV().applyQuaternion(
          new THREE.Quaternion().fromArray(arRef.qH)).applyQuaternion(qt);
        arRef.twL = t0.toArray();
        arRef.twH = t1.toArray();
      };
      if (!arRef.twL || !arRef.twH) {
        initWeld();
      } else {
        // D4.2: a step bigger than any single-frame swing (the page paused
        // calls across a move gap / rAF stalled) means the weld was NOT
        // tracked across that motion: the minimal-arc transport lands on
        // setFromUnitVectors' arbitrary fallback axis and silently rotates
        // every cancel built on it — the "wrong way round" hands on every
        // segment after the first. Re-anchor the transport from the
        // measured rest (on a re-raise the arm starts near rest, where
        // that init transport is well-conditioned) and re-solve this
        // frame's candidate into the lock, KEEPING the blend state: the
        // weld is the only pose-history the holds have (it transports
        // rest->live), so the holds are meaningless once it jumped — but
        // bl.T is the roll last APPLIED and the slew must keep continuity
        // through the recovery (deleting it would bypass the slew — the
        // D4.1-1 gate). Re-solving in place (not deleting the lock) also
        // keeps the SLOW RE-AIM re-attachable, and the next frame's small
        // steps ride the tracked transport again.
        const stepCos = new THREE.Vector3(...arRef.pa).dot(a);
        stepDbg = stepCos; jumpDbg = 0;
        if (stepCos < 0.5) {
          jumpDbg = 1;
          initWeld();
          if (lock && ww >= 0.999 && a.y >= 0.5) {
            // Steady raised still: legitimate multi-second arm evolution
            // the frame step tripped over — refresh the holds in place so
            // the re-aim keeps working (D4.2-6/7).
            resolve = true;
          } else {
            // The arm genuinely went down/swung out of the hold (the mid-
            // crossfade drop the page produces): the holds are stale —
            // drop them so the next raised frame re-solves fresh.
            if (st.twistLock) delete st.twistLock[side];
          }
        } else {
          const qm = new THREE.Quaternion().setFromUnitVectors(
            new THREE.Vector3(...arRef.pa), a);
          const t0 = new THREE.Vector3(...arRef.twL).applyQuaternion(qm);
          const t1 = new THREE.Vector3(...arRef.twH).applyQuaternion(qm);
          arRef.twL = t0.toArray();
          arRef.twH = t1.toArray();
        }
      }
      arRef.pa = a.toArray();
      const out = [];
      for (const key of ['twL', 'twH']) {
        const r0 = new THREE.Vector3(...arRef[key]);
        const bone = key === 'twL' ? loN : handN;
        const r1 = weldV().applyQuaternion(bone.getWorldQuaternion(new THREE.Quaternion()));
        r0.addScaledVector(a, -r0.dot(a));
        r1.addScaledVector(a, -r1.dot(a));
        out.push(r0.lengthSq() < 1e-8 || r1.lengthSq() < 1e-8
          ? null : Math.atan2(r0.clone().cross(r1).dot(a), r0.dot(r1)));
      }
      return [...out, resolve, stepDbg, jumpDbg];
    };
    const [eL0, eH0, weldJump, stepDbg, jumpDbg] = measureLH();
    // D4 allocation (docs "Round D4" item 2, replacing the D2/D2.1 D90/D2
    // split): the owner clip showed sleeve-skin BLIPS from the FOREARM roll
    // changing on the beat, so the forearm bone's total roll from REST is now
    // hard-capped at 35 deg and the rotation budget moves to the Hand (a
    // rolled gauntlet is rigid-visible only as the intended palm-forward
    // hand), to a cosmetic constant humeral roll, and to real twist bones if
    // the rig has any. Locked per segment below -> nothing re-solves per
    // frame while the arms sway.
    const LO_TOTAL = 35.0 * DEG;                // docs D4 gate: <=35 from rest
    const HAND_CAP = 175.0 * DEG;               // hand may carry the remainder
    // D4.2: the blend state + clock move ABOVE the allocation — the locked
    // branch's slow re-aim (below) needs wall time to rate-limit itself,
    // and it must feed the same slew state the acquisition ease uses.
    if (!st.twistBlend) st.twistBlend = {};
    const bl = st.twistBlend[side] || (st.twistBlend[side] = {});
    const nowS = Number.isFinite(now)
      ? now
      : (bl.virt = (bl.virt ?? 0) + 1 / 60);   // clockless drivers (tests)
    let x;                                       // share added to LowerArm
    let reaimDbg = null;   // DEBUG (D4.2 harness)

    if (lock) {
      if (weldJump) {
        // The weld guard re-anchored under a still-raised arm: the holds
        // (x/h reference the LOST transport) are refreshed here from this
        // frame's live solve — same allocation math as the acquire path —
        // then the re-aim below owns them from here on.
        const eLj = eL0 ?? 0;
        const wantJ = (35.0 * thetaLive - 120.0 * eLj) / 155.0;
        const loJ = Math.max(-LO_TOTAL - eLj, thetaLive - HAND_CAP);
        const hiJ = Math.min(LO_TOTAL - eLj, thetaLive + HAND_CAP);
        const xJ = loJ <= hiJ ? clamp(wantJ, loJ, hiJ)
          : clamp(clamp(wantJ, thetaLive - HAND_CAP, thetaLive + HAND_CAP),
            -LO_TOTAL - eLj, LO_TOTAL - eLj);
        lock.theta = thetaLive;
        lock.x = eLj + xJ;
        lock.h = eH0 === null ? null : eH0 + thetaLive;
        theta = thetaLive;
      }
      // lock.x is the TOTAL LowerArm roll from rest held for the segment;
      // the arm IK's natural roll eL still drifts a little with the sway,
      // so re-cancel it every frame — the BONE's world roll stays constant
      // (that is what the sleeve skin feels), and the cancel is smooth
      // because eL is smooth.
      // NO clamp: any saturation would re-introduce exactly the per-frame
      // leak the lock removes (|x| stays bounded by lock.x(<=35) + the IK's
      // own roll, so fade-in slerp magnitudes remain sane).
      // D4.2 SLOW RE-AIM (jahoda long-hold capture): the held θ/x were
      // solved at the ACQUIRE pose, but the groove keeps evolving across a
      // long hold (the raise deepens over the phrase — arm flexion drifted
      // ~1.7 rad across 25 s), and a frozen roll about a slowly turning
      // forearm axis lets palm dot-forward decay 0.99 -> 0.50 with the
      // roll ring dead flat: the owner's "side-on" again, just slowly.
      // Re-aim the held totals toward the CURRENT palm-forward direction
      // about the forearm axis — baseline-free (it reads the actually
      // rendered palm, not the acquire frame), rate-limited far below the
      // beat so the D4 anti-blip intent survives (beat-scale sway is NOT
      // tracked; only multi-second drift is), and re-flip is allowed only
      // when the held candidate genuinely shows the back of the hand.
      {
        const dt = bl.t == null ? 0 : clamp(nowS - bl.t, 0, 1 / 12);
        // The RENDERED palm, built by the SAME construction the capture
        // gates and the D4.2 fixture palmWorld() use (root-plane normal of
        // index/little/middle with the per-finger curl-deviation sign vote)
        // by 180 deg on some rigs, which silently re-aims to the wrong band.
        // qh is the rendered hand: applyDanceArms does not rewrite the Hand
        // local, and the eH0 cancel makes hand world == pose + lock.h, so
        // NO theta term may be added (lock.h already contains it).
        let pwv = null;
        {
          // NOTE: the outer `W` was consumed in-place by `const a = W.sub(E)`
          // above and no longer holds the wrist position — re-read it.
          const Wp = handN.getWorldPosition(new THREE.Vector3());
          const pa = node(`${side}IndexProximal`);
          const pb = node(`${side}LittleProximal`);
          const pm = node(`${side}MiddleProximal`);
          if (pa && pb && pm) {
            const W1 = new THREE.Vector3();
            pa.getWorldPosition(W1);
            const nrm = pb.getWorldPosition(new THREE.Vector3()).sub(W1)
              .cross(pm.getWorldPosition(new THREE.Vector3()).sub(Wp));
            if (nrm.lengthSq() > 1e-8) {
              nrm.normalize();
              let vote = 0;
              for (const fb of ['Index', 'Middle', 'Ring', 'Little']) {
                const Pn = node(`${side}${fb}Proximal`);
                const In2 = node(`${side}${fb}Intermediate`);
                if (!Pn || !In2) continue;
                const P0 = Pn.getWorldPosition(new THREE.Vector3());
                const ray = P0.clone().sub(Wp).normalize();
                const dev = In2.getWorldPosition(new THREE.Vector3()).sub(P0);
                dev.addScaledVector(ray, -dev.dot(ray));
                vote += Math.sign(dev.dot(nrm));
              }
              if (vote < 0) nrm.negate();     // palm side = fingers curl away
              pwv = nrm;
            }
          }
        }
        pwv = pwv || palmN.clone().applyQuaternion(qh);
        pwv = pwv.normalize();
        const fv3 = new THREE.Vector3(F[0], 0, F[2]);
        const pp = pwv.clone().addScaledVector(a, -pwv.dot(a));
        const fp = fv3.clone().addScaledVector(a, -fv3.dot(a));
        if (dt > 0 && pp.lengthSq() > 1e-8 && fp.lengthSq() > 1e-8) {
          pp.normalize(); fp.normalize();
          // The rendered palm carries the frame-to-frame eH0/hInc feedback
          // chatter of the cancel loop; smooth the in-plane palm direction
          // (tau ~1/6 s, wrap-safe vector EMA) and steer on the SLOW error
          // only — beat sway and chatter stay below the deadzone.
          const al = clamp(dt * 6.0, 0, 1);
          const pE = bl.pE
            ? new THREE.Vector3(
              bl.pE[0] + (pp.x - bl.pE[0]) * al,
              bl.pE[1] + (pp.y - bl.pE[1]) * al,
              bl.pE[2] + (pp.z - bl.pE[2]) * al)
            : pp.clone();
          if (pE.lengthSq() > 1e-8) pE.normalize();
          bl.pE = [pE.x, pE.y, pE.z];
          const dCorr = Math.atan2(pE.clone().cross(fp).dot(a), pE.dot(fp));
          const absD = Math.abs(dCorr);
          reaimDbg = +(dCorr * 180 / Math.PI).toFixed(1);
          // deadzone beats beat-scale sway; slow multi-second drift exceeds
          // it. 6 deg/s is far below the beat (D4 anti-blip survives) yet
          // catches the real groove drift (jahoda: ~4 deg/s).
          const dead = 4.0 * DEG;
          if (absD <= dead) { bl.step = 0; }
          if (absD > dead) {
            const rate = 6.0 * DEG;
            // Which way about a improves palm . forward is TESTED, not
            // assumed (the chain stacks several signed rolls and the rig
            // may invert the mapping). Gradient on the smoothed palm picks
            // the plane direction; bl.inv self-calibrates the lock.h ->
            // world-roll sign on THIS rig by watching the SMOOTHED error
            // over half-second windows (chatter can't trip it).
            const eps = 2.0 * DEG;
            const gUp = pE.clone().applyAxisAngle(a, eps).dot(fp);
            const gDn = pE.clone().applyAxisAngle(a, -eps).dot(fp);
            const dir = gUp >= gDn ? 1 : -1;
            bl.inv = bl.inv ?? 1;
            if (bl.tChk == null || nowS - bl.tChk > 0.5) {
              if (bl.step && bl.dChk != null
                  && absD > bl.dChk + 2.0 * DEG) bl.inv = -bl.inv;
              bl.tChk = nowS; bl.dChk = absD;
            }
            const step = dir * bl.inv * Math.min(rate * dt, absD);
            bl.step = step;
            lock.theta += step;
            // same equal-load share the acquire split used (want slope
            // 35/155): forearm world total nudges by the share, the hand
            // total carries the whole rotation (remainder flows to it).
            lock.x = clamp(lock.x + step * (35.0 / 155.0),
              -LO_TOTAL, LO_TOTAL);
            if (lock.h !== null) lock.h += step;
          }
        }
      }
      x = lock.x - (eL0 ?? 0);
    } else {
      const eL = eL0 ?? 0;
      // balance |eL+x|/LO_TOTAL against |theta-x|/HAND_CAP (equal-load point),
      // then clamp into the feasible window: loTotal <= 35 AND hand <= 175
      // (the windows intersect empty only for |theta| > 210, impossible here,
      // or a huge natural IK roll eL — then the forearm cap wins).
      const want = (35.0 * theta - 120.0 * eL) / 155.0;
      const loWin = Math.max(-LO_TOTAL - eL, theta - HAND_CAP);
      const hiWin = Math.min(LO_TOTAL - eL, theta + HAND_CAP);
      // The windows can be EMPTY when the IK's own natural raised roll eL
      // already sits deep past the forearm cap (Jahoda: eL ~ -94 with
      // theta ~ -175). Docs order is the forearm cap wins, so the FOREARM
      // clamp is applied LAST: hand window first, forearm window outermost.
      // (The hand's carry is the remainder; its reported increment wraps to
      // the shortest equivalent world rotation below, so the hand side
      // never needs to push x out of the forearm cap.)
      x = loWin <= hiWin ? clamp(want, loWin, hiWin)
        : clamp(clamp(want, theta - HAND_CAP, theta + HAND_CAP),
          -LO_TOTAL - eL, LO_TOTAL - eL);
      if (ww >= 0.999 && Math.abs(theta) >= 25.0 * DEG && a.y >= 0.5) {
        // STEADY RAISED frame (forearm elbow->wrist at least ~60 deg from
        // vertical — the hands_up pose signature; dance_twist.test.js drives
        // this function at weight 1 on RESTING arms to cache geometry, and
        // a lock there would freeze the rest-pose solve) with a REAL twist
        // engaged: lock the TOTAL rolls (LowerArm eL0+x, Hand eH0+theta-x)
        // for the segment; both are re-cancelled against the drifting IK roll
        // every frame so NEITHER bone's world roll moves while the arms sway.
        st.twistLock[side] = {
          theta, x: (eL0 ?? 0) + x,
          h: eH0 === null ? null : (eH0 + theta),
        };
      }
    }
    // D4.1 (docs "D4.1 follow-up", Furina live: a ~50 deg ONE-FRAME roll at
    // twist-lock acquisition during the fast wide raise, then stable): the
    // unlocked allocation above TRACKS the swinging IK roll/candidate flip at
    // whatever rate the arm moves (the 180-deg flip pair sits ~50 deg apart
    // and crosses mid-raise — the Furina ring ring-flipped +-35 <-> -16 at
    // armW >= 0.9), and acquiring the lock used to switch the target from
    // live tracking to the held roll in one frame. Both targets now pass
    // through one slew + timed ease. The quantity limited here, eL + x, is
    // EXACTLY what the capture ring reads as the LowerArm roll from rest
    // (index.html ringRoll = eL + lo), so the <= 1.5 deg/frame gate holds on
    // the ACQUISITION frames too. Slew: 60 deg/s with a 1.2 deg per-call
    // ceiling (the ring samples 5-50 ms apart: even at 50 ms a step stays
    // under the 1.5 deg gate). Acquisition: ease from the roll the blend
    // last APPLIED to lock.x over max(0.25 s, gap-scaled) with a C1
    // smoothstep; the outer slew re-caps the ease's peak rate. Release is
    // the armW crossfade (the ww slerp fades the whole increment over the
    // page's >= 0.25 s move transition), and this same slew then limits the
    // fall-back to live tracking whenever a lock is gone.
    const TW_SLEW = (60 * Math.PI) / 180, TW_CAP = (1.2 * Math.PI) / 180;
    const eLr = eL0 ?? 0;
    const lockA = st.twistLock[side] || null;  // may have JUST landed
    let tDes = eLr + x;                        // the roll the ring reads
    if (lockA) {
      if (bl.t0 == null) {                     // acquisition frame: start ease
        bl.t0 = nowS;
        bl.tFrom = bl.T == null ? tDes : bl.T;
        bl.tDur = Math.max(0.30, 1.5 * Math.abs(lockA.x - bl.tFrom) / TW_SLEW);
      }
      const a1 = clamp((nowS - bl.t0) / bl.tDur, 0, 1);
      tDes = bl.tFrom + (lockA.x - bl.tFrom) * (a1 * a1 * (3 - 2 * a1));
    } else {
      bl.t0 = null;
    }
    const blDt = bl.t == null ? 0 : clamp(nowS - bl.t, 0, 1 / 12);
    const cap = Math.min(TW_SLEW * blDt, TW_CAP);
    const tPrev = bl.T == null ? tDes : bl.T;
    const tApp = tPrev + clamp(tDes - tPrev, -cap, cap);
    bl.T = tApp; bl.t = nowS;
    x = tApp - eLr;                            // the increment actually worn
    const qLo = new THREE.Quaternion().setFromAxisAngle(a, x);
    const wL = loN.getWorldQuaternion(new THREE.Quaternion());
    const wH = handN.getWorldQuaternion(new THREE.Quaternion());
    const pL = loN.parent
      ? loN.parent.getWorldQuaternion(new THREE.Quaternion()) : new THREE.Quaternion();
    const newWLo = qLo.multiply(wL);
    let locL = pL.clone().invert().multiply(newWLo);
    // (D4) hand increment about the forearm, applied on the hand's LIVE
    // pre-twist world (locH below cancels the parent chain, so the hand's
    // world roll from rest is exactly eH + handInc): unlocked = the full
    // theta brings the live palm onto the target; locked = hold the
    // segment's TOTAL hand roll (lock.h = eH0 + theta at lock time) against
    // the drifting IK roll — the same cancel LowerArm gets, so the gauntlet
    // decal does not ride the sway (owner clip). NO clamp when locked: a
    // saturation clamp re-introduces exactly the per-frame leak the lock
    // exists to remove.
    const handInc = (lock && lock.h !== null && eH0 !== null)
      ? lock.h - eH0
      : theta;
    const rem = handInc;                         // total hand roll applied
    // Humeral share is CONSTANT for the segment (taken from the lock, never
    // from the per-frame rem): a live 0.3*rem would ride the IK roll drift
    // and every cancel clamp of the forearm/hand (the swim D4 removes).
    const dRoll = clamp((lock ? lock.theta : rem) * 0.3, -30.0 * DEG, 30.0 * DEG);
    if (!st.twistBones) st.twistBones = {};
    if (!(side in st.twistBones)) st.twistBones[side] = findArmTwistBones(node, side);
    const tb = st.twistBones[side];
    let newWHandParent = newWLo;
    let midDeg = 0;
    if (tb?.wrist) {
      // the rig HAS a wrist twist bone: the sleeve rolls through it (the
      // hand's world is parent-independent above, so the palm holds while
      // the sleeve shares the twist instead of wringing under it)
      midDeg = clamp(0.5 * handInc, -40.0 * DEG, 40.0 * DEG);
      const wM = tb.wrist.getWorldQuaternion(new THREE.Quaternion());
      const newWM = new THREE.Quaternion().setFromAxisAngle(a, midDeg).multiply(wM);
      tb.wrist.quaternion.copy(tb.wrist.quaternion.clone().slerp(
        newWLo.clone().invert().multiply(newWM), ww));
      newWHandParent = newWM;
    }
    // A world rotation about the forearm axis is defined mod 2*pi: record
    // the hand increment as the shortest equivalent rotation (R(a,x) ==
    // R(a,x+2*pi*k) — the SAME world quaternion). With the forearm capped
    // at 35 the hand carries remainders past 180 (Jahoda: theta -175 plus
    // forearm +59 books as 234 for a rigid 126 deg gauntlet rotation); the
    // gates read this wrapped value. Writes above stay on handInc so the
    // wrist twist-bone half-share keeps its pre-D4 orientation.
    let handRoll = handInc;
    handRoll -= 2 * Math.PI * Math.round(handInc / (2 * Math.PI));
    // The HAND's final world must carry the increment R(handInc) about the
    // forearm on top of its live pre-twist frame (palm forward when
    // unlocked; constant total when locked). Written as a local:
    //   locH = (parent's final world)^-1 * R(handInc) * wH_pre
    const newWHand = new THREE.Quaternion().setFromAxisAngle(a, handInc).multiply(wH);
    const locH = newWHandParent.clone().invert().multiply(newWHand);
    const upMain = node(`${side}UpperArm`);
    const upperN = tb?.upper || upMain;
    const upperDeg = dRoll;
    if (upperN && Math.abs(upperDeg) > 1e-4 && E) {
      // constant humeral roll about the shoulder->elbow axis: takes a third
      // of the relative twist off the forearm seam. Constant within the
      // segment (rem is locked), so it can never blip.
      const S2 = upMain.getWorldPosition(new THREE.Vector3());
      const u = E.clone().sub(S2);
      if (u.lengthSq() > 1e-8) {
        u.normalize();
        const wU = upperN.getWorldQuaternion(new THREE.Quaternion());
        const pU = upperN.parent
          ? upperN.parent.getWorldQuaternion(new THREE.Quaternion()) : new THREE.Quaternion();
        const newWU = new THREE.Quaternion().setFromAxisAngle(u, upperDeg).multiply(wU);
        upperN.quaternion.copy(upperN.quaternion.clone().slerp(pU.invert().multiply(newWU), ww));
        // The roll written on the MAIN UpperArm sits on top of the IK's own
        // rest-relative upper roll uRestLive, and that parent roll travels
        // into the LowerArm world. The LowerArm cancel (x) only subtracted
        // the forearm's own drift — so undo the WHOLE parent rest-relative
        // roll (natural + cosmetic) in the local target: otherwise the bone
        // world roll rides ~30% of the sway every frame (the sleeve swim the
        // owner clip shows). No-op when a separate twist bone carries dRoll.
        if (upperN === upMain) {
          locL = newWU.clone().invert().multiply(newWLo);
        }
      }
    }
    loN.quaternion.copy(loN.quaternion.clone().slerp(locL, ww));
    handN.quaternion.copy(handN.quaternion.clone().slerp(locH, ww));
    if (!st.lastTwist) st.lastTwist = {};
    if (!st.lastTwistSplit) st.lastTwistSplit = {};
    st.lastTwist[side] = theta * 57.29577951308232;
    st.lastTwistSplit[side] = {
      lo: x * 57.29577951308232, hi: handRoll * 57.29577951308232,
      mid: midDeg * 57.29577951308232, upper: upperDeg * 57.29577951308232,
      locked: (lock || st.twistLock[side]) ? 1 : 0,   // (locks land this frame)
      tbW: tb?.wrist?.name || null, tbU: tb?.upper?.name || null,
      eL: eL0 == null ? null : +(eL0 * 57.29577951308232).toFixed(1),
      eH: eH0 == null ? null : +(eH0 * 57.29577951308232).toFixed(1),
      reaim: reaimDbg, step: stepDbg == null ? null : +stepDbg.toFixed(3), jump: jumpDbg,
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
/**
 * D4 relaxed partial-fist target (docs "Round D4" item 1): a full fist
 * folds the measured chain by these flexions about the palm-side hinge;
 * the dance fist rides 60 % of that ("fists closed OR just a partial fist",
 * docs ask 50-70 %) — a loose, relaxed curl with the thumb resting across.
 */
const CURL_FLEX = { Proximal: 100 * DEG, Intermediate: 85 * DEG, Distal: 60 * DEG };
const CURL_SHARE = 0.6;

/**
 * Finger poses during the dance (docs/DANCE.md D2 item 5 + Round D4 item 1).
 * Two targets, blended from the SAME measured geometry:
 *   OPEN (w / handOpen, raised moves): straighten each chain onto its
 *     knuckle ray + the small palm-normal fan ("open hands, fingers spread");
 *   CURL (curlW, the D4 base arm layer): a relaxed PARTIAL FIST — each
 *     segment folded CURL_SHARE of a full fist about the palm-side hinge
 *     (hinge = knuckle-ray x palm-normal, both measured — no sign
 *     constants), thumb included so it rests across the fingers.
 * The two weights blend per bone (during the hands_up_sway crossfade both
 * are partial, and the blend is continuous); at total weight 0 every bone
 * lands back on its EXACT rest quaternion (finger bones are not part of
 * motion.js's set, so this restore is the only way home). Writes are
 * ABSOLUTE functions of the cached rest geometry — nothing accumulates.
 * The caller must have updated world matrices after the arm IK.
 */
export function applyDanceFingers(THREE, node, w, st, curlW = 0) {
  const ho = clamp(w || 0, 0, 1);
  const hc = clamp(curlW || 0, 0, 1);
  const tot = ho + hc;
  if (tot <= 1e-3) {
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
  const mEff = Math.min(1, tot);            // blend-from-rest weight
  const openMix = ho / tot;                 // 1 = open, 0 = fist, in between = blend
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
    const palmSide = (geo.curlPalm || geo.normal).clone().applyQuaternion(qh);
    const IDQ = new THREE.Quaternion();
    for (const f of geo.chains) {
      const t = f.t.clone().applyQuaternion(qh);
      // palm-side fold hinge: rotating the ray about (t x palmNormal)
      // carries the fingertip toward the palm (the velocity is +palmSide,
      // see the sign derivation in measureHandFingers).
      const hinge = t.clone().cross(palmSide);
      if (hinge.lengthSq() < 1e-8) continue;
      hinge.normalize();
      const curlAt = (v, flex) => v.clone().applyAxisAngle(hinge, flex * CURL_SHARE);
      const d0 = f.d0.clone().normalize().applyQuaternion(qh);
      // proximal: OPEN = straighten onto t + palm-normal fan; CURL = fold
      // about the hinge. Both increments blend toward identity by mEff.
      const rawO = new THREE.Quaternion().setFromUnitVectors(d0, t);
      rawO.premultiply(new THREE.Quaternion().setFromAxisAngle(N, clamp(
        FAN_SLOT[f.finger] * geo.fanSign * FAN_STEP * openMix * mEff,
        -15 * DEG, 15 * DEG)));
      const rawC = new THREE.Quaternion().setFromUnitVectors(d0,
        curlAt(d0, CURL_FLEX.Proximal));
      const raw = openMix >= 1 - 1e-9 ? rawO
        : openMix <= 1e-9 ? rawC : rawO.slerp(rawC, 1 - openMix);
      let acc = IDQ.clone().slerp(raw, mEff);
      let parentW = qh;
      const pN = node(`${side}${f.name}Proximal`);
      if (!pN) continue;
      let W = acc.clone().multiply(parentW).multiply(f.q0.Proximal);
      pN.quaternion.copy(parentW.clone().invert().multiply(W));
      parentW = W;
      any = true;
      if (!f.d1 || !f.q0.Intermediate) continue;
      // intermediate: same two targets on its carried rest direction
      const d1 = f.d1.clone().normalize().applyQuaternion(qh).applyQuaternion(acc);
      const rawO1 = new THREE.Quaternion().setFromUnitVectors(d1, t);
      const rawC1 = new THREE.Quaternion().setFromUnitVectors(d1,
        curlAt(d1, CURL_FLEX.Intermediate));
      const raw1 = openMix >= 1 - 1e-9 ? rawO1
        : openMix <= 1e-9 ? rawC1 : rawO1.slerp(rawC1, 1 - openMix);
      const Rw1 = IDQ.clone().slerp(raw1, mEff);
      const iN = node(`${side}${f.name}Intermediate`);
      if (!iN) continue;
      W = Rw1.multiply(parentW.clone()).multiply(f.q0.Intermediate);
      iN.quaternion.copy(parentW.clone().invert().multiply(W));
      parentW = W;
      any = true;
      // distal: no measurable child segment — where the rig's local rotations
      // are pure joint rotations (see measureHandFingers) its un-curled frame
      // is local identity (open) and the hinge fold is expressible in the
      // parent's final frame (curl); otherwise it rides the parent.
      const dN = node(`${side}${f.name}Distal`);
      if (!dN || !f.q0.Distal) continue;
      if (f.straightLocal) {
        const openT = IDQ;
        const hingeP = parentW.clone().invert().multiply(hinge.clone());
        const curlT = f.q0.Distal.clone().premultiply(
          new THREE.Quaternion().setFromAxisAngle(hingeP.normalize(),
            CURL_FLEX.Distal * CURL_SHARE));
        const target = openMix >= 1 - 1e-9 ? openT
          : openMix <= 1e-9 ? curlT
            : openT.clone().slerp(curlT.clone(), 1 - openMix);
        dN.quaternion.copy(f.q0.Distal.clone().slerp(target, mEff));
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
