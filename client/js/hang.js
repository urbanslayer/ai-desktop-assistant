// hang.js — hang from the held hand (round HG1-A fix2, docs/HANG.md).
//
// PURE module: no three.js import, no DOM, no Math.random (the node tests
// run it under plain `node --test`). THREE is passed in by the caller,
// exactly like PoseLayer takes it. Every frame the pose layer RESTORES the
// rest pose and composes clamped offsets — nothing here accumulates.
//
// fix2 design: the held ARM is NOT posed here — it stays in the proven
// grab IK (pose.setTarget) with the target straight above the held
// shoulder (hangArmTarget). This module owns the BODY pose (hangBones:
// torso side bend, head, free arm, legs) and the SCENE-level swing/lift:
// hangScene rotates vrm.scene by R(theta) composed with the base quat,
// hangPin (run AFTER vrm.update) translates the scene so the RAW held
// hand lands on the pivot — measured every frame, never accumulated.
//
// Pieces:
//   hangShouldStart(st)   pure trigger: arm grab, cursor beyond the reach
//                         clamp by > HANG.PULL_PX*scale for >= HANG.PULL_MS
//   makeHang()            the state object (phase machine + pendulum)
//   hangBegin/hangMove/hangEnd/hangStep
//                         state transitions + the fixed-step (120 Hz)
//                         deterministic pendulum  θ'' = −(g/L)sinθ − cθ'
//                         − a_x cosθ / L
//   hangBones(h, T, m)    writes the BODY hang pose onto NORMALIZED bones
//                         (world-space arc rule; null-guarded every bone)
//   hangArmTarget(h,T,m)  the grab-IK target: upperArm joint + model-up ·
//                         0.97·arm, x 20% toward the hips midline, z just
//                         FORWARD of the head (scene-local; reachable).
//                         Caches the constant whole-body roll h.phi0.
//   hangScene(h, T, vrm)  scene quaternion = R(w·phi0 + theta) · baseQuat
//   hangPin(h, T, vrm)    AFTER vrm.update: translate the scene so the
//                         raw held hand sits at the pivot world point
//   hangLiftM(...)        how far the hang pose lifts the hand (m)

export const HANG = {
  PULL_PX: 70,                       // pull-away threshold, CSS px @ scale 1
  PULL_MS: 100,                      // sustained beyond-threshold time
  G: 9.81,
  ZETA: 0.30,                        // damping: one flick settles ~2.5 s
  THETA_MAX: 40 * Math.PI / 180,     // |θ| clamp (spec: 40 deg)
  OMEGA_MAX: 8,                      // rad/s clamp
  AX_MAX: 30,                        // m/s² clamp on window acceleration
  AY_MAX: 30,
  STEP: 1 / 120,                     // fixed pendulum step (spec: 120 Hz)
  BLEND_IN: 0.25,                    // pose blend in (spec)
  BLEND_OUT: 0.35,                   // pose blend out (spec)
  DROP_S: 0.35,                      // landing phase after release (spec)
  DIP: 0.05,                         // landing dip, m
  DIP_S: 0.22,
  L_MIN: 0.55, L_MAX: 1.15,          // hand→hips clamp, m
  STRETCH: 0.06,                     // vertical-accel bob, m per m/s²
  STRETCH_MAX: 0.12,
  SAMPLE_S: 0.5,                     // window-sample memory, s
  VEL_TAU: 0.08,                     // velocity smoothing, s
  ACC_TAU: 0.10,                     // acceleration smoothing, s
  STALE_S: 1.5,                      // no sample + pointerup -> page ends
  LIFT_MAX: 0.9,                     // lift clamp, m
  ELBOW_MAX: 15 * Math.PI / 180,     // held-elbow flex clamp (spec: <=15°)
  ELBOW_OUT_MAX: 90 * Math.PI / 180, // landing-blend elbow cap (spec: <=90°)
  SHRUG: 0.10,                       // held-shoulder raise (m): the hand is
                                     // pinned to the pivot, so raising the
                                     // shoulder is the only lever that puts
                                     // arm length into the hand-over-crown
                                     // margin (P1; jahoda's shoulder->crown
                                     // stack ~0.285 m ≈ its arm length).
                                     // fix2d: with the arm ABDUCTED beside the
                                     // head the hand no longer needs the full
                                     // 0.24 m raise to clear the crown — 0.10 m
                                     // keeps the margin on both rigs, keeps the
                                     // hips under the hand within 5 cm (the
                                     // shrug's hang-axis tilt), and keeps the
                                     // shoulder joint from looking stretched.
  LAG_K: 0.16,                       // secondary-lag gain (rad per rad/s)
  LAG_TAU: 0.12,                     // secondary-lag smoothing, s
  ABDUCT: 0.10,                      // held hand OUTWARD of the held shoulder
                                     // (m, scene-local x AWAY from the body
                                     // midline): the held arm rises BESIDE
                                     // the head, not straight over it, so in
                                     // the camera plane the forearm/hand is
                                     // clear of the head + hat/hair that hid
                                     // it when the target was level with the
                                     // shoulder (jahoda's big hat). The
                                     // constant phi0 grows with it (the hips
                                     // still hang under the hand). 0.10 m puts
                                     // the real rigs' phi0 at ~-24 deg (<= 25)
                                     // and clears the head on the settled AND
                                     // right-swing (+theta) frames, where the
                                     // head swings toward the pinned hand.
  ARM_REACH: 1.0,                    // held-arm target: full arm length —
                                     // with the post-solve straighten cap at
                                     // 0 deg (hangStraightenElbow) the held
                                     // arm renders fully extended, so the
                                     // hand sits at the (forward) target and
                                     // the shoulder->hand margin is the full
                                     // arm length (P1: hand over the crown)
  TORSO_BEND: 0,     // side bend toward the held arm
  HEAD_TILT: 5 * Math.PI / 180,      // head up/toward the hand
  FREE_ARM: 18 * Math.PI / 180,      // free-arm hang spread
  KNEE_FLEX: 15 * Math.PI / 180,     // legs hang with small knee flex (<=15°)
  TOE_POINT: 24 * Math.PI / 180,     // toes down
};

