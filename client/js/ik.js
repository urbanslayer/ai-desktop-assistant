// Proportion-aware arm math for gestures (pure: no three.js; stdlib-only ESM
// that runs unchanged in the browser, in `node --test`, and in any harness).
//
// Why this exists: the hand-tuned Euler keyframes in gestures.js encode the
// *sample avatar's* bone local axes and limb lengths. A different VRM — the
// owner's VRM 0.x 'Furina' model has notably longer arms, no chest bone, and
// VRM0 bone axes — lands those same numbers somewhere else entirely (arm
// not raised at all, forearm folded into the head, wrist below the chin).
// For wave/think we instead define where the HAND should end up in world
// space, relative to this rig's own head/chin/shoulders, and solve the
// shoulder->elbow->wrist chain with a 2-bone analytic IK. That works on any
// humanoid rig, VRM 0.x or 1.0, because it uses only joint positions
// measured from the rig — never a bone-axis convention.
//
// Conventions
// ───────────
// Points are plain [x, y, z] arrays in *world* space. After
// VRMUtils.rotateVRM0() the character faces +Z and her right side is -X.
// The "rig profile" (built by motion.js at attach()) carries measurements:
//
//   rig = {
//     arms: { right: { sideSign, shoulder:[x,y,z], elbow:[x,y,z],
//                      wrist:[x,y,z],            // REST pose
//                      l1, l2, len }, left: {...} },
//     shoulderWidth, headLen, headTop, head:[x,y,z], chin:[x,y,z],
//     chest:[x,y,z], bboxTop, bboxBottom,
//   }
//
// Arm keys live on gestures (g.arms = { right: { keys, osc }, left: ... }):
//   { t, target?: {ref, unit, off, abs}, pole?: [x,y,z], hand?: [x,y,z] }
// A key without `target` is the rest pose, so one-shots ease the arm up from
// and back down to rest exactly like the Euler keyframes do. Target specs put
// the wrist relative to an anchor, in rig-relative units so the gesture
// scales with any body:
//   ref:  'headTop' | 'chin' | 'shoulder' | 'chest' | 'otherElbow'
//   unit: 'arm' | 'head' | 'w'        // multiplier for `off`
//   off:  [x, y, z]                   // x is mirrored by sideSign (right=-x)
// A pole vector is the world direction the elbow bends toward.

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const smoothstep = (u) => u * u * (3 - 2 * u);

export const sub = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
export const add = (a, b) => [a[0] + b[0], a[1] + b[1], a[2] + b[2]];
export const mul = (a, s) => [a[0] * s, a[1] * s, a[2] * s];
export const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
export const len = (a) => Math.hypot(a[0], a[1], a[2]);
export const dist = (a, b) => len(sub(a, b));
export const norm = (a) => {
  const l = len(a);
  return l > 1e-9 ? [a[0] / l, a[1] / l, a[2] / l] : [0, 0, 0];
};
const anyPerp = (a) => {
  const ax = Math.abs(a[0]), ay = Math.abs(a[1]), az = Math.abs(a[2]);
  const base = ax <= ay && ax <= az ? [1, 0, 0] : ay <= az ? [0, 1, 0] : [0, 0, 1];
  return norm(sub(base, mul(a, dot(base, a))));
};

/**
 * Classic 2-bone analytic IK: shoulder S fixed, find the elbow so the chain
 * reaches the wrist target (clamped to the reachable shell), elbow bent
 * toward `pole`. Returns { elbow, wrist, dirUpper, dirLower } or null when
 * the chain is degenerate.
 * opts.maxFlexDeg caps the hinge fold (wrist cannot pass behind the
 * upper-bone line): the reach shell floor rises so the chain physically
 * cannot over-fold (knee 150 / elbow 145, docs/TOUCH.md).
 */
