// hang.js — hang from the held hand (round HG1-A, docs/HANG.md).
//
// PURE module: no three.js import, no DOM, no Math.random (the node tests
// run it under plain `node --test`). THREE is passed in by the caller,
// exactly like PoseLayer takes it. Every frame the pose layer RESTORES the
// rest pose and composes clamped offsets — nothing here accumulates.
//
// Pieces:
//   hangShouldStart(st)   pure trigger: arm grab, cursor beyond the reach
//                         clamp by > HANG.PULL_PX*scale for >= HANG.PULL_MS
//   makeHang()            the state object (phase machine + pendulum)
//   hangBegin/hangMove/hangEnd/hangStep
//                         state transitions + the fixed-step (120 Hz)
//                         deterministic pendulum  θ'' = −(g/L)sinθ − cθ'
//                         − a_x cosθ / L
//   hangBones(h, T, m)    writes the hang pose onto NORMALIZED bones
//                         (world-space arc rule: local = parentWorldQ⁻¹ ·
//                         arcQuat · worldQ; null-guarded every bone)
//   hangRoot(h, T, vrm, handWorld)
//                         keeps the held hand at the pivot world point and
//                         rotates the scene about it by θ (the swing)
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
  LAG_K: 0.16,                       // secondary-lag gain (rad per rad/s)
  LAG_TAU: 0.12,                     // secondary-lag smoothing, s
  SHOULDER_RAISE: 22 * Math.PI / 180,
  TORSO_BEND: 9 * Math.PI / 180,     // side bend toward the held arm
  HEAD_TILT: 10 * Math.PI / 180,     // head up/toward the hand
  FREE_ARM: 18 * Math.PI / 180,      // free-arm hang spread
  KNEE_FLEX: 16 * Math.PI / 180,     // legs hang with small knee flex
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
    dropT: 0, restPos: {}, plumbX: 0,
    lastSample: -1e9,         // s, page clock
    pointerUp: false,
  };
}

export function hangBegin(h, o) {
  h.phase = 'in'; h.w = 0;
  h.theta = 0; h.omega = 0; h.acc = 0; h.lag = 0;
  h.L = clamp(o.L ?? 0.9, HANG.L_MIN, HANG.L_MAX);
  h.pxPerM = Math.max(1, o.pxPerM || 600);
  h.samples = []; h.vel = null; h.ax = 0; h.ay = 0; h.lift = 0;
  h.pivotWorld = o.pivotWorld ? o.pivotWorld.slice() : null;
  h.basePos = o.basePos ? o.basePos.slice() : null;
  h.baseQuat = o.baseQuat ? o.baseQuat.slice() : null;
  h.side = o.side === 'left' ? 'left' : 'right';
  h.lift0 = Math.max(0, o.lift || 0);
  h.floorY = o.floorY != null ? o.floorY : null;
  h.dropT = 0; h.pointerUp = false; h.restPos = {}; h.plumbX = 0;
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
 * Write the hang pose onto normalized bones. m = AvatarMotion (bone cache
 * via _node, rig lengths). h.w is the blend weight. Returns the held hand's
 * world position (Vector3-like array) for hangRoot, or null.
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
      for (const bone of Object.keys(h.restPos || {})) {
        const nb = _nb(m, bone);
        if (nb) nb.position.copy(h.restPos[bone]);
      }
    }
    return null;
  }
  if (w <= 0 || !m || !m.vrm) return null;
  // fresh world matrices: the arcs below measure live bone directions
  m.vrm.scene.updateMatrixWorld(true);
  const side = h.side, other = side === 'right' ? 'left' : 'right';
  const up = new T.Vector3(0, 1, 0), down = new T.Vector3(0, -1, 0);
  const zAx = new T.Vector3(0, 0, 1);
  const sign = side === 'right' ? 1 : -1;   // screen-right for the held side
  const R = (bone, node) => _rest(m, h, bone, node);

  // torso FIRST: the held arm's arc is written against its post-bend parent
  // orientation, so a later torso write can no longer drag it off target.
  const spN = _nb(m, 'spine');
  if (spN) _writeLocal(spN, R('spine', spN),
    new T.Quaternion().setFromAxisAngle(zAx, -sign * HANG.TORSO_BEND), w);
  const chN = _nb(m, 'chest') || _nb(m, 'upperChest');
  if (chN) _writeLocal(chN, R('chest', chN),
    new T.Quaternion().setFromAxisAngle(zAx, -sign * HANG.TORSO_BEND * 0.5), w);
  // shoulder: elevated toward the held side (before the arm arc — it is the
  // arm's parent, so writing it later would rotate the solved arm away)
  const shN = _nb(m, `${side}Shoulder`);
  if (shN) {
    _writeLocal(shN, R(`${side}Shoulder`, shN),
      new T.Quaternion().setFromAxisAngle(zAx, -sign * HANG.SHOULDER_RAISE), w);
  }
  // held arm: upper arm straight up over the head
  const upN = _nb(m, `${side}UpperArm`);
  let upArc = null;
  if (upN) {
    const axis = _limbAxisWorld(upN, T);
    upArc = _arcTo(axis, up, Math.PI, T);
    _writeArc(upN, R(`${side}UpperArm`, upN), upArc, w, T);
  }
  // elbow: nearly straight, flex clamped to ELBOW_MAX (spec)
  const loN = _nb(m, `${side}LowerArm`);
  if (loN && upN) {
    const ax = _limbAxisWorld(loN, T);
    const want = _limbAxisWorld(upN, T);   // collinear with the upper arm
    _writeArc(loN, R(`${side}LowerArm`, loN),
      _arcTo(ax, want, HANG.ELBOW_MAX, T), w, T);
  }
  // head: tilts up and toward the held hand (no neck shear beyond caps)
  const hdN = _nb(m, 'head');
  if (hdN) {
    const q = new T.Quaternion().setFromEuler(new T.Euler(
      -HANG.HEAD_TILT * 0.6, 0, -sign * HANG.HEAD_TILT));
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

  // plumb correction: the held hand must end up over the body's midline so
  // the centre of mass hangs below it (spec gate). Shift the chest bone
  // along X by the hand→hips local offset (blended by w): a pure
  // translation, linear and singularity-free, converges in one frame.
  // shift the highest available torso bone (sparse rigs may lack chest and
  // upperChest); never 'hips' — shifting the measured bone would cancel dx
  const chName = ['chest', 'upperChest', 'spine', 'neck']
    .find((n) => !!_nb(m, n)) || null;
  const chP = chName ? _nb(m, chName) : null;
  const handN0 = _nb(m, `${side}Hand`);
  const hipN0 = _nb(m, 'hips');
  if (chP && handN0 && hipN0 && m.vrm.scene) {
    if (!h.restPos) h.restPos = {};
    if (!(chName in h.restPos)) h.restPos[chName] = chP.position.clone();
    const scene = m.vrm.scene;
    scene.updateMatrixWorld(true);
    const hl = scene.worldToLocal(handN0.getWorldPosition(new T.Vector3()));
    const hlH = scene.worldToLocal(hipN0.getWorldPosition(new T.Vector3()));
    const dx = (hlH.x - hl.x) * w;
    // accumulate the correction in h (never in the bone): the chest write
    // is rest + plumbX every frame, so the pose layer stays rest-composing
    h.plumbX = clamp((h.plumbX || 0) + dx, -0.3, 0.3);
    chP.position.x = h.restPos[chName].x + h.plumbX;
  }
  const hand = _nb(m, `${side}Hand`);
  return hand ? hand.getWorldPosition(new T.Vector3()).toArray() : null;
}