const clamp = (v, lo, hi) => (v < lo ? lo : v > hi ? hi : v);

export const ARM_PARTS = new Set(['hand_l', 'hand_r', 'arm_l', 'arm_r']);
export const partSide = (part) =>
  (part === 'hand_l' || part === 'arm_l') ? 'left'
    : (part === 'hand_r' || part === 'arm_r') ? 'right' : null;

/**
 * Pure trigger (spec "Trigger"): an ACTIVE ARM grab whose raw cursor sits
 * beyond the reach-clamped IK target by more than HANG.PULL_PX*scale for at
 * least HANG.PULL_MS. st = {grabbing, part, beyondPx, beyondMs, scale}.
 * In-reach grabs (beyondPx <= threshold) NEVER hang.
 */
export function hangShouldStart(st) {
  if (!st || !st.grabbing) return false;
  if (!ARM_PARTS.has(st.part)) return false;
  const thr = HANG.PULL_PX * Math.max(0.4, st.scale || 1);
  return st.beyondPx > thr && st.beyondMs >= HANG.PULL_MS;
}

/**
 * The hang gate (round HG1 safety net): the hang pose is unfinished, so the
 * page never starts a hang unless it is enabled. Enabled by ?hang=1 (the
 * desktop app appends it from desktop.hang — desktop.py avatar_page_url);
 * anything else (absent, 0, false, …) leaves grabs past reach as normal
 * grabs. Pure + URLSearchParams-based so node --test can cover it.
 */
export function hangAllowed(search) {
  const v = new URLSearchParams(search || '').get('hang');
  return v === '1' || v === 'true' || v === 'yes' || v === 'on';
}

export function makeHang() {
  return {
    phase: 'idle',            // idle | in | hang | out
    w: 0,                     // pose blend weight 0..1
    theta: 0, omega: 0,       // pendulum state
    t: 0, acc: 0,             // fixed-step accumulator
    L: 0.9,                   // hand→hips length, m (clamped L_MIN..L_MAX)
    pxPerM: 600,              // current canvas px/m (px→m for a_x)
    samples: [],              // {x, y, t} window samples, screen px
    vel: null,                // smoothed velocity, px/s
    ax: 0, ay: 0,             // smoothed acceleration, m/s²
    lift: 0,                  // vertical bob from a_y, m
    lag: 0,                   // secondary-lag spring (legs/free arm), rad
    pivotWorld: null,         // [x,y,z] world point the hand hangs from
    basePos: null, baseQuat: null,   // scene transform at begin (restore)
    side: 'right',
    lift0: 0,                 // lift at begin (drop reference)
    floorY: null,             // rest foot-line world y (gate floor reference)
    dropT: 0,
    lastSample: -1e9,         // s, page clock
    pointerUp: false,
    phi0: 0,                  // constant whole-body roll (rad), hangArmTarget
    phi0Set: false,           // phi0 computed for this hang
    _hipsRest: null,          // hips local rest position (hips shift)
  };
}