export function solveTwoBoneIK(S, T, l1, l2, pole, opts = {}) {
  if (!(l1 > 1e-6 && l2 > 1e-6)) return null;
  let d = sub(T, S);
  let dLen = len(d);
  if (dLen < 1e-6) { d = [0, -1, 0]; dLen = 1e-6; }
  const dir = mul(d, 1 / dLen);
  const maxR = (l1 + l2) * 0.999;
  let minR = Math.abs(l1 - l2) + (l1 + l2) * 0.002;
  if (opts.maxFlexDeg) {
    const th = (opts.maxFlexDeg * Math.PI) / 180;
    minR = Math.max(minR,
      Math.sqrt(Math.max(0, l1 * l1 + l2 * l2 + 2 * l1 * l2 * Math.cos(th))));
  }
  const reach = clamp(dLen, minR, maxR);
  const wrist = add(S, mul(dir, reach));
  const a = (l1 * l1 - l2 * l2 + reach * reach) / (2 * reach);
  const h = Math.sqrt(Math.max(0, l1 * l1 - a * a));
  let p = norm(pole || [0, 0, -1]);
  if (len(p) < 1e-6) p = anyPerp(dir);
  let n = sub(p, mul(dir, dot(p, dir)));
  n = len(n) < 1e-6 ? anyPerp(dir) : norm(n);
  const elbow = add(add(S, mul(dir, a)), mul(n, h));
  return {
    elbow, wrist,
    dirUpper: norm(sub(elbow, S)),
    dirLower: norm(sub(wrist, elbow)),
  };
}

/**
 * ANATOMICAL bend pole (docs/TOUCH.md limb-grab fix): the hinge's bend
 * plane comes from the rig's MEASURED world frame, never from a stored
 * rest perpendicular and never from a per-rig sign constant. A rest pole
 * lies on A-pose rigs (near-straight limbs -> the rest perpendicular is
 * ~zero or sideways), which is exactly how "hold her limb and it bends
 * the wrong way" happened on the owner's avatar.
 *   kind 'knee':  the knee bulges FORWARD (shin folds backward under the
 *                 thigh). Pole = character forward projected perpendicular
 *                 to the hip->foot line; when the foot is dragged so far
 *                 forward the line itself points forward, the pole becomes
 *                 UP — the knee rises up and forward like a leg lift.
 *   kind 'elbow': the elbow points BACKWARD (forearm folds toward the
 *                 front/inside, never hyperextends, never folds sideways).
 *                 Pole = backward; when the hand is dragged straight back
 *                 the pole becomes DOWN — elbow drops, the natural
 *                 hand-behind-back fold.
 * fwd/up are the rig's measured world forward (horizontal) and up.
 */
export function anatomicalPole(line, fwd, up, kind) {
  const u = norm(line);
  if (len(u) < 1e-6) return kind === 'knee' ? norm(fwd) : mul(norm(fwd), -1);
  if (kind === 'knee' && u[1] > 0.02) {
    // Foot ABOVE the hip (leg raise past horizontal, the live drag-A top):
    // the knee bulges UP-and-forward — a raised knee, foot folding back
    // under it. The old code kept bulging along forward-perp here, which
    // past horizontal reads DOWN: the solver heel-to-butt folds the leg
    // (knee below the hip while the foot is above it) — the owner's
    // "pull her leg forwards, the knee bends up, not backwards" at top
    // reach. Pole = up * forwardness + forward * height-above-hip: up at
    // the hip plane (continuous with the bridge below it), rotating
    // smoothly toward forward straight overhead (natural knee-forward
    // overhead fold). Degenerate for straight-up-BACKward lines -> fall
    // through to the general rule.
    const c = Math.max(0, dot(u, fwd));
    const d1 = Math.max(0, u[1]);
    const p = add(mul(up, c), mul(norm([fwd[0], 0, fwd[2]]), d1));
    if (len(p) > 0.05) return norm(p);
  }
  const sign = kind === 'knee' ? 1 : -1;
  const primary = mul(fwd, sign);
  const fallback = kind === 'knee' ? up : mul(up, -1);
  for (const cand of [primary, fallback]) {
    const p = sub(cand, mul(u, dot(cand, u)));
    if (len(p) > 0.15) return norm(p);
  }
  return anyPerp(u);
}

/**
 * Natural hip range for a dragged foot (docs/TOUCH.md): extension BACKWARD
 * capped at extBackDeg past the vertical (a hip only extends ~30 deg),
 * abduction (outward, sideSign = +1 out for the outer side) capped at
 * abdDeg (45). Forward / upward is unrestricted (leg lifts are natural).
 * Clamps the DIRECTION of H->T, distance preserved, so the chain stays
 * consistent through solveTwoBoneIK.
 */