/**
 * Root placement (spec "Placement"): the held hand stays at the pivot world
 * point — lifted by the hang lift + the a_y bob — for the whole hang, and
 * the whole body rotates in the screen plane about it by θ. The swing R is
 * about the CAMERA's view axis (world Z for this page's camera) and is
 * COMPOSED with the scene's base rotation: VRMUtils.rotateVRM0 puts a 180°
 * yaw on vrm.scene, and copying R alone threw that away (she hung facing
 * away). On exit the scene transform eases back to the exact base transform
 * captured at hangBegin. handWorld = held hand's world position THIS frame
 * (post hangBones).
 */
export function hangRoot(h, T, vrm, handWorld) {
  const scene = vrm.scene;
  if (h.phase === 'idle' || !h.pivotWorld || !handWorld) {
    if (h.basePos) scene.position.fromArray(h.basePos);
    if (h.baseQuat) scene.quaternion.fromArray(h.baseQuat);
    return;
  }
  scene.updateMatrixWorld(true);
  const P = new T.Vector3().fromArray(h.pivotWorld);
  P.y += (h.lift0 || 0) + h.lift;      // pinned point: pivot + lift + bob
  const hl = scene.worldToLocal(new T.Vector3().fromArray(handWorld));
  const baseQ = h.baseQuat ? new T.Quaternion().fromArray(h.baseQuat)
                           : new T.Quaternion();
  const R = new T.Quaternion().setFromAxisAngle(new T.Vector3(0, 0, 1),
                                                h.theta);
  if (h.phase === 'out') {
    // landing: ease the rotation out and drop the pivot back to where the
    // hand sits with the scene at its base transform (ease-in fall, spec)
    const k = clamp(h.dropT / HANG.DROP_S, 0, 1);
    const e = k * k;
    const base = new T.Vector3().fromArray(h.basePos || [0, 0, 0]);
    const baseHand = base.clone().add(hl.clone().applyQuaternion(baseQ));
    const P2 = P.clone().lerp(baseHand, e);
    const R2 = new T.Quaternion().identity().slerp(R, 1 - e);
    const dip = h.dropT < HANG.DIP_S
      ? -HANG.DIP * Math.sin(Math.PI * h.dropT / HANG.DIP_S) : 0;
    const wq = R2.clone().multiply(baseQ);
    const rp2 = hl.clone().applyQuaternion(wq);
    scene.quaternion.copy(wq);
    scene.position.set(P2.x - rp2.x, P2.y - rp2.y + dip, P2.z - rp2.z);
    return;
  }
  const wq = R.clone().multiply(baseQ);
  const rp = hl.clone().applyQuaternion(wq);
  scene.quaternion.copy(wq);
  scene.position.set(P.x - rp.x, P.y - rp.y, P.z - rp.z);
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