export function hangBegin(h, o) {
  h.phase = 'in'; h.w = 0;
  h.theta = 0; h.omega = 0; h.acc = 0; h.lag = 0;
  h.phi0 = 0; h.phi0Set = false; h._hipsRest = null;
  h.L = clamp(o.L ?? 0.9, HANG.L_MIN, HANG.L_MAX);
  h.pxPerM = Math.max(1, o.pxPerM || 600);
  h.samples = []; h.vel = null; h.ax = 0; h.ay = 0; h.lift = 0;
  h.pivotWorld = o.pivotWorld ? o.pivotWorld.slice() : null;
  h.basePos = o.basePos ? o.basePos.slice() : null;
  h.baseQuat = o.baseQuat ? o.baseQuat.slice() : null;
  h.side = o.side === 'left' ? 'left' : 'right';
  h.lift0 = Math.max(0, o.lift || 0);
  h.floorY = o.floorY != null ? o.floorY : null;
  h.dropT = 0; h.pointerUp = false;
  h.lastSample = o.t ?? 0;
}

/** A window-position sample from the desktop (screen px, ms clock). */
export function hangMove(h, x, y, tMs) {
  const t = (Number(tMs) || 0) / 1000;
  h.samples.push({ x: +x || 0, y: +y || 0, t });
  const cut = t - HANG.SAMPLE_S;
  while (h.samples.length > 2 && h.samples[0].t < cut) h.samples.shift();
  h.lastSample = t;
}

export function hangEnd(h) {
  if (h.phase === 'in' || h.phase === 'hang') {
    h.phase = 'out'; h.dropT = 0;
  }
}

/**
 * Stale-sample safety: if no sample arrived for STALE_S the hang ends. This
 * fires regardless of pointerUp — the desktop feed heartbeats while
 * HANGING, so a dead feed (compositor stole the pointer, page lost the
 * events) still ends the hang instead of freezing it mid-swing.
 */
export function hangStale(h, nowS) {
  return (h.phase === 'in' || h.phase === 'hang')
    && nowS - h.lastSample > HANG.STALE_S;
}

// ── pendulum (pure, fixed step, deterministic) ─────────────────────────
function accelFromSamples(h, dt) {
  const s = h.samples;
  if (s.length < 2 || dt <= 0) { h.vel = null; h.ax = 0; h.ay = 0; return; }
  const a = s[0], b = s[s.length - 1];
  const span = b.t - a.t;
  if (span <= 1e-4) return;
  // raw velocity over the whole memory window (no single-sample spikes)
  const vx = (b.x - a.x) / span, vy = (b.y - a.y) / span;
  const k = 1 - Math.exp(-dt / HANG.VEL_TAU);
  if (!h.vel) h.vel = { x: vx, y: vy };
  else { h.vel.x += (vx - h.vel.x) * k; h.vel.y += (vy - h.vel.y) * k; }
  // acceleration = d(smoothed velocity)/dt, smoothed again, px→m
  const inv = 1 / h.pxPerM;
  const axRaw = (h.vel.x - (h._pvx ?? h.vel.x)) / Math.max(dt, 1e-3) * inv;
  const ayRaw = (h.vel.y - (h._pvy ?? h.vel.y)) / Math.max(dt, 1e-3) * inv;
  h._pvx = h.vel.x; h._pvy = h.vel.y;
  const ka = 1 - Math.exp(-dt / HANG.ACC_TAU);
  h.ax += (clamp(axRaw, -HANG.AX_MAX, HANG.AX_MAX) - h.ax) * ka;
  h.ay += (clamp(ayRaw, -HANG.AY_MAX, HANG.AY_MAX) - h.ay) * ka;
}

function pendStep(h) {
  const wn = Math.sqrt(HANG.G / h.L);
  const alpha = -(HANG.G / h.L) * Math.sin(h.theta)
    - 2 * HANG.ZETA * wn * h.omega
    - h.ax * Math.cos(h.theta) / h.L;
  h.omega = clamp(h.omega + alpha * HANG.STEP, -HANG.OMEGA_MAX, HANG.OMEGA_MAX);
  h.theta = clamp(h.theta + h.omega * HANG.STEP, -HANG.THETA_MAX, HANG.THETA_MAX);
}

/**
 * Advance the state machine by dt (s). Returns the phase AFTER the step.
 * 'in' blends the pose in over BLEND_IN, 'hang' runs the pendulum, 'out'
 * blends out over BLEND_OUT while the landing drop runs, then 'idle'.
 */