export function clampHipTarget(H, T, fwd, up, outVec, { extBackDeg = 30, abdDeg = 45 } = {}) {
  const d = sub(T, H);
  const L = len(d);
  if (L < 1e-6) return T.slice();
  let dir = mul(d, 1 / L);
  // Cap ONE signed component of the UNIT direction at sin(angle) while
  // keeping the perpendicular part's direction. Replacing the component
  // in place fails: renormalising re-inflates the capped ratio (a 0.75
  // back component zeroed to 0.5 renormalises to 0.84 — the original bug).
  // Scaling the perp part by cos/tan makes dot(dir', axis) == sin(angle)
  // EXACTLY after normalisation. `axisNeg` caps the -axis side (backward),
  // the plain form caps the +axis side (outward).
  const capComp = (u, axis, deg, neg) => {
    const lim = Math.sin((deg * Math.PI) / 180);
    const a = neg ? -dot(u, axis) : dot(u, axis);
    if (a <= lim) return u;
    const perp = sub(u, mul(axis, neg ? -a : a));   // remove axis comp
    const p = len(perp);
    if (p < 1e-9) {   // straight along the capped axis: rotate off `up`
      const dwn = neg ? mul(up, -1) : up;
      return add(mul(axis, neg ? -lim : lim), mul(dwn, -Math.sqrt(1 - lim * lim)));
    }
    const b = Math.tan((deg * Math.PI) / 180) * p;
    return norm(add(perp, mul(axis, neg ? -b : b)));
  };
  dir = capComp(dir, fwd, extBackDeg, true);       // backward <= extBackDeg
  dir = capComp(dir, outVec, abdDeg, false);       // outward <= abdDeg
  return add(H, mul(norm(dir), L));
}

/** Signed perpendicular offset of a joint from its A->B line along `axis`
 *  (the anatomical QA metric: knee dot > 0 along forward, elbow dot < 0). */
export function bendSideSignM(a, joint, b, axis) {
  const line = sub(b, a);
  const lLen = len(line);
  if (lLen < 1e-6) return null;
  const u = mul(line, 1 / lLen);
  const t = clamp(dot(sub(joint, a), u), 0, lLen);
  return +dot(sub(joint, add(a, mul(u, t))), axis).toFixed(4);
}

export const cross = (a, b) => [a[1] * b[2] - a[2] * b[1],
                                a[2] * b[0] - a[0] * b[2],
                                a[0] * b[1] - a[1] * b[0]];

/** Orthonormal right-handed bone frame [u,v,w] from the bone long axis d and
 *  a twist reference r (the kneecap / olecranon direction): u = d,
 *  v = normalize(r - u(r.u)), w = u x v. Returns null when r is (near)
 *  parallel to d so the caller can pass another candidate. */
function boneFrame(d, r) {
  const dl = len(d);
  if (!(dl > 1e-9)) return null;
  const u = mul(d, 1 / dl);
  let v = sub(r, mul(u, dot(r, u)));
  if (len(v) < 0.02) return null;
  v = mul(v, 1 / len(v));
  return [u, v, cross(u, v)];
}
function boneFrameOrAny(d, r) {
  const cand = [r, [0, 1, 0], [1, 0, 0], [0, 0, 1]];
  for (const c of cand) {
    const f = boneFrame(d, c);
    if (f) return f;
  }
  return null;
}

/** Twist-locked bone rotation as world quaternion [x,y,z,w]: the UNIQUE
 *  rotation carrying frame(d0, r0) onto frame(d1, r1) — long axis AND the
 *  hinge-plane twist reference, so nothing is left to parallel transport.
 *  setFromUnitVectors-style minimal arcs fix only the axis: the roll about
 *  the bone then depends on WHERE THE POSE CAME FROM, which is exactly the
 *  owner's "the leg also twist, depending on mouse movement". R = F E^T is
 *  a function of (d0,r0,d1,r1) alone — same solved direction, same pose,
 *  no mouse history. Apply as worldQ = R * restWorldQ (pre-multiply: the
 *  bone's native internal roll rides along untouched). */