export function hangStep(h, dt) {
  if (h.phase === 'idle') return h.phase;
  h.t += dt;
  accelFromSamples(h, dt);
  // vertical acceleration adds a small stretch/bob only (spec)
  h.lift = clamp(HANG.STRETCH * -h.ay, 0, HANG.STRETCH_MAX);
  // secondary lag spring (legs / free arm trail the swing)
  const lagTarget = clamp(-HANG.LAG_K * h.omega, -0.5, 0.5);
  h.lag += (lagTarget - h.lag) * (1 - Math.exp(-dt / HANG.LAG_TAU));
  if (h.phase === 'in') {
    h.w = Math.min(1, h.w + dt / HANG.BLEND_IN);
    if (h.w >= 1) h.phase = 'hang';
  } else if (h.phase === 'hang') {
    h.acc += dt;
    let guard = 0;
    while (h.acc >= HANG.STEP && guard++ < 240) { pendStep(h); h.acc -= HANG.STEP; }
  } else if (h.phase === 'out') {
    h.dropT += dt;
    h.w = Math.max(0, h.w - dt / HANG.BLEND_OUT);
    h.acc += dt;
    let guard = 0;
    while (h.acc >= HANG.STEP && guard++ < 240) { pendStep(h); h.acc -= HANG.STEP; }
    if (h.w <= 0 && h.dropT >= HANG.DROP_S) {
      h.phase = 'idle'; h.theta = 0; h.omega = 0; h.lift = 0; h.lag = 0;
      h.samples = []; h.vel = null; h.ax = 0; h.ay = 0;
      h.finalFrame = true;   // hangBones writes ONE exact rest frame next
    }
  }
  return h.phase;
}

// ── pose (bone writes) ──────────────────────────────────────────────────
// World-space arc rule (the pose.js _autoTorso rule): target local =
// parentWorldQ⁻¹ · (arcQuat · liveWorldQ), written as rest · (rest⁻¹ ·
// local). arcQuat is a MINIMAL rotation that brings the bone's limb axis
// onto a world direction, so every rig (VRM1, VRM0-mirrored, sparse) gets
// the same world pose; angles are clamped against the rest deviation.

function _nb(m, bone) { return m._node ? m._node(bone) : null; }

// rest quaternion for a bone: motion._rest when the rig registered it,
// else a one-time snapshot (the first hang frame runs at w≈0, so the live
// quaternion IS the rest then). Sparse rigs simply lack the bone.
function _rest(m, h, bone, node) {
  if (!h.rests) h.rests = {};
  if (!h.rests[bone]) {
    h.rests[bone] = m._rest?.get?.(bone)?.clone() || node.quaternion.clone();
  }
  return h.rests[bone];
}

function _limbAxisWorld(node, T) {
  // The limb axis is the bone's OWN direction to its child joint (elbow /
  // wrist / knee / ankle) measured in WORLD space. Rigs disagree on which
  // local axis the chain extends along (jahoda's normalized arms run along
  // -X, the fake test rigs along -Y), so measure it instead of assuming
  // (0,-1,0) — the wrong axis made every real-rig arc land sideways.
  const a = node.getWorldPosition(new T.Vector3());
  for (const c of node.children || []) {
    const b = c.getWorldPosition(new T.Vector3());
    const d = b.sub(a);
    if (d.lengthSq() > 1e-10) return d.normalize();
  }
  const q = node.getWorldQuaternion(new T.Quaternion());
  return new T.Vector3(0, -1, 0).applyQuaternion(q).normalize();
}

function _arcTo(axisFrom, axisTo, maxAngle, T) {
  // minimal rotation axisFrom→axisTo, angle-clamped
  const q = new T.Quaternion().setFromUnitVectors(axisFrom, axisTo);
  const ang = 2 * Math.acos(clamp(Math.abs(q.w), -1, 1));
  if (ang > maxAngle && ang > 1e-6) {
    const s = maxAngle / ang;
    q.setFromAxisAngle(new T.Vector3(q.x, q.y, q.z).normalize(),
                       2 * Math.acos(clamp(q.w, -1, 1)) * s);
  }
  return q;
}

function _writeArc(node, rest, arcQuat, w, T) {
  // local = parentWorldQ⁻¹ · (arcQuat · worldQ); blend rest→local by w
  const worldQ = node.getWorldQuaternion(new T.Quaternion());
  const parentQ = (node.parent || node)
    .getWorldQuaternion(new T.Quaternion());
  const local = parentQ.clone().invert()
    .multiply(arcQuat.clone().multiply(worldQ));
  const out = rest.clone().slerp(local, w);
  node.quaternion.copy(out);
}

function _writeLocal(node, rest, relQuat, w) {
  // rest · relQuat blended by w (screen-plane arcs, no world solve)
  node.quaternion.copy(rest).slerp(
    rest.clone().multiply(relQuat), w);
}

/**
 * The pendulum part of the roll hangScene applies about the camera axis
 * (world Z): theta, eased by the landing blend during 'out'. hangScene
 * adds the constant body roll w·phi0 on top (fix2c); this is only the
 * swing term. hangBones counter-rotates the torso chain so the legs/arms
 * hang world-down while the whole body rolls by phi0+theta.
 */
export function hangSwingRoll(h) {
  const a = h.theta;
  if (h.phase === 'out') {
    const k = clamp(h.dropT / HANG.DROP_S, 0, 1);
    return a * (1 - k * k);
  }
  return a;
}

/**
 * Write the BODY hang pose onto normalized bones. m = AvatarMotion (bone
 * cache via _node, rig lengths). h.w is the blend weight. The held ARM is
 * NOT written here — the grab IK drives it toward hangArmTarget(). Returns
 * the held hand's world position (Vector3-like array) for QA, or null.
 */
export function hangBones(h, T, m) {
  const w = h.w;
  if (h.finalFrame) {
    // ONE exact rest frame after exit (the grab-release rule): every bone
    // this layer ever wrote returns to EXACTLY rest, then the flag clears.
    h.finalFrame = false;
    if (m && m.vrm) {
      for (const bone of Object.keys(h.rests || {})) {
        const nb = _nb(m, bone);
        if (nb) nb.quaternion.copy(h.rests[bone]);
      }
      const hp = _nb(m, 'hips');
      if (hp && h._hipsRest) hp.position.copy(h._hipsRest);
      const ua = _nb(m, `${h.side}UpperArm`);
      if (ua && h._armRest) ua.position.copy(h._armRest);
    }
    return null;
  }
  if (w <= 0 || !m || !m.vrm) return null;
  // fresh world matrices: the arcs below measure live bone directions
  m.vrm.scene.updateMatrixWorld(true);
  const side = h.side, other = side === 'right' ? 'left' : 'right';
  const down = new T.Vector3(0, -1, 0);
  const zAx = new T.Vector3(0, 0, 1);
  const sign = side === 'right' ? 1 : -1;   // screen-right for the held side
  const R = (bone, node) => _rest(m, h, bone, node);

  // torso: this small fixed side bend (<= TORSO_BEND) toward the held arm;
  // the swing itself is carried by hangScene's scene rotation, never the
  // spine/chest (no other bone carries theta).
  const spN = _nb(m, 'spine');
  if (spN) _writeLocal(spN, R('spine', spN),
    new T.Quaternion().setFromAxisAngle(zAx, -sign * HANG.TORSO_BEND), w);
  const chN = _nb(m, 'chest') || _nb(m, 'upperChest');
  if (chN) _writeLocal(chN, R('chest', chN),
    new T.Quaternion().setFromAxisAngle(zAx, -sign * HANG.TORSO_BEND * 0.5), w);
  // P1 shrug: raise the held shoulder by SHRUG m. The hand is pinned to
  // the pivot, so the hand-over-crown margin is (arm length - shoulder->
  // crown stack); on jahoda that stack (~0.285 m) nearly equals the arm,
  // leaving 4 px. Raising the shoulder raises the hand (and nothing else)
  // relative to the crown — the captured cause was "shoulder bone not
  // raising". Restored exactly on the finalFrame.
  const uaN = _nb(m, `${side}UpperArm`);
  if (uaN) {
    if (!h._armRest) h._armRest = uaN.position.clone();
    uaN.position.copy(h._armRest);
    uaN.position.y += HANG.SHRUG * w;
  }
  // head: tilts UP (pitch only) — the lateral component was removed in
  // fix2b: it leaned hips->head and, through the pinned hand, dragged the
  // body off the pendulum line on every rig
  const hdN = _nb(m, 'head');
  if (hdN) {
    const q = new T.Quaternion().setFromEuler(new T.Euler(
      -HANG.HEAD_TILT * 0.6, 0, 0));
    _writeLocal(hdN, R('head', hdN), q, w);
  }
  // free arm: hangs relaxed, slightly spread, soft elbow
  const fUp = _nb(m, `${other}UpperArm`);
  if (fUp) {
    const ax = _limbAxisWorld(fUp, T);
    const spread = new T.Vector3(-sign * Math.sin(HANG.FREE_ARM),
                                 -Math.cos(HANG.FREE_ARM), 0).normalize();
    _writeArc(fUp, R(`${other}UpperArm`, fUp),
      _arcTo(ax, spread, Math.PI, T), w, T);
  }
  const fLo = _nb(m, `${other}LowerArm`);
  if (fLo) {
    const ax = _limbAxisWorld(fLo, T);
    _writeArc(fLo, R(`${other}LowerArm`, fLo),
      _arcTo(ax, down, HANG.ELBOW_MAX * 1.4, T), w, T);
  }
  // legs: hang with small knee flex + toes down, trailing the swing (lag)
  for (const sd of ['left', 'right']) {
    const ul = _nb(m, `${sd}UpperLeg`);
    if (ul) {
      const ax = _limbAxisWorld(ul, T);
      _writeArc(ul, R(`${sd}UpperLeg`, ul),
        _arcTo(ax, down, Math.PI, T), w, T);
    }
    const ll = _nb(m, `${sd}LowerLeg`);
    if (ll) {
      const ax = _limbAxisWorld(ll, T);
      const flex = new T.Vector3(0, -1, 0.35).normalize();
      _writeArc(ll, R(`${sd}LowerLeg`, ll),
        _arcTo(ax, flex, HANG.KNEE_FLEX + Math.abs(h.lag), T), w, T);
    }
    const ft = _nb(m, `${sd}Foot`);
    if (ft) {
      const q = new T.Quaternion().setFromAxisAngle(new T.Vector3(1, 0, 0),
        HANG.TOE_POINT + h.lag * 0.5);
      _writeLocal(ft, R(`${sd}Foot`, ft), q, w);
    }
  }

  const hand = _nb(m, `${side}Hand`);
  return hand ? hand.getWorldPosition(new T.Vector3()).toArray() : null;
}