export function quatFromFrames(d0, r0, d1, r1) {
  const E = boneFrameOrAny(d0, r0);
  const F = boneFrameOrAny(d1, r1);
  if (!E || !F) return [0, 0, 0, 1];
  // R[a][b] = sum_i F_i[a] * E_i[b]  (R maps E_i -> F_i for each column i)
  const R = [[0, 0, 0], [0, 0, 0], [0, 0, 0]];
  for (let i = 0; i < 3; i++) {
    for (let a = 0; a < 3; a++) {
      for (let b = 0; b < 3; b++) R[a][b] += F[i][a] * E[i][b];
    }
  }
  // rotation matrix -> quaternion (Shepperd's method, numerically safe)
  const tr = R[0][0] + R[1][1] + R[2][2];
  let x, y, z, w;
  if (tr > 0) {
    const s = Math.sqrt(tr + 1) * 2;
    w = 0.25 * s; x = (R[2][1] - R[1][2]) / s;
    y = (R[0][2] - R[2][0]) / s; z = (R[1][0] - R[0][1]) / s;
  } else if (R[0][0] > R[1][1] && R[0][0] > R[2][2]) {
    const s = Math.sqrt(1 + R[0][0] - R[1][1] - R[2][2]) * 2;
    w = (R[2][1] - R[1][2]) / s; x = 0.25 * s;
    y = (R[0][1] + R[1][0]) / s; z = (R[0][2] + R[2][0]) / s;
  } else if (R[1][1] > R[2][2]) {
    const s = Math.sqrt(1 + R[1][1] - R[0][0] - R[2][2]) * 2;
    w = (R[0][2] - R[2][0]) / s; x = (R[0][1] + R[1][0]) / s;
    y = 0.25 * s; z = (R[1][2] + R[2][1]) / s;
  } else {
    const s = Math.sqrt(1 + R[2][2] - R[0][0] - R[1][1]) * 2;
    w = (R[1][0] - R[0][1]) / s; x = (R[0][2] + R[2][0]) / s;
    y = (R[1][2] + R[2][1]) / s; z = 0.25 * s;
  }
  const n = Math.hypot(x, y, z, w) || 1;
  return [x / n, y / n, z / n, w / n];
}

/** Signed angle (deg) about the bone long axis between two twist-reference
 *  vectors' perpendicular components — the ROLL QA metric: cap-vs-pole yaw
 *  of a solved bone (~0 on a twist-locked solve, grows with parallel
 *  transport). Degenerate (reference ~ bone axis) reads 0. */
export function twistAngleDeg(dir, refA, refB) {
  const dl = len(dir);
  if (!(dl > 1e-9)) return 0;
  const u = mul(dir, 1 / dl);
  const a = sub(refA, mul(u, dot(refA, u)));
  const b = sub(refB, mul(u, dot(refB, u)));
  if (len(a) < 0.1 || len(b) < 0.1) return 0;
  return +(Math.atan2(dot(cross(a, b), u), dot(a, b)) * 180 / Math.PI).toFixed(2);
}

/** Character-forward (horizontal, world) MEASURED FROM THE RIG'S OWN
 *  LANDMARKS at rest, never from the scene quaternion alone: VRM 1.0
 *  exports face local -z and rotateVRM0-added yaws flip the naive +z guess
 *  180 deg (owner rig: scene frame said -z while her face and toes
 *  clearly faced the +z camera — every bend plane and hip cap was mirrored
 *  and the harness gate, dotted with the SAME wrong vector, "passed").
 *  Toes point forward (+1 weight each), eyes sit in front of the head
 *  origin (+0.5). Falls back to `fallback` when the rig lacks bones. */