/**
 * The grab-IK target for the held arm while hanging (fix2c), computed
 * ENTIRELY in SCENE-LOCAL coordinates — scene.worldToLocal of the world
 * positions of the upperArm joint, the hips and the head, never bone
 * .position (which lives in the bone's PARENT frame, not scene-local).
 *
 * Target = upperArm joint + model-up · (1.0·armLen), x level with the
 * shoulder and z = max(upperArm.z, head.z) + 0.03 along the model's
 * FORWARD direction (VRM0 after rotateVRM0 and VRM1 both face scene-local
 * +Z), so the hand is never hidden BEHIND the head/hat. The af4dc23 target
 * put the hand straight above the HIPS: from the right shoulder that forced
 * the arm to cross diagonally over the head ('hands at her face', the hand
 * behind the head on a +Z camera). The 0.2-inward x pull of fix2c then
 * leaned the whole arm ~10-17 deg off the shoulder->crown axis (captured:
 * the hand 33-40 px BESIDE that axis, only 7-15 px above the crown); with
 * the hand pinned to the pivot the lean is pure loss — the hand now sits
 * level with its OWN shoulder, directly over the head on the rolled axis.
 *
 * Reachable: if |target - joint| > 1.0·armLen the RISE is shortened,
 * never the lateral offset. Side effect (fix2c): the FIRST call caches
 * the constant whole-body roll phi0 — the signed roll about the camera
 * view axis that turns scene-local (target - hips) straight up, so the
 * hips end directly below the hand (hangScene applies it). The old
 * per-frame live-bone measurement fed back on itself (rig-dependent
 * 16-32 deg); this one is pure geometry, computed once per hang.
 * Returns [x,y,z] world or null.
 */
export function hangArmTarget(h, T, m, side) {
  if (!m || !m.vrm || !m.vrm.scene) return null;
  const upN = _nb(m, `${side}UpperArm`);
  if (!upN) return null;
  const scene = m.vrm.scene;
  scene.updateMatrixWorld(true);
  const S = upN.getWorldPosition(new T.Vector3());   // glenohumeral joint
  const arm = m.rig?.arms?.[side];
  let len = arm ? arm.l1 + arm.l2 : 0;
  if (!(len > 0.05)) {
    // sparse rig without measured arm lengths: measure upperArm -> hand
    const handN = _nb(m, `${side}Hand`);
    len = handN ? S.distanceTo(handN.getWorldPosition(new T.Vector3())) : 0;
  }
  len = Math.max(0.2, len);
  const reach = HANG.ARM_REACH * len;
  // scene-local joint / hips (body midline) / head (forward reference)
  const j = scene.worldToLocal(S.clone());
  const hipN = _nb(m, 'hips');
  const hip = hipN
    ? scene.worldToLocal(hipN.getWorldPosition(new T.Vector3())) : null;
  const headN = _nb(m, 'head');
  const head = headN
    ? scene.worldToLocal(headN.getWorldPosition(new T.Vector3())) : null;
  // x: OUTWARD of the shoulder (scene-local x AWAY from the body midline)
  // so the held forearm/hand rises BESIDE the head, clear of the head +
  // hat/hair in the camera plane (fix2d). The midline is the hips'
  // scene-local x; the held shoulder already sits on its side of it, so
  // push further that way by HANG.ABDUCT. Level-with-shoulder (fix2c) put
  // the hand straight over the head after the phi0 roll — jahoda's hat hid
  // it. The outward push grows phi0 (the hips still hang under the hand).
  const midX = hip ? hip.x : 0;
  const outward = Math.abs(j.x - midX) > 1e-6
    ? Math.sign(j.x - midX) : (side === 'right' ? -1 : 1);
  const tx = j.x + outward * HANG.ABDUCT;
  // z: 0.03 m FORWARD of whichever of shoulder/head sits further forward
  // (both VRM conventions face scene-local +Z) — the hand never hides
  // behind the head from the +Z camera
  const tz = Math.max(j.z, head ? head.z : j.z) + 0.03;
  // y: the full rise over the shoulder; if the 3D distance exceeds the
  // reach, shorten the RISE (keep the lateral offsets) so the hand stays
  // over its own shoulder instead of landing short of the target
  let ty = j.y + reach;
  const dxz2 = (tx - j.x) * (tx - j.x) + (tz - j.z) * (tz - j.z);
  const d3 = Math.hypot(tx - j.x, ty - j.y, tz - j.z);
  if (d3 > reach) ty = j.y + Math.sqrt(Math.max(0, reach * reach - dxz2));
  const target = scene.localToWorld(new T.Vector3(tx, ty, tz));
  // constant whole-body roll (fix2c): signed roll about the camera view
  // axis (world Z) that points (target - hips) straight up, so the hips end
  // directly below the held hand. The roll is composed as R(roll)·baseQuat
  // (a WORLD roll), so v must be expressed in the world/camera frame: apply
  // the captured baseQuat to the scene-local v first. For a non-rotated
  // scene (VRM 1) baseQuat is identity and this reduces to the scene-local
  // atan2; for the VRM 0 180°-yaw scene it flips x, giving the right sign.
  // Computed ONCE per hang from this geometry and cached (h.phi0).
  if (hip && !h.phi0Set) {
    const v = new T.Vector3(tx - hip.x, ty - hip.y, tz - hip.z);
    if (h.baseQuat) v.applyQuaternion(new T.Quaternion().fromArray(h.baseQuat));
    const vx = v.x, vy = v.y;
    if (vx * vx + vy * vy > 1e-8) {
      h.phi0 = Math.atan2(vx, vy);
      h.phi0Set = true;
    }
  }
  return target.toArray();
}