export function measureFrontWorld({ toes = [], eyes = [], head = null,
                                    hips = null, fallback = [0, 0, 1] }) {
  const horiz = (v) => [v[0], 0, v[2]];
  const toeC = [];
  for (const { ankle, toe } of toes) {
    const d = horiz(sub(toe, ankle));
    if (len(d) > 0.03) toeC.push(norm(d));
  }
  if (toeC.length >= 2 && len(cross(toeC[0], toeC[1])) > 1.2) toeC.length = 0; // disagree: untrusted
  if (toeC.length) {
    const f = toeC.reduce((s, v) => add(s, v), [0, 0, 0]);
    if (len(f) > 0.5) return { fwd: norm(f), src: 'toes' };
  }
  const mid = eyes.length
    ? eyes.reduce((s, v) => add(s, v), [0, 0, 0]).map((v) => v / eyes.length)
    : null;
  if (mid) {
    for (const [ref, tag] of [[head, 'eyes-head'], [hips, 'eyes-hips']]) {
      if (!ref) continue;
      const d = horiz(sub(mid, ref));
      if (len(d) > 0.01) return { fwd: norm(d), src: tag };
    }
  }
  const f = horiz(fallback);
  return { fwd: len(f) > 1e-6 ? norm(f) : [0, 0, 1], src: 'fallback' };
}

/** OWNER RULE (live drag A, FRONT camera): grabbing a FOOT and dragging the
 *  cursor UP means LEG RAISE — the foot rises toward the camera, it does not
 *  swing backward. The grab-plane ray physics actually bias a screen-up ray
 *  slightly BEHIND her (tilting the ray up rotates about the camera's
 *  pitched X axis, so fixed-depth points slide away from the camera). The
 *  measured character-forward makes this explicit: any foot target ABOVE knee height (hip - 0.45 m) gets a
 *  hip line gets a forward component added (toward camera / character
 *  front), growing linearly past the hip, CAPPED so the hip flexion stays
 *  natural (maxFlexDeg) even if the owner holds the cursor high. Legs only:
 *  hands overhead still mean reaching UP, so this is applied in _grabLeg. */
export function screenUpLegRaiseBias(H, T, fwd, { perM = 2.0, maxFlexDeg = 100,
                                                  startBelowHip = 0.45 } = {}) {
  const above = (T[1] - (H[1] - startBelowHip)) * perM;
  if (!(above > 0)) return T;
  const f = norm([fwd[0], 0, fwd[2]]);
  const f0 = dot(sub(T, H), f);                  // current signed forward offset
  const dy = T[1] - H[1];                         // + = above hip
  // cap so the solved hip flexion (angle from straight-down) never exceeds
  // maxFlexDeg: forward <= tan(maxFlex) * depth below hip (foot under hip),
  // or past-horizontal, forward <= tan(maxFlex - 90) * height above hip.
  const t = Math.tan(maxFlexDeg * Math.PI / 180);
  const fMax = dy >= 0
    ? (maxFlexDeg > 90 ? (T[1] - H[1]) * Math.tan((maxFlexDeg - 90) * Math.PI / 180)
                       : 1e-6)
    : Infinity;                   // foot below hip: pitch stays < 90 deg anyway
  const addF = Math.max(0, Math.min(above, fMax - f0));
  return addF > 0 ? add(T, mul(f, addF)) : T;
}

/** Resolve one target spec against the rig (+ runtime ctx: otherElbow). */
export function resolveTarget(spec, rig, ctx = {}) {
  const side = ctx.side || 'right';
  const arm = rig.arms[side];
  const other = rig.arms[side === 'right' ? 'left' : 'right'];
  let base;
  switch (spec.ref) {
    case 'chin': base = rig.chin; break;
    case 'headTop': base = [rig.head[0], rig.headTop, rig.head[2]]; break;
    case 'chest': base = rig.chest; break;
    case 'otherElbow': base = ctx.otherElbow || (other ? other.elbow : rig.chest); break;
    case 'shoulder':
    default: base = arm ? arm.shoulder : rig.chest; break;
  }
  const unit = spec.unit === 'head' ? rig.headLen
    : spec.unit === 'w' ? rig.shoulderWidth
    : arm ? arm.len : rig.headLen;
  const s = ctx.sideSign ?? (arm ? arm.sideSign : 1);
  const off = spec.off || [0, 0, 0];
  const p = add(base, [s * off[0] * unit, off[1] * unit, off[2] * unit]);
  return spec.abs ? add(p, spec.abs) : p;
}

const lerp3 = (a, b, u) => [a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u, a[2] + (b[2] - a[2]) * u];