/**
 * Scene-level swing (fix2c): vrm.scene quaternion = R(roll) composed with
 * the scene's base rotation captured at hangBegin — VRMUtils.rotateVRM0
 * puts a 180° yaw on vrm.scene, and copying R alone threw that away (she
 * hung facing away), so the compose keeps the facing. The roll about the
 * camera view axis (world Z for this page's camera) is
 *
 *     roll = w · phi0 + hangSwingRoll(h)
 *
 * where phi0 is the CONSTANT whole-body roll hangArmTarget caches from
 * the model-frame geometry (the roll that puts the hips directly under
 * the held hand at theta=0) and w is the existing in/out blend weight, so
 * the roll eases in with the pose and eases back out with it. hangSwingRoll
 * carries the pendulum theta (eased on landing). On exit w -> 0 and the
 * eased theta -> 0, so the roll returns to baseQuat by the short path
 * (R(roll) -> identity; the quaternion product is continuous, and the
 * double-cover sign is handled by composing rather than slerping). The
 * POSITION is owned by hangPin (it needs the post-vrm.update raw hand).
 */
export function hangScene(h, T, vrm) {
  const scene = vrm.scene;
  if (h.phase === 'idle' || !h.pivotWorld) {
    if (h.basePos) scene.position.fromArray(h.basePos);
    if (h.baseQuat) scene.quaternion.fromArray(h.baseQuat);
    return;
  }
  const baseQ = h.baseQuat ? new T.Quaternion().fromArray(h.baseQuat)
                           : new T.Quaternion();
  const roll = h.w * (h.phi0 || 0) + hangSwingRoll(h);
  const R = new T.Quaternion().setFromAxisAngle(new T.Vector3(0, 0, 1), roll);
  scene.quaternion.copy(R.clone().multiply(baseQ));
}

/**
 * Post-solve elbow straightening (fix2 D2): the grab CCD keeps its
 * anatomical pole, which folds the elbow (~87 deg) when the target is
 * near-full reach straight overhead. While hanging, rotate the held lower
 * arm's WORLD quat back toward collinearity with the upper arm until the
 * flex is at most HANG.ELBOW_MAX, and write it back as a local (parentWorldQ
 * inverse) on the NORMALIZED bone — this is the LAST write to the held
 * arm before vrm.update copies normalized -> raw, so nothing re-folds the
 * rendered elbow afterwards. Returns the removed flex in rad, or 0.
 */
export function hangStraightenElbow(h, T, vrm) {
  if ((h.phase !== 'in' && h.phase !== 'hang' && h.phase !== 'out')
      || !vrm?.humanoid) return 0;
  // during the landing blend the grab IK eases toward rest and can fold
  // past the hang cap; the spec only demands <= 90 deg there. While hung
  // the cap is 0: the held arm renders fully extended so the whole arm
  // length goes into the hand-over-crown margin (P1).
  const cap = h.phase === 'out' ? HANG.ELBOW_OUT_MAX : 0;
  const upN = vrm.humanoid.getNormalizedBoneNode?.(`${h.side}UpperArm`);
  const loN = vrm.humanoid.getNormalizedBoneNode?.(`${h.side}LowerArm`);
  const handN = vrm.humanoid.getNormalizedBoneNode?.(`${h.side}Hand`);
  if (!upN || !loN || !loN.parent) return 0;
  // flex measured from JOINT POSITIONS (upper->elbow, elbow->hand): that is
  // what the render and the QA gate see; the bone-axis quaternion angle
  // differs by the lower arm's local offset and left a few degrees over.
  const upW = upN.getWorldPosition(new T.Vector3());
  const elW = loN.getWorldPosition(new T.Vector3());
  const hdW = handN ? handN.getWorldPosition(new T.Vector3()) : null;
  const v1 = elW.clone().sub(upW);
  const v2 = hdW ? hdW.clone().sub(elW) : null;
  if (v1.lengthSq() < 1e-10 || !v2 || v2.lengthSq() < 1e-10) return 0;
  v1.normalize(); v2.normalize();
  const flex = Math.acos(clamp(v1.dot(v2), -1, 1));
  if (flex <= cap) return 0;
  const axis = v1.clone().cross(v2);
  if (axis.lengthSq() < 1e-8) return 0;      // hyperextended: leave it
  axis.normalize();
  const wl = loN.getWorldQuaternion(new T.Quaternion());
  const wl2 = new T.Quaternion().setFromAxisAngle(axis, -(flex - cap))
    .multiply(wl);
  const pq = loN.parent.getWorldQuaternion(new T.Quaternion());
  loN.quaternion.copy(pq.invert().multiply(wl2));
  return flex - cap;
}

/**
 * Scene-level lift/pin (fix2), run AFTER vrm.update: measure the RAW held
 * hand's world position (vrm.humanoid.getRawBoneNode — what the skinned
 * mesh actually draws) and translate the scene by (pivot - rawHand) so the
 * hand sits exactly on the pinned point (pivot + lift + a_y bob). The
 * translation is recomputed from the measurement every frame — no
 * feedback, no accumulation. On 'out' the pinned point eases back toward
 * where the hand sits with the scene at its base transform (the landing
 * drop), plus the landing dip.
 */
export function hangPin(h, T, vrm) {
  const scene = vrm.scene;
  if (h.phase === 'idle' || !h.pivotWorld) return;
  const hb = vrm.humanoid?.getRawBoneNode?.(`${h.side}Hand`);
  if (!hb) return;
  scene.updateMatrixWorld(true);
  const handW = hb.getWorldPosition(new T.Vector3());
  const P = new T.Vector3().fromArray(h.pivotWorld);
  P.y += (h.lift0 || 0) + h.lift;      // pinned point: pivot + lift + bob
  if (h.phase === 'out') {
    // ease the pinned point back to the base-transform hand position
    const k = clamp(h.dropT / HANG.DROP_S, 0, 1);
    const e = k * k;
    const handLocal = scene.worldToLocal(handW.clone());
    const baseQ = h.baseQuat ? new T.Quaternion().fromArray(h.baseQuat)
                             : new T.Quaternion();
    const baseHand = new T.Vector3().fromArray(h.basePos || [0, 0, 0])
      .add(handLocal.applyQuaternion(baseQ));
    P.lerp(baseHand, e);
    if (h.dropT < HANG.DIP_S) {
      P.y -= HANG.DIP * Math.sin(Math.PI * h.dropT / HANG.DIP_S);
    }
  }
  // translate so the measured raw hand lands exactly on P (exact each
  // frame: handW + (P - handW) = P; the delta re-measures, never accumulates)
  const delta = P.sub(handW);
  scene.position.add(delta);
  scene.updateMatrixWorld(true);
  // fix2 D3: return the pin delta — the grab target for next frame was
  // expressed with the PRE-pin scene matrix, but next frame's solve measures
  // the shoulder with the POST-pin one; the caller feeds delta back into the
  // target so shoulder->target stays exact across the pin translation.
  return delta;
}

/**
 * How far the hang pose lifts the hand above where it is now (m): the
 * overhead hand sits at shoulder + ~0.95·arm length. Pure; the desktop
 * turns it into the one window shift (lift · scale · dpr px).
 */
export function hangLiftM(handY, shoulderY, armLen) {
  const hangY = shoulderY + 0.95 * Math.max(0.2, armLen || 0.6);
  return clamp(hangY - handY, 0, HANG.LIFT_MAX);
}