/**
 * Sample one side's IK arm track at time t: interpolate the resolved world
 * wrist target / pole / hand rotation between keys (smoothstep-eased), fold
 * in target-space oscillators (the wave's arm rock; amp is a fraction of the
 * oscillator unit, eased in/out at the window edges).
 * Returns { w, target:[x,y,z]|null, pole, hand } with w = pose weight
 * (0 = rest). `ctx` carries 'otherElbow' for cross-arm refs.
 */
export function sampleArm(side, track, t, rig, { loop = false, duration = Infinity, ctx = {} } = {}) {
  if (!track || !track.keys || !track.keys.length) return null;
  const keys = track.keys;
  const arm = rig.arms[side];
  const sctx = { side, sideSign: arm ? arm.sideSign : 1, ...ctx };
  const timed = keys.map((k) => ({ ...k, target: k.target ? resolveTarget(k.target, rig, sctx) : null }));
  let time = loop ? ((t % duration) + duration) % duration : clamp(t, 0, duration);
  let a = timed[0], b = timed[timed.length - 1];
  for (let i = 0; i < timed.length - 1; i++) {
    if (time >= timed[i].t && time <= timed[i + 1].t) { a = timed[i]; b = timed[i + 1]; break; }
  }
  const span = b.t - a.t;
  const u = span > 0 ? smoothstep((time - a.t) / span) : 1;
  const wA = a.target ? 1 : 0, wB = b.target ? 1 : 0;
  const w = wA + (wB - wA) * u;
  if (w < 1e-4) return { w: 0, target: null, pole: null, hand: null };
  const shape = a.target || b.target;
  const target = lerp3(a.target || shape, b.target || shape, u);
  // pole fallback mirrors solveTwoBoneIK's own default: a track whose keys
  // carry no pole (the D2 framing envelope sample) must not crash the page
  const pole = lerp3(norm(a.pole || b.pole || [0, 0, -1]),
                     norm(b.pole || a.pole || [0, 0, -1]), u);
  const hand = (a.hand || b.hand) ? lerp3(a.hand || b.hand, b.hand || a.hand, u) : null;
  const oscs = track.osc ? (Array.isArray(track.osc) ? track.osc : [track.osc]) : [];
  for (const o of oscs) {
    if (t < o.from || t > o.until) continue;
    const edge = clamp(Math.min(t - o.from, o.until - t) / 0.25, 0, 1);
    const wob = Math.sin((t - o.from) * o.freq * Math.PI * 2) * o.amp * smoothstep(edge);
    target[o.axis % 3] += wob * (o.unit === 'w' ? rig.shoulderWidth : arm ? arm.len : rig.headLen);
  }
  return { w, target, pole, hand };
}

/**
 * The world-space box the IK gestures sweep (wave is the widest), computed by
 * numerically sampling the gesture arm tracks against this rig. Used for
 * gesture-aware camera framing in index.html: nothing inside the box may
 * leave the canvas at the default window size. handR approximates the hand's
 * own size so the *fingertips*, not just the wrist bone, fit inside.
 */
export function gestureEnvelope(rig, armsByName, durations) {
  const arm = rig.arms.right || rig.arms.left;
  const L = arm ? arm.len : 0.5;
  const handR = Math.max(0.45 * rig.headLen, 0.35 * L);
  let yTop = rig.headTop + handR;
  let xHalf = rig.shoulderWidth / 2 + handR;
  for (const [name, g] of Object.entries(armsByName)) {
    const tracks = g.arms || g;
    const dur = durations[name] || g.duration || 3.5;
    for (const side of ['right', 'left']) {
      const track = tracks[side];
      if (!track) continue;
      for (let t = 0; t <= dur; t += 0.05) {
        const s = sampleArm(side, track, t, rig, { loop: !!g.loop, duration: dur });
        if (!s || !s.target || s.w < 0.5) continue;
        yTop = Math.max(yTop, s.target[1] + handR);
        xHalf = Math.max(xHalf, Math.abs(s.target[0]) + handR);
      }
    }
  }
  return { yTop, xHalf, yBottom: Math.min(rig.bboxBottom, 0) };
}
