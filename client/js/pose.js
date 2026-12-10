// The pose layer: limb-grab IK and the sit pose, driven from the OUTSIDE of
// the life layer. The page calls pose.apply(dt) AFTER motion.update(dt) every
// frame, so pose writes land on top of (and never fight) breath/gaze/gait.
// Item 6 (she makes her own animations) builds on exactly this API:
//   pose.setTarget(id, worldPos) / pose.release(id) / pose.sit(px) /
//   pose.stand() / pose.react(name, opts) / pose.apply(dt, ctx)
//
// Rules honoured (docs/TOUCH.md, docs/BODY.md):
//   - limbs move by their OWN bones (2-bone IK from the live joint chain;
//     head grab rotates the HEAD bone only, within the gaze envelope);
//   - every IK result is clamped to a joint limit vs the rest quaternion,
//     elbows/knees bend only toward their rest-side pole (never hyperextend),
//     and hand/foot targets are pushed OUTSIDE the torso capsule (a capsule
//     along the live spine line, radius from shoulder width);
//   - release eases back over ~0.4 s by un-blending the IK solve toward the
//     rest wrist/ankle, so the last pose frame IS the rest pose (no drift);
//   - sit: hips PINNED to the edge line (closed-loop px feedback while the
//     blend weight is up), thighs roughly forward, shins hanging, spine a
//     little forward, hands left resting (arms at rest are beside the hips).
//
// Needs three.js (passed in, like motion.js) and an attached AvatarMotion
// (for the bone cache, rest snapshots and rig profile — rest quaternions are
// taken from motion, never re-derived, so both layers share one truth).

import { solveTwoBoneIK, anatomicalPole, clampHipTarget, bendSideSignM,
         quatFromFrames, twistAngleDeg, measureFrontWorld,
         screenUpLegRaiseBias, cross,
         sub, add, mul, dot, len, dist, norm } from './ik.js';
import { solveHopLegs, landingCushion, landingEff, tuckCurve, kneeBlendCurve,
         crouchDepth, anticipationCurve, HOP_LEGS } from './legs.js';
import { CcdArmRig } from './ik_ccd.js';
import {
  sample as sampleKeyframes, clampAnimation, KF_BLEND, KEYFRAME_LIMITS,
  clampRelEuler,
} from './keyframes.js';

const EASE = (x) => x * x * (3 - 2 * x);
const RAD = Math.PI / 180;
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const smoothK = (dt, tau) => 1 - Math.exp(-dt / tau);

// ids the page can grab -> what they drive
export const GRAB_KIND = {
  hand_l: { chain: 'arm', side: 'left' },
  hand_r: { chain: 'arm', side: 'right' },
  arm_l:  { chain: 'arm', side: 'left' },   // grabbing the forearm drives the wrist
  arm_r:  { chain: 'arm', side: 'right' },
  foot_l: { chain: 'leg', side: 'left' },
  foot_r: { chain: 'leg', side: 'right' },
  head:   { chain: 'head' },
};

// max angle (rad) any pose-driven bone may sit from its REST quaternion —
// the joint-limit safety net on top of the geometric solve (motion.js caps
// gestures at 2.6; grabs must stay strictly inside that).
export const GRAB_LIMITS = {
  leftUpperArm: 2.4, rightUpperArm: 2.4,
  leftLowerArm: 2.2, rightLowerArm: 2.2,
  leftUpperLeg: 1.8, rightUpperLeg: 1.8,
  leftLowerLeg: 2.2, rightLowerLeg: 2.2,
};
// the head grab lives inside the gaze envelope (docs/BODY.md) + a hair of roll
export const HEAD_GRAB_LIMITS = { x: [-0.2, 0.25], y: [-0.4, 0.4], z: [-0.12, 0.12] };

// sit pose (radians, on top of rest, signed by the rig-probed thighSign/kneeSign)
const SIT_THIGH = 1.35;      // thighs roughly horizontal toward the viewer
const SIT_KNEE = 1.43;       // shins hanging down (measured knee flex ~75-82 deg;
                             // 1.30 read 67 deg on rigs whose foot sits forward)
const SIT_SPINE = 0.10;      // spine slightly forward
const SIT_BLEND = 0.5;       // in/out seconds (docs/TOUCH.md)
const GRAB_IN = 0.18;        // grab pull-in seconds
const RELEASE_OUT = 0.4;     // spring-back seconds (docs/TOUCH.md)

// reaction overlay shapes (instant local touch reactions)
// headTilt (pat): ramp in ~0.15 s, HOLD while the patting continues (each
// recognised pat re-triggers react() and restarts the hold), then ease out
// over the last 0.8 s — NOT the exp decay, which faded a "lean into the pat"
// to a third of its size before the second tap landed (reviewer: invisible).
// Peak is a 10 deg head-bone ROLL toward the patting side (docs gate 8-12),
// head bone only (never neck/chest — garment skinning, docs/BODY.md).
const REACTIONS = {
  headTilt: { dur: 1.6, hold: true },  // opts: {side}
  flinch:   { dur: 0.7 },              // bounce away; opts: {dir} world-x
  giggle:   { dur: 1.8 },              // wiggle;      opts: {amp}
};
const PAT_RAMP_IN = 0.15;              // s to full tilt
const PAT_EASE_OUT = 0.8;              // s ease-out (docs/TOUCH.md)
const PAT_ROLL = 0.1745;               // 10 deg peak roll (mid of the 8-12 gate)

/** Closest clamped push of point p outside segment capsule a-b radius r. */
export function clampOutsideCapsule(p, a, b, r) {
  const ab = sub(b, a);
  const abLen2 = dot(ab, ab);
  const t = abLen2 > 1e-9 ? clamp(dot(sub(p, a), ab) / abLen2, 0, 1) : 0;
  const near = add(a, mul(ab, t));
  const d = sub(p, near);
  const dl = len(d);
  if (dl >= r) return p;
  if (dl > 1e-6) return add(near, mul(d, r / dl));
  // exactly on the axis: shove along any perpendicular
  return add(near, mul(norm([ab[1], -ab[0], ab[2] || 1e-3]), r));
}

/** IK target for a cursor-ray grab (docs/TOUCH.md live-issue notes).
 *  A far drag puts the cursor-plane point far outside the limb's reach
 *  sphere, and IK's along-ray clamp then parks the hand at a screen point
 *  that does NOT follow the cursor (measured live-shape: 198 px drag → hand
 *  moved 43 px). Instead: inside reach → the exact point; otherwise aim the
 *  CURSOR RAY (camera → cursor) at the reach sphere around the live joint
 *  and take the near intersection — the clamped hand keeps tracking the
 *  cursor while the arm is fully extended. A ray that misses the sphere
 *  yields its closest approach, pushed out onto the sphere. Pure math, no
 *  THREE; the page owns the unprojection. */
export function clampGrabTarget(camPos, rayDir, joint, reach, target) {
  const r = Math.max(0.05, Number(reach) || 0.05);
  const C = Array.from(camPos, Number);
  const T = Array.from(target, Number);
  const J = Array.from(joint, Number);
  if (dist(T, J) <= r) return T;
  const d = Array.from(rayDir, Number);
  const dl = len(d);
  if (!(dl > 1e-9)) return add(J, mul(sub(T, J), r / (dist(T, J) || 1)));
  const u = mul(d, 1 / dl);
  const oc = sub(C, J);
  const b = dot(oc, u);
  const disc = b * b - (dot(oc, oc) - r * r);
  if (disc >= 0) {
    const hit = -b - Math.sqrt(disc);
    if (hit > 0) return add(C, mul(u, hit));   // under the cursor, on the sphere
  }
  const near = add(C, mul(u, Math.max(0, -b)));  // closest approach to the joint
  const out = sub(near, J);
  const ol = len(out);
  return ol > 1e-9 ? add(J, mul(out, r / ol)) : add(J, [0, -r, 0]);
}

/** Effective held point of an UPPER-ARM grab anchor, in that bone's LOCAL
 *  frame (docs/IK_CCD.md). A press near the shoulder lands a few cm from the
 *  joint and almost PERPENDICULAR to the bone, so |local| clamps the cursor
 *  onto a tiny sphere and the aim direction becomes arbitrary (owner capture:
 *  an UP-drag swung the arm down across the stomach). The held point is
 *  therefore the anchor's projection onto the bone axis — local -Y, the same
 *  axis restWorld * -Y means everywhere else in pose.js — clamped to
 *  [0.5*l1, l1]; the perpendicular part is ignored for aiming. */
export function upperArmHoldLocal(local, l1) {
  const s = Math.min(l1, Math.max(0.5 * l1, -(local?.[1] || 0)));
  return [0, -s, 0];
}

/** IK target for an UPPER-ARM anchor grab (docs/IK_CCD.md, owner capture):
 *  the held point is rigid to the bone at the on-axis hold distance s, and
 *  s can be as small as ~0.1 m — so the cursor ray (camera -> cursor) can
 *  miss the hold sphere ENTIRELY, and clampGrabTarget's closest-approach
 *  fallback then parks the hand on the OPPOSITE side of the joint from the
 *  cursor (measured: cursor up-right of the left shoulder, clamped point
 *  landed LEFT of the head, and the arm swung ACROSS behind it). Skip the
 *  ray clamp for these grabs: aim straight from the joint J at the raw
 *  cursor point, at the hold distance s. The torso capsule / GRAB_LIMITS
 *  clamps in pose.js still run after and must stop the arm SHORT on the
 *  cursor side, never across the body. Pure math, no THREE; the page owns
 *  the unprojection. Degenerate raw == J hangs the point straight down
 *  (-Y, the bone's rest axis), matching clampGrabTarget's fallback. */
export function upperArmHoldTarget(J, raw, s) {
  const d = sub(raw, J);
  const dl = len(d);
  if (!(dl > 1e-9)) return [J[0], J[1] - Math.abs(s || 0), J[2]];
  const k = (s || 0) / dl;
  return [J[0] + d[0] * k, J[1] + d[1] * k, J[2] + d[2] * k];
}

export class PoseLayer {
  /** motion: an attached AvatarMotion (bone cache + _rest + rig). */
  constructor(THREE, motion) {
    this.THREE = THREE;
    this.motion = motion;
    this.vrm = null;
    this.grabs = new Map();     // id -> state
    this.sitState = null;       // {edgePx|edgeWorldY, w, out, offset, blend}
    this.reacts = new Map();    // name -> {t, opts}
    this.kf = null;             // keyframe player state (docs/SELF_ANIMATION.md)
    this._kfRest = new Map();   // rest quats for bones the motion cache lacks
    this.flinchX = 0;
    this.torso = { a: [0, 1.0, 0], b: [0, 1.35, 0], r: 0.22 };  // refreshed each frame
    this._legRest = null;       // per-side hip/knee/ankle rest lengths (probed)
    // ARM solver: 'ccd' (default, docs/IK_CCD.md) or 'analytic' (fallback,
    // ?ik=analytic). One proxy chain per side, rebuilt on attach.
    this.solverMode = 'ccd';
    this._ccd = new Map();
    // scratch
    this._q1 = new THREE.Quaternion();
    this._q2 = new THREE.Quaternion();
    this._kq = new THREE.Quaternion();
    this._e1 = new THREE.Euler();
    this._v1 = new THREE.Vector3();
    this._v2 = new THREE.Vector3();
    this._v3 = new THREE.Vector3();
  }

  attach(vrm) {
    this.vrm = vrm;
    this.grabs.clear();
    this.sitState = null;
    this.reacts.clear();
    this.kf = null;             // a new skeleton does not inherit a dance
    this._kfRest.clear();
    this.flinchX = 0;
    this._patPeakDeg = 0;
    this._ccd.clear();            // new skeleton: new proxy chains
    const T = this.THREE;
    // rest hip->knee->ankle lengths per side (the walk probe only measures the
    // left; grabs need both) + each side's natural knee pole
    this._legRest = {};
    this._armFrames = {};
    this._measFwd = null;
    this._measLandmarks = null;
    const m = this.motion;
    if (!vrm || !m || !m.rig) return;
    m.vrm.scene.updateMatrixWorld(true);
    // MEASURED anatomical forward from the rig's own landmarks (ik.js): the
    // scene quaternion's +z is NOT her facing on VRM1 exports / rotated VRM0
    // rigs — the owner rig read -z while her face and toes faced the +z
    // camera, mirroring every grab bend plane (knee folded backwards, hip
    // forward flexion capped). Toes/eyes do not lie.
    const gp = (n) => {
      // NOT m._node alone: that cache holds only MOTION_BONES, so eyes/toes
      // resolved to null and forward silently degraded to the constant
      // fallback on every real rig. Fall through to the humanoid node like
      // motion._buildRig's own resolver does.
      const b = m._node(n) || m.vrm.humanoid?.getNormalizedBoneNode?.(n)
        || null;
      return b ? b.getWorldPosition(new T.Vector3()).toArray() : null;
    };
    const gpFirst = (names) => {
      for (const n of names) {
        const p = gp(n);
        if (p) return p;
      }
      return null;
    };
    const toes = [], eyes = [];
    for (const [side, cap] of [['left', 'Left'], ['right', 'Right']]) {
      // bone-name spelling varies across exporters (three-vrm normalized
      // 'leftEye' vs the eyeLeft-style names some rigs/tests carry): try
      // every spelling before declaring the landmark missing
      const an = gp(`${side}Foot`);
      const tn = gpFirst([`${side}Toes`, `toe${cap}`, `${side}Toe`]);
      if (an && tn) toes.push({ ankle: an, toe: tn });
      const e = gpFirst([`${side}Eye`, `eye${cap}`]);
      if (e) eyes.push(e);
    }
    // last-resort fallback keeps the pre-fix behaviour (scene quaternion +z)
    // for rigs whose humanoid exposes neither eyes nor toes
    const sceneFwd = new T.Vector3(0, 0, 1).applyQuaternion(
      m.vrm.scene.getWorldQuaternion(new T.Quaternion()));
    const sfl = Math.hypot(sceneFwd.x, sceneFwd.z);
    this._measFwd = measureFrontWorld({
      toes, eyes, head: gp('head'), hips: gp('hips'),
      fallback: sfl > 1e-6 ? [sceneFwd.x / sfl, 0, sceneFwd.z / sfl] : [0, 0, 1],
    });
    // landmark snapshot for INDEPENDENT harness QA (capture_frames.py
    // re-derives forward from these and cross-checks worldForward)
    this._measLandmarks = { toes, eyes };
    for (const side of ['left', 'right']) {
      const hip = m._node(`${side}UpperLeg`);
      const knee = m._node(`${side}LowerLeg`);
      const ankle = m._node(`${side}Foot`);
      if (!hip || !knee || !ankle) continue;
      const h = hip.getWorldPosition(new T.Vector3()).toArray();
      const k = knee.getWorldPosition(new T.Vector3()).toArray();
      const f = ankle.getWorldPosition(new T.Vector3()).toArray();
      const l1 = Math.hypot(...sub(k, h)), l2 = Math.hypot(...sub(f, k));
      if (!(l1 > 0.05 && l2 > 0.05)) continue;
      // pole: the knee's perpendicular offset from the straight hip->ankle
      // line, so the IK branch always bends the knee its own way. Standing
      // legs are straight (perp ~ 0): fall back to the probe's facing sense.
      const dir = norm(sub(f, h));
      let perp = norm(sub(sub(k, h), mul(dir, dot(sub(k, h), dir))));
      if (len(perp) < 1e-3) perp = [0, 0, 0];
      // TWIST-LOCK REST FRAMES (ik.js quatFromFrames): per-bone rest world
      // axis + world hinge reference (kneecap dir = anatomicalPole of the
      // rest line against the MEASURED forward) + rest world quaternion.
      // The grab solve rebuilds the ABSOLUTE bone orientation from these;
      // the old minimal-arc-pre-multiplied-on-current-pose path parallel-
      // transported roll and the leg corkscrewed with the mouse path.
      const rf0 = this._measFwd.fwd, ru0 = [0, 1, 0];
      const poleRest = anatomicalPole(sub(f, h), rf0, ru0, 'knee');
      this._legRest[side] = {
        l1, l2, hip: h, knee: k, ankle: f, kneePole: perp,
        frame: {
          d0Thigh: norm(sub(k, h)), d0Shin: norm(sub(f, k)),
          r0Thigh: poleRest, r0Shin: poleRest,
          q0ThighW: hip.getWorldQuaternion(new T.Quaternion()).toArray(),
          q0ShinW: knee.getWorldQuaternion(new T.Quaternion()).toArray(),
        },
      };
    }
    // arm twist-lock rest frames (same rule for the elbow hinge)
    for (const side of ['left', 'right']) {
      const arm = m.rig.arms?.[side];
      const upN = m._node(`${side}UpperArm`), loN = m._node(`${side}LowerArm`);
      if (!arm?.restDirUpper || !arm?.restDirLower || !upN || !loN) continue;
      const poleRest = anatomicalPole(arm.restDirUpper,
                                      this._measFwd.fwd, [0, 1, 0], 'elbow');
      this._armFrames[side] = {
        d0Upper: arm.restDirUpper,
        d0Lower: arm.restDirLower,
        r0Upper: poleRest, r0Lower: poleRest,
        q0UpperW: upN.getWorldQuaternion(new T.Quaternion()).toArray(),
        q0LowerW: (arm.restWorldLower
          || loN.getWorldQuaternion(new T.Quaternion()).toArray()),
      };
    }
  }

  detach() { this.attach(null); }

  // ── grab API ─────────────────────────────────────────────────
  isGrabbed(id) {
    const g = this.grabs.get(id);
    return !!g && g.state !== 'out';
  }

  grabbedIds() {
    return [...this.grabs.entries()].filter(([, g]) => g.state !== 'out').map(([id]) => id);
  }

  /** Effective effector reach (m) for the CURRENT grab of `id`: the greatest
   *  distance from the shoulder/hip joint to the grab's effector point at
   *  full extension. Wrist/ankle grabs: l1 + l2. A forearm/lower-leg anchor
   *  sits |local| from the elbow/knee origin, so its reach is l1 + |local|;
   *  an upper-arm/upper-leg anchor is rigid to the first bone and can only
   *  ever sit its ON-AXIS hold distance from the joint (upperArm: the
   *  projection of local onto the bone axis clamped to [0.5*l1, l1] — see
   *  upperArmHoldLocal; upperLeg: |local|). Hand/foot anchors add their
   *  offset to the wrist reach, capped at 1.15 x (l1 + l2). Returns null for
   *  unknown ids or non-limb chains (the page falls back to its old radius). */
  grabReach(id) {
    const kind = GRAB_KIND[id];
    if (!kind || (kind.chain !== 'arm' && kind.chain !== 'leg')) return null;
    const side = kind.side;
    const g = this.grabs.get(id);
    const a = g && g.anchor;
    if (kind.chain === 'arm') {
      const arm = this.motion?.rig?.arms?.[side];
      if (!arm) return null;
      const full = arm.l1 + arm.l2;
      if (!a) return full;
      const d = Math.hypot(a.local[0], a.local[1], a.local[2]);
      if (a.bone === `${side}LowerArm`) return arm.l1 + Math.min(d, arm.l2);
      if (a.bone === `${side}UpperArm`) return -upperArmHoldLocal(a.local, arm.l1)[1];
      return Math.min(full + d, full * 1.15);
    }
    const leg = this._legRest?.[side];
    if (!leg) return null;
    const full = leg.l1 + leg.l2;
    if (!a) return full;
    const d = Math.hypot(a.local[0], a.local[1], a.local[2]);
    if (a.bone === `${side}LowerLeg`) return leg.l1 + Math.min(d, leg.l2);
    if (a.bone === `${side}UpperLeg`) return d;
    return Math.min(full + d, full * 1.15);
  }

  /** Start or steer a grab. worldPos = [x, y, z] (page: pointer ray onto the
   *  plane at the limb's depth). Non-finite input is ignored.
   *  opts.anchor = { bone, local: [x, y, z] }: the normalized bone name and
   *  the hit point in that bone's LOCAL frame, captured at grab start (docs/
   *  IK_CCD.md seam with pick.js). Only the FIRST setTarget of a grab sets
   *  it; later calls without an anchor keep it. Missing/invalid anchor =
   *  today's wrist behaviour. CCD arm grabs drive the anchor as their
   *  effector; the analytic fallback and legs ignore it. */
  setTarget(id, worldPos, opts = {}) {
    if (!GRAB_KIND[id] || !this.vrm) return false;
    const p = Array.isArray(worldPos) ? worldPos
      : worldPos?.toArray ? worldPos.toArray() : null;
    if (!p || !p.every(Number.isFinite)) return false;
    let g = this.grabs.get(id);
    if (!g || g.state === 'out') {
      g = { state: 'in', w: 0, raw: p.slice(), cur: p.slice(), shake: false, outT: 0 };
      const a = opts && opts.anchor;
      if (a && typeof a.bone === 'string' && Array.isArray(a.local)
          && a.local.length === 3 && a.local.every(Number.isFinite)) {
        g.anchor = { bone: a.bone, local: a.local.slice() };
      }
      this.grabs.set(id, g);
    } else {
      g.raw = p.slice();
    }
    return true;
  }

  /** Switch the ARM solver at runtime (docs/IK_CCD.md): 'ccd' (default) or
   *  'analytic'. Unknown values are ignored with a console warning. Legs and
   *  the head keep their solvers either way. */
  setSolver(v) {
    if (v !== 'ccd' && v !== 'analytic') {
      console.warn(`[pose] unknown arm solver ${JSON.stringify(v)}; keeping '${this.solverMode}'`);
      return false;
    }
    this.solverMode = v;
    return true;
  }

  /** Let go: eases back to rest over ~0.4 s (shake adds a damped flick). */
  release(id, { shake = false } = {}) {
    const g = this.grabs.get(id);
    if (!g) return;
    g.state = 'out';
    g.outT = 0;
    g.shake = !!shake;
  }

  releaseAll() { for (const id of [...this.grabs.keys()]) this.release(id); }

  // ── sit API ──────────────────────────────────────────────────
  /** sit(edgePx, viewH): pin hips to the window-CSS-px line (desktop sends
   *  sit:<y>). Re-calling moves the line. Pass worldY instead for harnesses
   *  without a window (sitWorld(y)). */
  sit(edgePx, viewH = 0) {
    if (!this.sitState) this.sitState = { edgePx: null, edgeWorldY: null, viewH: 0, w: 0, out: false, offset: 0 };
    const s = this.sitState;
    s.edgePx = Number.isFinite(+edgePx) ? +edgePx : null;
    s.viewH = viewH || s.viewH;
    s.edgeWorldY = null;
    s.out = false;
  }

  sitWorld(worldY) {
    if (!this.sitState) this.sitState = { edgePx: null, edgeWorldY: null, viewH: 0, w: 0, out: false, offset: 0 };
    const s = this.sitState;
    s.edgeWorldY = Number.isFinite(+worldY) ? +worldY : null;
    s.edgePx = null;
    s.out = false;
  }

  stand() {
    if (this.sitState) this.sitState.out = true;
  }

  get sitting() { return !!(this.sitState && !this.sitState.out && this.sitState.w > 0.01); }
  get sitBlendDone() { return !!(this.sitState && !this.sitState.out && this.sitState.w >= 0.999); }
  // once out-blended the sit state is dropped entirely; "done standing" means
  // pose no longer owns ANY sit write (w<=0 covers the final zero-weight frame)
  get standBlendDone() { return !this.sitState || this.sitState.w <= 0; }

  // ── keyframe player (item 6, docs/SELF_ANIMATION.md) ────────
  /** Play a custom keyframe animation (the docs/SELF_ANIMATION.md format).
   *  The same animation already playing is idempotent (a duplicate action
   *  must not restart it); anything else takes over behind the 0.25 s
   *  blend-in. Values are re-clamped here — defence in depth, the hub is the
   *  authority. */
  playKeyframes(anim, { preview = false } = {}) {
    if (!this.vrm || !this.motion || !this.motion.rig || !anim) return false;
    if (!Array.isArray(anim.keyframes) || anim.keyframes.length < 2) return false;
    if (this.kf && !this.kf.out && this.kf.anim.name === anim.name) {
      this.kf.preview = !!preview;   // duplicate action: keep the running copy
      return true;
    }
    const c = clampAnimation(anim);
    if (c.changes.length) console.warn('[keyframes] clamped:', c.changes.join('; '));
    // replacing a running copy: capture its bones as a ghost so the swap
    // crossfades (ghost -> rest while the new pose blends in) instead of
    // snapping through rest
    let ghost = null;
    if (this.kf) {
      ghost = new Map();
      for (const bone of this.kf.bones) {
        const nb = this._kfBone(bone);
        if (nb) ghost.set(bone, nb.node.quaternion.clone());
      }
    }
    this.kf = { anim: c.anim, t: 0, w: 0, out: false, preview: !!preview,
                bones: new Set(), hipsY: !!(this.kf && this.kf.hipsY),
                expr: new Set(), ghost,
                // hips_y hop legs (docs/SELF_ANIMATION.md "Hops bend the
                // legs"): derive the leg bones from hips_y when the DOC
                // drives hips_y and does not key that leg's bones at all.
                autoLegs: this._autoLegsState(c.anim) };
    return true;
  }

  /** Per-animation auto-leg policy: enabled when any keyframe carries a
   *  hips_y track (and the rig can actually receive the hips offset), and
   *  per BONE suppressed when the doc keys that exact bone — "whenever a
   *  keyframe animation drives hips_y and the doc does not key a given leg
   *  bone, the player derives that bone" (contract): explicitly keyed leg
   *  bones always win; a derived shin chains off the KEYED thigh because
   *  this layer reads live transforms after the keyed writes. */
  _autoLegsState(anim) {
    const m = this.motion;
    const keys = Array.isArray(anim.keyframes) ? anim.keyframes : [];
    const keyed = new Set();
    let hasHipsY = false;
    for (const kf of keys) {
      if (kf && Number.isFinite(kf.hips_y)) hasHipsY = true;
      for (const b of Object.keys((kf && kf.bones) || {})) keyed.add(b);
    }
    return {
      enabled: hasHipsY && !!m._node('hips') && !!m._restPos,
      keyed,                   // bone names the doc itself keys (wins)
      bones: new Set(),        // leg bones THIS mechanism wrote (for QA + gates)
      solve: {},               // last frame's solver metrics (QA)
      active: false,           // last frame wrote bent legs (rest-frame latch)
      // landing cushion: pure function of DOC time (see legs.js) — the
      // hips sink under the doc curve around each touchdown so the planted
      // IK bends the knees WHILE DESCENDING. null-safe: docs without an
      // airborne rise return a closure that is 0 everywhere.
      cushion: hasHipsY ? landingCushion(anim) : null,
      // effective hips_y curve (doc curve minus landing cushion, sink-rate
      // limited) and rate-limited tuck drive (deg) — same stateless
      // doc-time design; eff is a byte-exact pass-through for docs with
      // no airborne rise. With MEASURED leg lengths (rig) the curve also
      // gets the take-off anticipation crouch (docs/SELF_ANIMATION.md):
      // hipsEff dips to the rig's own crouch geometry before each jump,
      // and the push-off rise is capped in KNEE space so the lag can no
      // longer snap-release at the ground line ("legs go backwards"
      // flash, owner report). anticipDepth/anticip drive the matching
      // torso lean + unkeyed arm swing below; docs without a rise: a==0.
      ...(() => {
        if (!hasHipsY) {
          return { eff: null, tuck: null, blend: null,
                   anticip: null, anticipDepth: 0, rig: null };
        }
        let rig = null;
        for (const side of ['left', 'right']) {
          const leg = this._legRest && this._legRest[side];
          if (!leg || !(leg.l1 > 0.05 && leg.l2 > 0.05)) continue;
          const rd = dist(leg.hip, leg.ankle);
          if (!rig || rd < rig.restDist) rig = { l1: leg.l1, l2: leg.l2, restDist: rd };
        }
        const anticipDepth = rig ? crouchDepth(rig) : 0;
        const anticip = anticipDepth > 0.02
          ? anticipationCurve(anim, anticipDepth) : null;
        return {
          eff: landingEff(anim, HOP_LEGS, rig),
          // tuck drive sees the crouch: the legs pre-fold DURING the push
          // instead of snapping up after the foot leaves the ground.
          tuck: tuckCurve(anim, HOP_LEGS, anticip || (() => 0)),
          blend: kneeBlendCurve(anim, HOP_LEGS, rig, anticip || (() => 0)),
          anticip,
          anticipDepth, rig,
        };
      })(),
    };
  }

  /** Blend back to rest over the remaining blend window. A limb grab or a
   *  sit calls this: from the next frame the grab/sit layer (which applies
   *  AFTER keyframes) owns the bones outright. */
  stopKeyframes() { if (this.kf) this.kf.out = true; }

  get isPlaying() { return !!this.kf && !this.kf.out; }

  // ── reactions (instant local touch feedback, item 6 reuses these) ──
  react(name, opts = {}) {
    if (!REACTIONS[name]) return false;
    this.reacts.set(name, { t: 0, opts });
    return true;
  }

  /** True while any grab/sit/reaction/custom animation owns part of the
   *  body — the page freezes idle gestures and roaming while this holds. */
  get active() {
    if (this.grabs.size) return true;
    if (this.sitState && this.sitState.w > 0) return true;
    if (this.reacts.size) return true;
    if (this.kf) return true;
    return false;
  }

  // ── per frame: call AFTER motion.update(dt), BEFORE vrm.update(dt) ──
  apply(dt, ctx = {}) {
    const m = this.motion;
    if (!this.vrm || !m || !m.rig || !m.vrm) return;
    const T = this.THREE;
    this.t = (this.t || 0) + dt;

    // weights first (so this frame already wears them)
    for (const [id, g] of this.grabs) {
      if (g.state === 'in') {
        g.w = Math.min(1, g.w + dt / GRAB_IN);
        if (g.w >= 1) g.state = 'hold';
      } else if (g.state === 'out') {
        g.outT += dt;
        g.w = Math.max(0, 1 - g.outT / RELEASE_OUT);
      }
    }
    // finishing grabs write ONE exact rest/base frame (ew=0) before removal —
    // the last pose frame IS the life-layer pose, so release can never drift
    const finishing = [...this.grabs.entries()]
      .filter(([, g]) => g.state === 'out' && g.w <= 0).map(([id]) => id);
    if (this.sitState) {
      const s = this.sitState;
      const dir = s.out ? -1 : 1;
      s.w = clamp(s.w + dir * dt / SIT_BLEND, 0, s.out ? 1 : 1);
      if (s.out && s.w <= 0) this.sitState = null;
    }
    for (const [name, r] of this.reacts) {
      r.t += dt;
      if (r.t >= REACTIONS[name].dur) this.reacts.delete(name);
    }
    if (!this.grabs.size && !this.sitState && !this.reacts.size && !this.kf) {
      this.flinchX = 0;
      return;
    }

    const scene = m.vrm.scene;
    scene.updateMatrixWorld(true);

    // ── torso capsule from the LIVE spine line ──
    const hipsN = m._node('hips');
    const chestN = m._node('chest') || m._node('upperChest') || m._node('spine');
    if (hipsN && chestN) {
      this.torso.a = hipsN.getWorldPosition(this._v3).toArray();
      this.torso.b = chestN.getWorldPosition(this._v1).toArray();
    }
    this.torso.r = (m.rig.shoulderWidth || 0.3) * 0.42 + (m.rig.headLen || 0.12) * 0.25;

    // ── custom keyframes: writes BEFORE sit/grabs so a grab or a sit
    //    interrupts it cleanly (whichever writes last owns the bone) ──
    if (this.kf) this._keyframeLayer(dt);

    // ── sit: pose offsets + hips pinned to the edge line ──
    if (this.sitState) this._sitLayer(dt);
    scene.updateMatrixWorld(true);   // grabs read post-sit joint positions

    // ── grabs ──
    for (const [id, g] of this.grabs) {
      const kind = GRAB_KIND[id];
      const ew = EASE(g.w);
      if (kind.chain === 'head') this._grabHead(g, ew);
      else if (kind.chain === 'arm') this._grabArm(id, kind.side, g, ew);
      else this._grabLeg(kind.side, g, ew);
    }
    for (const id of finishing) this.grabs.delete(id);

    // ── reaction overlays on top (head tilt / giggle / flinch) ──
    const headN = m._node('head');
    const spineN = m._node('spine');
    this.flinchX = 0;
    for (const [name, r] of this.reacts) {
      const dur = REACTIONS[name].dur;
      const decay = Math.exp(-3 * (r.t / dur));
      const inRamp = EASE(clamp(r.t / 0.08, 0, 1));
      let w = decay * inRamp;
      if (name === 'headTilt') {
        const side = Math.sign(r.opts.side || 0);
        // hold-and-ease envelope: full tilt held while the pat lasts, eased
        // out over PAT_EASE_OUT at the end of the window (ramps IN fast so
        // the lean is instant, docs/TOUCH.md "react instantly on the page")
        w = EASE(clamp(r.t / PAT_RAMP_IN, 0, 1))
          * EASE(clamp((dur - r.t) / PAT_EASE_OUT, 0, 1));
        const roll = -PAT_ROLL * side * w;   // head-bone roll INTO the pat side
        if (headN) this._mulEuler(headN, 0.08 * w, -0.12 * side * w, roll);
        r.w = w;
        r.rollDeg = roll * 180 / Math.PI;
        if (Math.abs(r.rollDeg) > (this._patPeakDeg || 0)) {
          this._patPeakDeg = Math.abs(r.rollDeg);
        }
      } else if (name === 'giggle') {
        const amp = (r.opts.amp ?? 0.07) * w;
        const s = Math.sin(r.t * Math.PI * 2 * 5.5) * amp;
        if (spineN) this._mulEuler(spineN, 0, 0, s);
        if (headN) this._mulEuler(headN, -0.02 * w, 0, -s * 0.6);
      } else if (name === 'flinch') {
        this.flinchX = (r.opts.dir || 1) * 0.035 * Math.cos(r.t * Math.PI * 2 * 4) * w;
      }
    }
    void T;
  }

  // ── keyframe player internals ───────────────────────────────
  // One blended frame of the running animation. Weight ramps linearly in /
  // out over KF_BLEND (0.25 s) so a stop at ANY point reaches rest within
  // 0.25 s; EASE() shapes the visible motion. Bones the rig does not have
  // stay at rest; a bone absent from the sample is never touched (feet stay
  // planted unless a leg bone is keyed).
  _keyframeLayer(dt) {
    const m = this.motion, k = this.kf;
    const dur = Math.max(0.4, Number(k.anim.duration_s) || 0.4);
    k.t += dt;
    if (!k.anim.loop && k.t >= dur) { k.t = dur; k.out = true; }
    if (k.out) k.w = Math.max(0, k.w - dt / KF_BLEND);
    else k.w = Math.min(1, k.w + dt / KF_BLEND);
    const s = sampleKeyframes(k.anim, k.anim.loop ? k.t : Math.min(k.t, dur));
    const e = EASE(k.w);
    if (k.ghost) {
      for (const [bone, q0] of k.ghost) {
        const nb = this._kfBone(bone);
        if (!nb) continue;
        k.bones.add(bone);                       // the final frame resets it too
        nb.node.quaternion.copy(q0).slerp(nb.rest, e);
      }
      if (e >= 1) k.ghost = null;
    }
    for (const [bone, off] of Object.entries(s.bones)) {
      const nb = this._kfBone(bone);
      if (!nb) continue;                       // rig without this bone: rest
      k.bones.add(bone);
      // target = rest * offset (offsets are REST-RELATIVE, XYZ-local); the
      // blend is the slerp geodesic rest -> rest*off, so rest⁻¹*current is
      // exactly off^e and the per-axis clamp below reads the right numbers
      const target = this._q2.copy(nb.rest).multiply(this._kq.set(off.x, off.y, off.z, off.w));
      nb.node.quaternion.copy(nb.rest).slerp(target, e);
      // slerp arcs between two clamped corners can bulge a hair past a
      // per-axis box; re-clamp the blended offset so the limits hold EVERY
      // frame (mirrors motion._boundBone for the gaze chain). Branch-aware:
      // the euler box is per-ROTATION, not per-canonical-decomposition — a
      // hinge spin past 90° on Y canonically reads X/Z=±180° and must not
      // be clamped from that branch (sample.deg says which branch is meant).
      const lim = KEYFRAME_LIMITS[bone];
      if (lim) {
        const rel = this._q1.copy(nb.rest).conjugate().multiply(nb.node.quaternion);
        const c = clampRelEuler(rel, lim, (s.deg && s.deg[bone]) || [0, 0, 0]);
        this._e1.set(c[0], c[1], c[2]);
        this._q2.setFromEuler(this._e1);
        if (rel.angleTo(this._q2) > 1e-9) {
          nb.node.quaternion.copy(nb.rest).multiply(this._q2);
        }
      }
    }
    // landing cushion: sink the hips UNDER the doc curve around touchdowns
    // (stateless in doc time -> seeking / QA sampling at any t is exact).
    // Docs without an airborne rise: c == 0 -> hipsEff == s.hips_y exactly.
    let hipsEff = s.hips_y;
    let tuckDeg = null, blendW = null;
    const docT = k.anim.loop ? k.t : Math.min(k.t, dur);
    if (k.autoLegs && k.autoLegs.enabled && k.autoLegs.eff) {
      hipsEff = k.autoLegs.eff(docT);
      if (k.autoLegs.tuck) tuckDeg = k.autoLegs.tuck(docT) * e;
      if (k.autoLegs.blend) blendW = k.autoLegs.blend(docT) * e;
    }
    // QA export: the EXACT effective hips target this frame used (doc curve
    // + landing cushion), so the capture gate can compare the written hips
    // against hipsEff instead of the raw doc curve (capture_frames.py
    // evaluate_custom_gates; docs without an airborne rise: hipsEff == doc).
    k.hipsEff = hipsEff;
    k.hipsDoc = Number.isFinite(s.hips_y) ? s.hips_y : 0;
    // Take-off crouch envelope 0..1 (stateless doc time, same source as
    // hipsEff): drives the matching torso lean + unkeyed arm swing so the
    // crouch reads as a real load-up, not just folded knees.
    const ad = k.autoLegs ? k.autoLegs.anticipDepth : 0;
    const anticipA = (k.autoLegs && k.autoLegs.anticip)
      ? k.autoLegs.anticip(docT) : 0;
    k.anticip = anticipA;
    const anticipEnv = k.autoLegs && k.autoLegs.anticip && k.autoLegs.anticip.env
      ? k.autoLegs.anticip.env(docT)
      : (ad > 0.02 ? Math.min(1, anticipA / ad) : 0);
    if (hipsEff || s.hips_y || k.hipsY) {
      const hips = m._node('hips');
      if (hips && m._restPos) {
        hips.position.y = m._restPos.y + hipsEff * e;
        k.hipsY = true;
      }
    }
    // hips_y hop legs: crouch plants the feet (IK), airborne rides + tucks.
    // Solved with the BLEND-SCALED effective offset and written absolutely,
    // so the feet stay pinned through the blend-in and both branches hit
    // exact rest as e -> 0 (the same 0.25 s envelope as every keyed bone).
    if (k.autoLegs && k.autoLegs.enabled) this._autoLegs(k, hipsEff * e, tuckDeg, blendW);
    if (k.autoLegs) this._autoTorso(k, anticipEnv * e);
    const em = this.vrm.expressionManager;
    if (em) {
      for (const [name, v] of Object.entries(s.expression)) {
        if (!(v > 0)) continue;
        k.expr.add(name);
        try { em.setValue(name, v * e); } catch { /* persona without it */ }
      }
    }
    if (k.out && k.w <= 0) this._kfFinalFrame(k);
  }

  // motion-cached bone (rest from motion._rest) or a bone nothing else ever
  // writes (left-hand fingers …): its live quaternion IS the rest — snapshot.
  _kfBone(bone) {
    const m = this.motion;
    const node = m._node(bone);
    if (node) {
      const rest = m._rest.get(bone);
      return rest ? { node, rest } : null;
    }
    const n2 = this.vrm.humanoid?.getNormalizedBoneNode?.(bone) || null;
    if (!n2) return null;
    let r = this._kfRest.get(bone);
    if (!r) { r = n2.quaternion.clone(); this._kfRest.set(bone, r); }
    return { node: n2, rest: r };
  }

  // legs written by the hips_y hop solver (docs/SELF_ANIMATION.md). World
  // targets from legs.js -> bone quaternions with the SAME rule proven for
  // IK arm/leg grabs: the minimal world arc PRE-MULTIPLIES the bone's rest
  // WORLD quaternion, then local = parentWorld^-1 * worldTarget. Synthetic
  // identity-frame tests pass without this and lie; real VRMs do nothing.
  _autoLegs(k, hipsYeff, tuckDeg = null, blendW = null) {
    const m = this.motion;
    k.autoLegs.solve = {};
    if (!(Math.abs(hipsYeff) > 1e-5)) {
      // legs bent last frame but zero this frame (crossing hips_y = 0, the
      // cushion releasing, or the last keyframe): write ONE exact rest frame
      // so seeking/QA sampling lands on exact rest at zero-hips doc times.
      if (k.autoLegs.active) {
        for (const bone of k.autoLegs.bones) {
          const nb = this._kfBone(bone);
          if (nb) nb.node.quaternion.copy(nb.rest);
        }
        k.autoLegs.active = false;
      }
      return;
    }
    const T = this.THREE;
    const scene = m.vrm.scene;
    scene.updateMatrixWorld(true);              // hips_y applied: hips is live
    // facing: the MEASURED rig frame (attach-time toes/eyes landmarks via
    // _rigFrame) — NOT the scene quaternion. The grab fix proved the scene
    // +z guess is up to 180 deg off her real facing on VRM1-style exports
    // (the owner rig), and every hinge axis built from it tilts the knee
    // plane out of her sagittal plane (owner: hop legs "bent to the side").
    const forward = this._rigFrame().fwd;
    const legs = {};
    const plan = [];
    for (const side of ['left', 'right']) {
      const leg = this._legRest && this._legRest[side];
      if (!leg) continue;
      const hipN = m._node(`${side}UpperLeg`);
      const kneeN = m._node(`${side}LowerLeg`);
      const footN = m._node(`${side}Foot`);
      if (!hipN || !kneeN || !footN) continue;        // rig without this bone
      const p0 = hipN.getWorldPosition(new T.Vector3());
      plan.push({ side, leg, hipN, kneeN, footN, p0 });
      legs[side] = {
        hip: leg.hip, knee: leg.knee, ankle: leg.ankle,
        hipLive: [p0.x, p0.y, p0.z],   // root the chain on the ACTUAL hip
      };
    }
    const solved = solveHopLegs({ legs, forward, hipsY: hipsYeff, tuckFlexDeg: tuckDeg, blendW });
    for (const { side, leg, hipN, kneeN, footN, p0 } of plan) {
      const sol = solved[side];
      if (!sol) continue;
      // rest WORLD directions read live BEFORE any write this frame (the
      // keyframe layer owns the legs here; unkeyed ones still sit at rest)
      const p1 = kneeN.getWorldPosition(new T.Vector3());
      const p2 = footN.getWorldPosition(new T.Vector3());
      const u0 = p1.clone().sub(p0).normalize();
      const w0 = p2.clone().sub(p1).normalize();
      const hipW = hipN.getWorldQuaternion(new T.Quaternion());
      const kneeW = kneeN.getWorldQuaternion(new T.Quaternion());
      let qH, qK;
      const fr = leg.frame;
      if (fr && sol.pole) {
        // TWIST-LOCKED absolute orientation (ik.js quatFromFrames, the same
        // rule the limb grabs use): the minimal arc only fixes the long axis
        // — the roll about the bone is left to parallel transport, so the
        // kneecap/bend plane drifts with the frame history (the grabs'
        // "the leg twist, depending on mouse movement" fix). R maps the
        // rest frame (axis + anatomical hinge reference) onto (solved dir,
        // solve pole): worldQ = R * restWorldQ, pure function of the solve.
        const rH = new T.Quaternion().fromArray(
          quatFromFrames(fr.d0Thigh, fr.r0Thigh, sol.thighDir, sol.pole));
        const rK = new T.Quaternion().fromArray(
          quatFromFrames(fr.d0Shin, fr.r0Shin, sol.shinDir, sol.pole));
        qH = rH.multiply(new T.Quaternion().fromArray(fr.q0ThighW));
        qK = rK.multiply(new T.Quaternion().fromArray(fr.q0ShinW));
      } else {
        qH = new T.Quaternion()
          .setFromUnitVectors(u0, new T.Vector3().fromArray(sol.thighDir))
          .multiply(hipW);
        qK = new T.Quaternion()
          .setFromUnitVectors(w0, new T.Vector3().fromArray(sol.shinDir))
          .multiply(kneeW);
      }
      const parentQ = (hipN.parent || scene)
        .getWorldQuaternion(new T.Quaternion());
      const wroteHip = this._writeAutoLeg(k, `${side}UpperLeg`,
        parentQ.invert().multiply(qH));
      // parent reference for children = the world quaternion the thigh ACTUALLY
      // holds after this frame's writes (ours, or the doc's key when it won)
      const hipNow = wroteHip ? qH : hipW;
      const wroteKnee = this._writeAutoLeg(k, `${side}LowerLeg`,
        hipNow.clone().invert().multiply(qK));
      // foot: FLAT while planted (angle 0 -> bone untouched, stays flat);
      // airborne it rides the shin and points ~15 deg beyond it
      if (footN && sol.footArc && Math.abs(sol.footArc.angle) > 1e-4) {
        // D2: the roll composes onto the foot world UNDER the just-written
        // knee (refresh matrices so the carried-along world is live)
        scene.updateMatrixWorld(true);
        const footW = footN.getWorldQuaternion(new T.Quaternion());
        const qF = new T.Quaternion()
          .setFromAxisAngle(new T.Vector3().fromArray(sol.footArc.axis), sol.footArc.angle)
          .multiply(footW);
        this._writeAutoLeg(k, `${side}Foot`,
          (wroteKnee ? qK : kneeW).clone().invert().multiply(qF));
      }
      k.autoLegs.solve[side] = { mode: sol.mode, kneeFlexDeg: +sol.kneeFlexDeg.toFixed(2),
                                 thighFlexDeg: +sol.thighFlexDeg.toFixed(2) };
      if (fr && sol.pole) {
        // ROLL QA (mirrors the grab gate): roll of the written thigh about
        // its own axis vs the anatomical hinge pole (deg). Twist-locked
        // solves read ~0; parallel-transported minimal arcs grow.
        const rHq = quatFromFrames(fr.d0Thigh, fr.r0Thigh, sol.thighDir, sol.pole);
        k.autoLegs.solve[side].twistDeg = twistAngleDeg(sol.thighDir,
          new T.Vector3().fromArray(fr.r0Thigh)
            .applyQuaternion(new T.Quaternion().fromArray(rHq)).toArray(),
          sol.pole);
      }
    }
    k.autoLegs.active = Object.keys(k.autoLegs.solve).length > 0;
  }

  /**
   * Crouch body language (docs/SELF_ANIMATION.md anticipation crouch): at
   * envelope env (0..1, stateless doc time — SAME design as the legs) the
   * torso pitches FORWARD (spine, HOP_LEGS.leanDeg, inside the spine
   * KEYFRAME_LIMITS +/-15 rule) and UNKEYED upper arms swing BACK
   * (armBackDeg). Both are world arcs about the sagittal hinge axis
   * PRE-MULTIPLYING the live WORLD quaternion (the rule _autoLegs proves:
   * no Euler convention, works on mirrored rigs), written through
   * _writeAutoLeg so a doc key always wins, the euler box clamps, and the
   * final frame / _autoLegs zero path restore exact rest via
   * k.autoLegs.bones.
   */
  _autoTorso(k, env) {
    k.autoLegs.torso = k.autoLegs.torso || new Set();
    if (!(env > 0.02)) {
      if (k.autoLegs.torso.size) {              // env fell back to 0: exact rest
        for (const bone of k.autoLegs.torso) {
          const nb = this._kfBone(bone);
          if (nb && !k.autoLegs.keyed.has(bone)) nb.node.quaternion.copy(nb.rest);
        }
        k.autoLegs.torso.clear();
      }
      return;
    }
    const m = this.motion, T = this.THREE;
    const scene = m.vrm.scene;
    scene.updateMatrixWorld(true);
    const face = this._rigFrame().fwd;   // measured frame (see _autoLegs)
    const axis = new T.Vector3(face[2], 0, -face[0]).normalize(); // sagittal hinge
    const pitch = (bone, deg) => {
      const nb = this._kfBone(bone);
      if (!nb || k.autoLegs.keyed.has(bone)) return;
      const worldQ = nb.node.getWorldQuaternion(new T.Quaternion());
      const parentQ = (nb.node.parent || scene)
        .getWorldQuaternion(new T.Quaternion());
      const q = new T.Quaternion().setFromAxisAngle(axis, deg * Math.PI / 180)
        .multiply(worldQ);
      if (this._writeAutoLeg(k, bone, parentQ.invert().multiply(q))) {
        k.autoLegs.torso.add(bone);
      }
    };
    pitch('spine', HOP_LEGS.leanDeg * env);     // torso pitches FORWARD
    for (const side of ['left', 'right']) {
      // DOWN bones: +angle about this axis swings them BACKWARD (mirror of
      // the tuck's thigh-forward which uses a DOWN bone at a NEGATIVE angle)
      pitch(`${side}UpperArm`, HOP_LEGS.armBackDeg * env);
    }
  }

  // Write one auto-leg bone ABSOLUTELY (the solver already folded in the
  // blend weight through hips_y*e), clamped into its KEYFRAME_LIMITS euler
  // box on the canonical branch, and register it in k.bones so the final
  // frame restores exact rest like every other keyframe write.
  _writeAutoLeg(k, bone, localTarget) {
    if (k.autoLegs.keyed.has(bone)) return;    // a doc key always wins
    const nb = this._kfBone(bone);
    if (!nb) return;
    const rel = nb.rest.clone().invert().multiply(localTarget);
    const lim = KEYFRAME_LIMITS[bone];
    if (lim) {
      // CANONICAL branch ([0,0,0] hint), exactly as the QA harness re-checks
      // these bones: the previous self-derived hint made clampRelEuler pick
      // whatever branch the decomposition landed on, so a twist-locked knee
      // (> 90 deg hinge) could sit on the alt branch and read as out-of-box
      // against the canonical gate. Same branch on both sides = same answer.
      const c = clampRelEuler(rel, lim, [0, 0, 0]);
      rel.setFromEuler(new this.THREE.Euler(c[0], c[1], c[2], 'XYZ'));
    }
    nb.node.quaternion.copy(nb.rest).multiply(rel);
    k.bones.add(bone);
    k.autoLegs.bones.add(bone);
    return true;
  }

  // ONE exact ew=0 frame, then let go (the grab-release rule): every bone
  // this layer wrote returns to EXACTLY rest, hips_y to the rest position,
  // and each expression goes back to whatever the life layer itself holds
  // (zero for anything it no longer drives) so the handover cannot pop.
  _kfFinalFrame(k) {
    const m = this.motion;
    for (const bone of k.bones) {
      const nb = this._kfBone(bone);
      if (nb) nb.node.quaternion.copy(nb.rest);
    }
    if (k.hipsY) {
      const hips = m._node('hips');
      if (hips && m._restPos) hips.position.y = m._restPos.y;
    }
    const em = this.vrm.expressionManager;
    if (em) {
      for (const name of k.expr) {
        const mine = m._expr?.[name]?.current;
        const v = Number.isFinite(mine) ? mine
          : (m._vowel && Number.isFinite(m._vowel[name]) ? m._vowel[name] : 0);
        try { em.setValue(name, v); } catch { /* persona without it */ }
      }
    }
    this.kf = null;
  }

  // sit legs/spine offsets blend on top of whatever the life layer wrote;
  // hips Y position gets the pin-offset (closed-loop, so hips LAND on the line).
  _sitLayer(dt) {
    const m = this.motion;
    const s = this.sitState;
    const legs = m.rig.legs;
    const e = EASE(s.w);
    const ts = legs ? legs.thighSign : 1;
    const ks = legs ? legs.kneeSign : 1;
    // SIT_THIGH/SIT_KNEE at FULL weight are the measured seated shape
    // (thighs ~13 deg from horizontal toward the viewer, knee flex ~75 deg,
    // shins near-vertical). The old depth-adaptive decay (legs hung straighter
    // the deeper the hips dropped) read as STANDING cut by a line at the 85%
    // edge: knee flex fell under 40 deg. docs/TOUCH.md wants thighs forward +
    // shins dangling on the screen edge at ANY sit depth, so the pose holds
    // full flex; the hip pin alone adapts to where the edge really is.
    const flex = 1;
    if (legs) {
      for (const side of ['left', 'right']) {
        const up = m._node(`${side}UpperLeg`);
        const lo = m._node(`${side}LowerLeg`);
        if (up) this._mulEuler(up, ts * SIT_THIGH * flex * e, 0, 0);
        if (lo) this._mulEuler(lo, ks * SIT_KNEE * flex * e, 0, 0);
      }
      const spine = m._node('spine');
      if (spine) this._mulEuler(spine, ts * SIT_SPINE * flex * e, 0, 0);
    }
    // pin the hips onto the edge line
    const hips = m._node('hips');
    if (!hips || !m._restPos) return;
    if (s.edgeWorldY != null) {
      const y = hips.getWorldPosition(this._v1).y;
      s.offset = clamp(s.offset + (s.edgeWorldY - (m._restPos.y + s.offset)) * Math.min(1, dt * 12),
                       -1.7 * (legs?.legLen || 0.7), 0.25);
    } else if (s.edgePx != null && ctx_viewH(s)) {
      // px feedback: move hips so their projected y sits on the line.
      // screen-y is DOWN but world-y is UP: hips above the line (err > 0,
      // py < edge) must LOWER hips.position.y — hence offset -= err.
      const { viewH } = { viewH: s.viewH };
      m.vrm.scene.updateMatrixWorld(true);
      const p = hips.getWorldPosition(this._v1).clone().project(m.camera);
      const py = (1 - p.y) / 2 * viewH;
      const dist = Math.max(0.3, m.camera.position.distanceTo(this._v1));
      const mPerPx = (2 * Math.tan((m.camera.fov * Math.PI) / 360) * dist) / Math.max(1, viewH);
      const err = s.edgePx - py;   // px (down = positive)
      s.offset = clamp(s.offset - err * mPerPx * Math.min(1, dt * 15),
                       -1.7 * (legs?.legLen || 0.7), 0.25);
    }
    hips.position.y = m._restPos.y + s.offset * e;
  }

  // ── IK grabs ─────────────────────────────────────────────────
  /** The rig's measured world frame (docs/TOUCH.md anatomical bend planes):
   *  horizontal character forward + orthogonalised world up + her right.
   *  Forward comes from the LANDMARK MEASUREMENT taken at attach() (toes /
   *  eyes — ik.js measureFrontWorld): the scene quaternion's +z guess was
   *  180 deg wrong on the owner rig (VRM1-style facing local -z under a
   *  rotated scene), mirroring knee poles and hip caps while the harness
   *  gate — dotted with the same wrong vector — kept "passing". Falls back
   *  to the scene quaternion when the rig lacks landmarks. right = fwd x up
   *  only for informational use; SIDE signs come from measured bone lines
   *  (see _hipOutVec) because Left-authored rigs mirror cross products. */
  _rigFrame() {
    const T = this.THREE;
    const q = this.motion.vrm.scene.getWorldQuaternion(new T.Quaternion());
    let f;
    if (this._measFwd && this._measFwd.fwd) {
      f = new T.Vector3(this._measFwd.fwd[0], 0, this._measFwd.fwd[2]);
    } else {
      f = new T.Vector3(0, 0, 1).applyQuaternion(q);
    }
    const fl = Math.hypot(f.x, f.z);
    const fwd = fl > 1e-6 ? [f.x / fl, 0, f.z / fl] : [0, 0, 1];
    let up = new T.Vector3(0, 1, 0).applyQuaternion(q).toArray();
    up = norm(sub(up, mul(fwd, dot(up, fwd))));
    if (len(up) < 1e-6) up = [0, 1, 0];
    const right = cross(fwd, up);
    return { fwd, up, right };
  }

  _armState(side) {
    const arm = this.motion.rig.arms?.[side];
    return arm || null;
  }

  /** Unit OUTWARD vector for the LEFT hip, measured from the rig's own hip
   *  joints (leftHip - rightHip, flattened against gravity). Never derived
   *  from fwd/up: VRM rigs author Left on local +x, so a rig whose scene
   *  faces +z mirrors any cross-product side sign (the old fwd x up bug:
   *  abduction caps silently became adduction caps on such rigs).
   *  Right leg uses the negated vector. */
  _hipOutVec() {
    const L = this._legRest?.left, R = this._legRest?.right;
    if (!L || !R) return null;
    const d = [L.hip[0] - R.hip[0], 0, L.hip[2] - R.hip[2]];
    return len(d) > 1e-6 ? norm(d) : null;
  }

  _grabArm(id, side, g, ew) {
    const m = this.motion;
    const T = this.THREE;
    const arm = this._armState(side);
    const upN = m._node(`${side}UpperArm`);
    const loN = m._node(`${side}LowerArm`);
    const handN = m._node(`${side}Hand`);
    if (!arm || !upN || !loN) return;
    const S = upN.getWorldPosition(this._v1);           // live shoulder
    if (!g.home) g.home = arm.wrist.slice();            // spring-back target = rest wrist
    for (let i = 0; i < 3; i++) g.cur[i] += (g.raw[i] - g.cur[i]) * 0.35;
    let target = g.cur.slice();
    if (g.state === 'out') {
      // spring back: the IK target itself eases home
      for (let i = 0; i < 3; i++)      target[i] += (g.home[i] - target[i]) * (1 - ew);
      if (g.shake) {
        const wob = Math.sin(g.outT * Math.PI * 2 * 3.4) * 0.14 * arm.len * ew;
        target[0] += wob; target[2] -= wob * 0.5;
      }
    }
    target = clampOutsideCapsule(target, this.torso.a, this.torso.b,
                                 this.torso.r + 0.02);
    g.clamped = target.slice();     // px-metric reference: what IK was told
    // CCD ARM solver (docs/IK_CCD.md default): the proxy chain solves the
    // same grab; the analytic two-bone path below stays the ?ik=analytic
    // fallback and the null-guard fall-through for rigs without the bones.
    if (this.solverMode === 'ccd' && this._grabArmCcd(side, g, ew, target)) return;
    // ANATOMICAL bend plane (owner: "when you hold her limbs, they bend the
    // wrong way"): the elbow points BACKWARD/so the forearm folds toward the
    // front — pole from the measured rig frame (ik.js anatomicalPole), not
    // the rest perpendicular, which degenerates on A-pose rigs where the
    // rest arm is nearly straight. maxFlex 145 deg: no hyperextension, no
    // over-fold past a natural bend.
    const aw = this._armAnalyticWorldQuats(side, target, S, g);
    if (!aw) return;
    const qWorldU = aw.qU, qWorldL = aw.qL;
    const parentQ = upN.parent ? upN.parent.getWorldQuaternion(new T.Quaternion()) : new T.Quaternion();
    const localU = parentQ.invert().multiply(qWorldU);
    const localL = qWorldU.clone().invert().multiply(qWorldL);
    const restU = m._rest.get(`${side}UpperArm`), restL = m._rest.get(`${side}LowerArm`);
    upN.quaternion.copy(restU).slerp(this._limit(restU, localU, GRAB_LIMITS[`${side}UpperArm`]), ew);
    loN.quaternion.copy(restL).slerp(this._limit(restL, localL, GRAB_LIMITS[`${side}LowerArm`]), ew);
    if (handN) {
      handN.updateMatrixWorld(true);   // live wrist for the next measure
      g.solved = handN.getWorldPosition(new T.Vector3()).toArray();
    }
  }

  /** CCD arm grab (docs/IK_CCD.md): the proxy chain in ik_ccd.js solves the
   *  same grab the analytic path below would. Returns false (caller falls
   *  through to analytic) when the rig lacks the bones or the chain is
   *  degenerate. The grab anchor (opts.anchor from pick.js) is the effector;
   *  without one the effector is the wrist, exactly as the analytic path. */
  /** Analytic pole solution world quats for one arm (shared by the analytic
   *  grab path and the CCD hybrid seed): anatomical elbow pole from the
   *  MEASURED rig frame, twist-locked orientation via ik.js quatFromFrames
   *  when the attach-time rest frames exist. Returns { qU, qL } or null when
   *  the target is out of reach. */
  _armAnalyticWorldQuats(side, target, S, g) {
    const arm = this._armState(side);
    if (!arm) return null;
    const { fwd: rf, up: ru } = this._rigFrame();
    const pole = anatomicalPole(sub(target, S.toArray()), rf, ru, 'elbow');
    const sol = solveTwoBoneIK(S.toArray(), target, arm.l1, arm.l2, pole,
                               { maxFlexDeg: 145 });
    if (!sol) return null;
    return this._armQuatsFromDirs(side, sol, pole, g);
  }

  /** Twist-locked world quats from a solveTwoBoneIK result (the shared tail
   *  of _armAnalyticWorldQuats and the CCD anchor seeds). */
  _armQuatsFromDirs(side, sol, pole, g) {
    const m = this.motion, T = this.THREE;
    const arm = this._armState(side);
    const fr = this._armFrames?.[side];
    let qWorldU, qWorldL;
    if (fr) {
      const rU = new T.Quaternion().fromArray(
        quatFromFrames(fr.d0Upper, fr.r0Upper, sol.dirUpper, pole));
      const rL = new T.Quaternion().fromArray(
        quatFromFrames(fr.d0Lower, fr.r0Lower, sol.dirLower, pole));
      qWorldU = rU.multiply(new T.Quaternion().fromArray(arm.restWorldUpper));
      qWorldL = rL.multiply(new T.Quaternion().fromArray(arm.restWorldLower));
      if (g) g.twistDeg = twistAngleDeg(sol.dirUpper,
        new T.Vector3().fromArray(fr.r0Upper).applyQuaternion(
          new T.Quaternion().fromArray(
            quatFromFrames(fr.d0Upper, fr.r0Upper, sol.dirUpper, pole))).toArray(),
        pole);
    } else {
      const qU = new T.Quaternion().setFromUnitVectors(
        new T.Vector3().fromArray(arm.restDirUpper), new T.Vector3().fromArray(sol.dirUpper));
      const qL = new T.Quaternion().setFromUnitVectors(
        new T.Vector3().fromArray(arm.restDirLower), new T.Vector3().fromArray(sol.dirLower));
      qWorldU = qU.multiply(new T.Quaternion().fromArray(arm.restWorldUpper));
      qWorldL = qL.multiply(new T.Quaternion().fromArray(arm.restWorldLower));
    }
    return { qU: qWorldU, qL: qWorldL };
  }

  /** ANALYTIC anatomical seed for the CCD hybrid (docs/IK_CCD.md): the world
   *  quats + hinge axis this frame's effector must sit on. lowerArm anchor:
   *  the chain is (l1, |local|) — the wrist continues along the same forearm
   *  direction; upperArm anchor: the upper arm points at the target and the
   *  base forearm fold is kept; hand anchor: (l1, l2 + |local|). Returns
   *  { upper, lower, hinge } (world quats + world hinge axis) or null. */
  _grabArmSeed(side, target, S, effWhich, effLocal) {
    const m = this.motion, T = this.THREE;
    const arm = this._armState(side);
    if (!arm) return null;
    const { fwd: rf, up: ru } = this._rigFrame();
    const pole = anatomicalPole(sub(target, S.toArray()), rf, ru, 'elbow');
    const off = effLocal ? Math.hypot(effLocal[0], effLocal[1], effLocal[2]) : 0;
    const hingeOf = (du, dl) => {
      const h = new T.Vector3().crossVectors(
        new T.Vector3().fromArray(du), new T.Vector3().fromArray(dl));
      return (h.length() < 1e-3 ? new T.Vector3().fromArray(pole) : h).normalize().toArray();
    };
    if (effWhich === 'upper') {
      // point the upper arm at the target, keep the base forearm fold. Aim
      // the BONE AXIS (restWorld * -Y) at the target, not restDirUpper: the
      // shoulder->elbow chord and the bone axis differ by the child bone's
      // off-axis offset, and the effector rides the bone axis.
      const dirU = norm(sub(target, S.toArray()));
      const fr = this._armFrames?.[side];
      const upN = m._node(`${side}UpperArm`), loN = m._node(`${side}LowerArm`);
      if (!upN || !loN) return null;
      const qUb = upN.parent
        ? new T.Quaternion().setFromRotationMatrix(upN.parent.matrixWorld)
            .multiply(upN.quaternion)
        : upN.quaternion.clone();
      const qLb = qUb.clone().multiply(loN.quaternion);
      const restWU = new T.Quaternion().fromArray(arm.restWorldUpper);
      const d0Axis = new T.Vector3(0, -1, 0).applyQuaternion(restWU).toArray();
      const qU = fr
        ? new T.Quaternion().fromArray(
            quatFromFrames(d0Axis, fr.r0Upper, dirU, pole))
            .multiply(restWU)
        : new T.Quaternion().setFromUnitVectors(
            new T.Vector3().fromArray(arm.restDirUpper), new T.Vector3().fromArray(dirU))
            .multiply(new T.Quaternion().fromArray(arm.restWorldUpper));
      const qL = qU.clone().multiply(qUb.clone().invert().multiply(qLb));
      const dl = new T.Vector3(0, -1, 0).applyQuaternion(qL).toArray();
      return { upper: qU, lower: qL, hinge: hingeOf(dirU, dl) };
    }
    const l2 = effWhich === 'lower'
      ? Math.max(1e-3, Math.min(off, arm.l2))     // anchor along the forearm
      : arm.l2 + off;                             // hand anchor: wrist + offset
    const sol = solveTwoBoneIK(S.toArray(), target, arm.l1, l2, pole,
                               { maxFlexDeg: 145 });
    if (!sol) return null;
    const aw = this._armQuatsFromDirs(side, sol, pole, null);
    return { upper: aw.qU, lower: aw.qL, hinge: hingeOf(sol.dirUpper, sol.dirLower) };
  }

  _grabArmCcd(side, g, ew, target) {
    const m = this.motion;
    const T = this.THREE;
    const arm = this._armState(side);
    const upN = m._node(`${side}UpperArm`);
    const loN = m._node(`${side}LowerArm`);
    const handN = m._node(`${side}Hand`);
    const shN = m._node(`${side}Shoulder`);
    if (!arm || !upN || !loN) return false;
    let rig = this._ccd.get(side);
    if (!rig) {
      rig = new CcdArmRig(T);
      if (shN) rig.setShoulder();
      this._ccd.set(side, rig);
    }
    // effector: the grab anchor's bone + local offset, else the wrist. An
    // upperArm anchor's held point is its ON-AXIS projection (the
    // perpendicular part of a near-shoulder press is noise for aiming —
    // upperArmHoldLocal), so the effector rides the bone axis at that
    // distance and the seed's axis-at-target aim lands it on the target.
    let effWhich = 'hand';
    let effLocal = [0, 0, 0];
    if (g.anchor) {
      const bn = g.anchor.bone;
      effWhich = bn === `${side}UpperArm` ? 'upper'
        : bn === `${side}LowerArm` ? 'lower' : 'hand';
      effLocal = effWhich === 'upper'
        ? upperArmHoldLocal(g.anchor.local, arm.l1)
        : g.anchor.local;
    }
    const { fwd, up, right } = this._rigFrame();
    // proxy root sits at the FIRST chain bone's parent world; when the
    // shoulder link is present that is the shoulder's parent (upperChest),
    // otherwise the upperArm's parent — never the shoulder itself, or the
    // shoulder local would be applied twice.
    const firstN = shN || upN;
    const parentN = firstN.parent || m.vrm.scene;
    const S = upN.getWorldPosition(new T.Vector3());
    // HYBRID: the analytic anatomical solution for THIS frame's effector is
    // the seed; CCD on the proxy only refines the residual and the shoulder
    // link (ik_ccd.js). No seed -> fall through to the analytic path.
    const seed = this._grabArmSeed(side, target, S, effWhich, effLocal);
    if (!seed) return false;
    // shoulder-link engage distance = the grab's own effector reach
    const armLen = effWhich === 'hand' ? arm.l1 + arm.l2
      : effWhich === 'lower' ? arm.l1 + Math.min(len(effLocal), arm.l2)
      : len(effLocal);
    const res = rig.solve({
      chain: { mid: shN || undefined, upper: upN, lower: loN, hand: handN || undefined },
      parentWorld: parentN.matrixWorld,
      targetWorld: target,
      effWhich, effLocal,
      fwd, up, right,
      baseQuats: { mid: shN ? shN.quaternion.clone() : undefined,
                   upper: upN.quaternion.clone(), lower: loN.quaternion.clone(),
                   hand: handN ? handN.quaternion.clone() : undefined },
      restQuats: { mid: m._rest.get(`${side}Shoulder`),
                   upper: m._rest.get(`${side}UpperArm`),
                   lower: m._rest.get(`${side}LowerArm`),
                   hand: m._rest.get(`${side}Hand`) },
      // upper free to converge for ANCHOR grabs only: the rest-relative
      // copy-out cap fought the solve (a raised arm needs >2.4 rad from
      // rest). Wrist grabs keep the 2.4 rad cap — it is what holds the elbow
      // behind the shoulder-hand line on the edge frames.
      limits: { upper: effWhich === 'hand' ? GRAB_LIMITS[`${side}UpperArm`] : Math.PI,
                lower: GRAB_LIMITS[`${side}LowerArm`],
                hand: GRAB_LIMITS[`${side}UpperArm`] },
      // the QA harness re-checks every bone's LOCAL euler against its
      // KEYFRAME_LIMITS box; box-clamp the hand write-back only.
      boxes: { hand: handN ? KEYFRAME_LIMITS[`${side}Hand`] : undefined },
      ew,
      // The shoulder link rotates the SHOULDER bone, which drags the whole
      // arm — and for an UPPER-ARM anchor the held point is rigid to the
      // upper arm, so the link would only pull it off the cursor (its
      // engage distance is the hold distance s, so it is always on for a
      // near-shoulder press). Upper-arm anchors swing the upper arm only.
      shoulderJoint: shN && effWhich !== 'upper'
        ? shN.getWorldPosition(new T.Vector3()).toArray() : null,
      armLen,
      seed,
    });
    if (!res) return false;
    g.solved = res.handWorld;
    g.twistDeg = res.twistDeg;
    g.iterations = res.iterations;
    g.reachM = +(arm.l1 + arm.l2).toFixed(4);
    g.shoulderDeg = res.shoulderDeg;
    g.elbowFlexDeg = res.elbowFlexDeg;
    return true;
  }

  _grabLeg(side, g, ew) {
    const m = this.motion;
    const T = this.THREE;
    const leg = this._legRest?.[side];
    const hipN = m._node(`${side}UpperLeg`);
    const kneeN = m._node(`${side}LowerLeg`);
    const ankleN = m._node(`${side}Foot`);
    if (!leg || !hipN || !kneeN) return;
    const H = hipN.getWorldPosition(this._v1);           // live hip joint
    if (!g.home && ankleN) g.home = ankleN.getWorldPosition(new this.THREE.Vector3()).toArray();
    for (let i = 0; i < 3; i++) g.cur[i] += (g.raw[i] - g.cur[i]) * 0.3;
    let target = g.cur.slice();
    if (g.state === 'out') {
      // ease the IK target back to where the ankle was when we grabbed it
      const home = g.home || target;
      for (let i = 0; i < 3; i++) target[i] += (home[i] - target[i]) * (1 - ew);
    }
    target = clampOutsideCapsule(target, this.torso.a,
                                 [this.torso.b[0], this.torso.b[1] + 0.1, this.torso.b[2]],
                                 this.torso.r * 0.9);
    // ANATOMICAL bend plane (docs/TOUCH.md, owner: "pull her leg forwards
    // and the knee bends UP, not backwards"): the knee always sits FORWARD
    // of the hip-foot line; when the foot is dragged far enough forward the
    // pole swings UP so the knee rises like a leg lift (ik.js
    // anatomicalPole + the rig's measured world frame — no per-rig signs,
    // no rest perpendicular, which lied on A-pose rigs). The hip itself is
    // range-capped BEFORE the solve: backward extension <= 30 deg, outward
    // abduction <= 45 deg; forward/up is free. maxFlex 150 deg on the knee.
    const { fwd: rf, up: ru } = this._rigFrame();
    const Hw = H.toArray();
    // OUTWARD direction measured from the rig's OWN hip line (leftHip -
    // rightHip), NOT from fwd x up: VRM rigs model Left on local +x, so a
    // rig authored facing +z would flip a cross-product sign and cap the
    // wrong side (adduction) — the hip axis is the only honest source.
    const hipOut = this._hipOutVec();
    if (!hipOut) return;
    target = clampHipTarget(Hw, target, rf, ru,
                            side === 'left' ? hipOut : mul(hipOut, -1));
    // OWNER RULE (ik.js screenUpLegRaiseBias): a FOOT grabbed and dragged UP
    // on screen means LEG RAISE — raise the target toward her front, never
    // let the ray physics slide a rising foot behind the hip (that reads as
    // the knee folding backwards / heel-to-butt from her front view).
    target = screenUpLegRaiseBias(Hw, target, rf);
    g.clamped = target.slice();     // px-metric reference: what IK was told
    const pole = anatomicalPole(sub(target, Hw), rf, ru, 'knee');
    const sol = solveTwoBoneIK(Hw, target, leg.l1, leg.l2, pole,
                               { maxFlexDeg: 150 });
    if (!sol) return;
    // TWIST-LOCKED absolute orientation (ik.js quatFromFrames + the
    // attach-time rest frames): the old path read the CURRENT world quats
    // every frame and pre-multiplied a minimal arc — that parallel-
    // transports roll about each bone, so the leg corkscrewed depending on
    // the mouse path (owner: "the leg did also twist, depending on mouse
    // movement. It shouldn't twist either"). R = F E^T is a pure function
    // of (rest frame, solved dirs, pole): same target -> same pose.
    const fr = leg.frame;
    if (!fr) return;
    const rHq = quatFromFrames(fr.d0Thigh, fr.r0Thigh, sol.dirUpper, pole);
    const rH = new T.Quaternion().fromArray(rHq);
    const rK = new T.Quaternion().fromArray(
      quatFromFrames(fr.d0Shin, fr.r0Shin, sol.dirLower, pole));
    const qWorldH = rH.multiply(new T.Quaternion().fromArray(fr.q0ThighW));
    const qWorldK = rK.multiply(new T.Quaternion().fromArray(fr.q0ShinW));
    g.twistDeg = twistAngleDeg(sol.dirUpper,
      new T.Vector3().fromArray(fr.r0Thigh).applyQuaternion(
        new T.Quaternion().fromArray(rHq)).toArray(), pole);
    const parentQ = hipN.parent.getWorldQuaternion(new T.Quaternion());
    const localH = parentQ.invert().multiply(qWorldH);
    const localK = qWorldH.clone().invert().multiply(qWorldK);
    const restH = m._rest.get(`${side}UpperLeg`), restK = m._rest.get(`${side}LowerLeg`);
    // blend from the CURRENT pose (sit-aware): ew=1 is the absolute IK pose,
    // ew=0 lands exactly back on sit/stand. The hard cap is always vs REST.
    const baseH = hipN.quaternion.clone(), baseK = kneeN.quaternion.clone();
    hipN.quaternion.copy(baseH).slerp(this._limit(restH, localH, GRAB_LIMITS[`${side}UpperLeg`]), ew);
    kneeN.quaternion.copy(baseK).slerp(this._limit(restK, localK, GRAB_LIMITS[`${side}LowerLeg`]), ew);
    if (ankleN) {
      ankleN.updateMatrixWorld(true);   // live ankle for the next measure
      g.solved = ankleN.getWorldPosition(new T.Vector3()).toArray();
    }
  }

  _grabHead(g, ew) {
    const m = this.motion;
    const headN = m._node('head');
    if (!headN) return;
    for (let i = 0; i < 3; i++) g.cur[i] += (g.raw[i] - g.cur[i]) * 0.3;
    const hw = headN.getWorldPosition(this._v1);
    const d = this._v2.set(g.cur[0], g.cur[1], g.cur[2]).sub(hw);
    if (d.lengthSq() < 1e-8) return;
    // facing from the MEASURED rig frame (attach landmarks) — the same
    // 180-deg scene-quaternion flip that mirrored leg bends also mirrored
    // head yaw
    const [fx, , fz] = this._rigFrame().fwd;
    const fl = Math.hypot(fx, fz) || 1;
    const ux = fx / fl, uz = fz / fl;            // unit facing (horizontal)
    const rx = -uz, rz = ux;                     // unit right = facing x up? (left-handed screen sense used by gaze)
    const yaw = Math.atan2(d.x * rx + d.z * rz, d.x * ux + d.z * uz);
    const pitch = Math.atan2(d.y, Math.hypot(d.x, d.z));
    const rest = m._rest.get('head');
    const x = clamp(pitch, HEAD_GRAB_LIMITS.x[0], HEAD_GRAB_LIMITS.x[1]);
    const y = clamp(yaw, HEAD_GRAB_LIMITS.y[0], HEAD_GRAB_LIMITS.y[1]);
    const z = clamp(0.06 * Math.sign(yaw), HEAD_GRAB_LIMITS.z[0], HEAD_GRAB_LIMITS.z[1]);
    this._e1.set(x * ew, y * ew, z * ew);
    this._q1.setFromEuler(this._e1);
    headN.quaternion.copy(rest).multiply(this._q1);
  }

  // ── helpers ──
  _boneDir(fromN, toN) {
    const a = fromN.getWorldPosition(this._v2.clone());
    const b = toN.getWorldPosition(this._v3.clone());
    return b.sub(a).normalize();
  }

  _limit(restQ, qT, maxAng) {
    const a = restQ.angleTo(qT);
    return a > maxAng ? restQ.clone().slerp(qT, maxAng / a) : qT;
  }

  _mulEuler(node, x, y, z) {
    this._e1.set(x, y, z);
    this._q1.setFromEuler(this._e1);
    node.quaternion.multiply(this._q1);
  }

  /** QA/measurement hook (window.rikoMeasure reports these to the harness).
   *  legAngles are measured from the LIVE WORLD joint positions (deg):
   *    thighBelowHoriz = thigh angle below the hip's horizontal plane
   *                      (negative = knee ABOVE horizontal; seated gate |x|<=30)
   *    thighZ          = knee-minus-hip world z (toward the viewer: > 0)
   *    kneeFlex        = angle(thigh, shin) at the knee (seated gate 70..110)
   *    shinFromVertical= angle(shin, straight-down) (seated gate <= 25)
   *  hipsErrPx = projected hips y minus the sit edge line (gate |x| <= 6). */
  debug() {
    const m = this.motion;
    const T = this.THREE;
    const out = { grabs: {}, sitting: !!this.sitState, sitEdge: null, hipsOffset: null,
                  reacts: [...this.reacts.keys()], flinchX: this.flinchX,
                  keyframes: null,
                  torso: { ...this.torso }, legAngles: {},
                  // honest per-frame evidence for the grab QA (raw cursor-space
                  // target vs the eased/clamped one, per-bone deviation vs rest)
                  patPeakRollDeg: +(this._patPeakDeg || 0).toFixed(2), boneAngles: {} };
    if (this.kf) {
      const k = this.kf;
      out.keyframes = { name: k.anim.name || '', t: +k.t.toFixed(3),
                        w: +k.w.toFixed(3), out: k.out, preview: !!k.preview };
      out.autoLegs = k.autoLegs ? [...k.autoLegs.bones] : [];
      out.autoLegSolve = (k.autoLegs && k.autoLegs.enabled) ? k.autoLegs.solve : {};
      out.kfBones = {};
      for (const bone of k.bones) {
        const nb = this._kfBone(bone);
        if (!nb) continue;
        // rest-relative offset of the live bone: quaternion + angle (QA gate:
        // the harness compares this against its own independent sample)
        const off = this._q1.copy(nb.rest).conjugate().multiply(nb.node.quaternion);
        out.kfBones[bone] = { deg: +(nb.rest.angleTo(nb.node.quaternion) * 180 / Math.PI).toFixed(3),
                              q: [+off.x.toFixed(6), +off.y.toFixed(6),
                                  +off.z.toFixed(6), +off.w.toFixed(6)],
                              rest: [+nb.rest.x.toFixed(6), +nb.rest.y.toFixed(6),
                                     +nb.rest.z.toFixed(6), +nb.rest.w.toFixed(6)] };
      }
      const hipsN = m._node('hips');
      out.kfHipsY = (k.hipsY && hipsN && m._restPos)
        ? +(hipsN.position.y - m._restPos.y).toFixed(4) : 0;
      // effective hips target the layer USED this frame (doc + cushion) and
      // the raw doc sample — the capture gate gates against these
      out.kfHipsEff = Number.isFinite(k.hipsEff) ? +k.hipsEff.toFixed(4) : 0;
      out.kfHipsDoc = Number.isFinite(k.hipsDoc) ? +k.hipsDoc.toFixed(4) : 0;
    }
    for (const bn of Object.keys(GRAB_LIMITS)) {
      const n = m._node(bn), r = m._rest.get(bn);
      if (n && r) out.boneAngles[bn] = +(r.angleTo(n.quaternion) * 180 / Math.PI).toFixed(2);
    }
    for (const [name, r] of this.reacts) {
      if (name === 'headTilt' && typeof r.rollDeg === 'number') {
        out.patRollDeg = +r.rollDeg.toFixed(2);
        out.patW = +r.w.toFixed(3);
      }
    }
    // character-forward (horizontal, world) — the MEASURED landmark frame
    // from attach (see _rigFrame) — for the backward-knee gate
    // (docs/SELF_ANIMATION.md): every metric below is signed against it, so
    // a mirrored rig reads identical signs AND a landmark-flipped rig no
    // longer grades itself against its own mirrored frame (the owner rig
    // circularity: gate said kneeFwd>0 while her knee folded backwards).
    const fwd = this._rigFrame().fwd;
    out.worldForward = fwd.map((v) => +v.toFixed(4));
    out.forwardSrc = (this._measFwd && this._measFwd.src) || 'scene-quaternion';
    out.legLandmarks = this._measLandmarks || null;
    const pitchFwd = (v) =>
      +(Math.atan2(dot(v, fwd), -v[1]) * 180 / Math.PI).toFixed(2); // +=forward lean of the bone
    // sideways-bend QA (hop-legs fix): the hinge axis a correct sagittal
    // bend must spin about = fwd x up (character right); the per-side
    // OUTWARD vector comes from the measured hip line (_hipOutVec).
    const { up: rigUp } = this._rigFrame();
    const hingeAxis = norm(cross(fwd, rigUp));
    const hipOutQ = this._hipOutVec();

    for (const [id, g] of this.grabs) {
      out.grabs[id] = { state: g.state, w: +g.w.toFixed(3),
                        raw: g.raw.map((v) => +v.toFixed(4)),
                        target: g.cur.map((v) => +v.toFixed(4)), shake: g.shake };
      if (g.clamped) out.grabs[id].clamped = g.clamped.map((v) => +v.toFixed(4));
      if (g.solved) out.grabs[id].solved = g.solved.map((v) => +v.toFixed(4));
      // ROLL QA (owner symptom 3): twist of the solved upper bone about its
      // own axis vs the anatomical hinge pole, deg. Twist-locked solves
      // read ~0; parallel-transported minimal arcs grow with the mouse path.
      if (Number.isFinite(g.twistDeg)) out.grabs[id].twistDeg = g.twistDeg;
      if (Number.isFinite(g.twistStepDeg)) out.grabs[id].twistStepDeg = g.twistStepDeg;
      // CCD arm-solver QA (docs/IK_CCD.md): which solver ran, its fixed
      // iteration count, the chain reach it was given, and the shoulder-link
      // angle this frame (0 = link idle).
      const kindA = GRAB_KIND[id];
      if (kindA && kindA.chain === 'arm') {
        out.grabs[id].solver = this.solverMode;
        if (Number.isFinite(g.iterations)) out.grabs[id].iterations = g.iterations;
        if (Number.isFinite(g.reachM)) out.grabs[id].reachM = g.reachM;
        if (Number.isFinite(g.shoulderDeg)) out.grabs[id].shoulderDeg = g.shoulderDeg;
        if (Number.isFinite(g.elbowSideDeg)) out.grabs[id].elbowSideDeg = g.elbowSideDeg;
      }
      // anatomical bend QA (docs/TOUCH.md): signed perpendicular offset of
      // the hinge from its hip-foot / shoulder-hand line ALONG character
      // forward. KNEE wants > 0 (knee in front of the line); ELBOW wants
      // < 0 (elbow behind the line / folding toward the front). flexDeg is
      // the live hinge fold (0 = straight). A mirrored rig reads the SAME
      // signs because both are dotted with the rig's own forward.
      const kind = GRAB_KIND[id];
      if (kind && (kind.chain === 'arm' || kind.chain === 'leg')) {
        const sgn = out.worldForward;
        const [aJ, jJ, bJ, tag] = kind.chain === 'leg'
          ? [`${kind.side}UpperLeg`, `${kind.side}LowerLeg`, `${kind.side}Foot`, 'knee']
          : [`${kind.side}UpperArm`, `${kind.side}LowerArm`, `${kind.side}Hand`, 'elbow'];
        const nA = m._node(aJ) || (m.vrm.humanoid?.getNormalizedBoneNode?.(aJ));
        const nJ = m._node(jJ) || (m.vrm.humanoid?.getNormalizedBoneNode?.(jJ));
        const nB = m._node(bJ) || (m.vrm.humanoid?.getNormalizedBoneNode?.(bJ));
        if (nA && nJ && nB && sgn) {
          const pA = nA.getWorldPosition(new T.Vector3()).toArray();
          const pJ = nJ.getWorldPosition(new T.Vector3()).toArray();
          const pB = nB.getWorldPosition(new T.Vector3()).toArray();
          out.grabs[id][`${tag}FwdM`] = bendSideSignM(pA, pJ, pB, sgn);
          const u1 = norm(sub(pA, pJ)), u2 = norm(sub(pB, pJ));
          out.grabs[id][`${tag}FlexDeg`] = +(180 - Math.acos(clamp(dot(u1, u2), -1, 1))
            * 180 / Math.PI).toFixed(1);
          if (kind.chain === 'leg') {
            // knee-rise QA (docs/TOUCH.md "foot forward-up"): live knee world
            // y vs bodyQA.legRest[side].knee[1]. Hip angles MIRROR
            // clampHipTarget's own parameterisation (asin of the signed unit
            // direction component), so the harness gate reads exactly what
            // the clamp caps: backward extension <= 30, outward abduction <= 45.
            const { fwd: hf } = this._rigFrame();
            const hipOut = this._hipOutVec();
            const th = norm(sub(pJ, pA));
            const asinDeg = (v) => Math.asin(clamp(v, -1, 1)) * 180 / Math.PI;
            out.grabs[id].kneeY = +pJ[1].toFixed(4);
            out.grabs[id].hipExtBackDeg = +asinDeg(-dot(th, hf)).toFixed(1);
            if (hipOut) {
                const outVec = kind.side === 'left' ? hipOut : mul(hipOut, -1);
                out.grabs[id].hipAbdDeg = +asinDeg(dot(th, outVec)).toFixed(1);
            }
          }
        }
      }
    }
    const wp = (n) => (n ? n.getWorldPosition(new T.Vector3()).toArray() : null);
    const angDeg = (a, b) => {
      const la = len(a), lb = len(b);
      if (!(la > 1e-9 && lb > 1e-9)) return null;
      return Math.acos(clamp(dot(a, b) / (la * lb), -1, 1)) * 180 / Math.PI;
    };
    for (const side of ['left', 'right']) {
      const hip = wp(m._node(`${side}UpperLeg`));
      const knee = wp(m._node(`${side}LowerLeg`));
      const ankle = wp(m._node(`${side}Foot`));
      if (!hip || !knee || !ankle) continue;
      const th = sub(knee, hip), sh = sub(ankle, knee);
      const legR = this._legRest && this._legRest[side];
      // knee offset from its hip->ankle line along character forward (m):
      // NEGATIVE = the knee is BEHIND the hip-ankle line (backwards leg).
      const line = sub(ankle, hip);
      const lLen = len(line);
      let kneeFwdM = null;
      let kneeLatM = null, kneePlaneDevDeg = null, thighTwistDeg = null;
      if (lLen > 1e-6) {
        const u = mul(line, 1 / lLen);
        const tt = clamp(dot(sub(knee, hip), u), 0, lLen);
        const Pc = add(hip, mul(u, tt));
        kneeFwdM = +dot(sub(knee, Pc), fwd).toFixed(4);
        // LATERAL knee offset from the hip-ankle line along the side's own
        // OUTWARD vector (+ = knee splayed outward): the sideways-bend
        // metric the forward-only kneeFwdM gate could never see (the owner rig
        // hop: knees swung out of the sagittal plane, kneeFwdM stayed ~0).
        if (hipOutQ) {
          const outVec = side === 'left' ? hipOutQ : mul(hipOutQ, -1);
          kneeLatM = +dot(sub(knee, Pc), outVec).toFixed(4);
        }
        // bend-plane deviation: angle between the hip-knee-ankle plane's
        // normal and the ideal sagittal hinge axis (fwd x up). 0 = knees
        // bend exactly forward; 90 = sideways. Degenerate near-straight
        // legs read null.
        const flexNow = angDeg(th, sh);
        if (flexNow > 10) {
          const nrm = cross(th, sh);
          const nl = len(nrm);
          if (nl > 1e-6) {
            kneePlaneDevDeg = +(Math.acos(clamp(Math.abs(dot(nrm, hingeAxis))
              / (nl * len(hingeAxis)), -1, 1)) * 180 / Math.PI).toFixed(1);
          }
        }
      }
      // live bone ROLL (twist-locked writes read ~0, minimal arcs drift):
      // applied rotation of the thigh vs its rest world frame, measured as
      // roll of the anatomical hinge reference about the live thigh axis.
      const legFr = legR && legR.frame;
      const thN = m._node(`${side}UpperLeg`);
      if (legFr && thN && lLen > 1e-6) {
        const q0w = new T.Quaternion().fromArray(legFr.q0ThighW);
        const A = thN.getWorldQuaternion(new T.Quaternion()).multiply(q0w.invert());
        const ref = new T.Vector3().fromArray(legFr.r0Thigh)
          .applyQuaternion(A).toArray();
        const poleRef = norm(sub(fwd, mul(norm(th), dot(fwd, norm(th)))));
        thighTwistDeg = twistAngleDeg(th, ref, poleRef);
      }
      out.legAngles[side] = {
        kneeFwdM,                              // < 0 = knee behind hip-ankle line
        kneeLatM,                              // + = knee outward of the line
        kneePlaneDevDeg,                       // bend-plane tilt from sagittal
        thighTwistDeg,                         // live thigh roll vs rest frame
        hipWorld: hip.map((v) => +v.toFixed(4)),
        kneeWorld: knee.map((v) => +v.toFixed(4)),
        thighPitchFwdDeg: pitchFwd(th),        // < 0 = thigh flexed backwards
        ankleFwdOfKneeM: +dot(sh, fwd).toFixed(4), // < 0 = foot swung behind the knee
        thighBelowHoriz: +(90 - angDeg(th, [0, -1, 0])).toFixed(2),
        thighZ: +th[2].toFixed(4),
        kneeFlex: +angDeg(th, sh).toFixed(2),
        shinFromVertical: +angDeg(sh, [0, -1, 0]).toFixed(2),
        // hop-legs evidence (docs/SELF_ANIMATION.md acceptance): thigh flex
        // vs the rig's OWN rest thigh direction, and how far the foot moved
        // from its rest world spot (dy + xz drift; planted gates: <=1 cm /
        // <=2 cm). Ground is world y = 0 in the page.
        thighFlexDeg: legR ? +angDeg(th, sub(legR.knee, legR.hip)).toFixed(2) : null,
        footWorld: ankle.map((v) => +v.toFixed(4)),
        footDyRestM: legR ? +(ankle[1] - legR.ankle[1]).toFixed(4) : null,
        footXzDriftM: legR
          ? +Math.hypot(ankle[0] - legR.ankle[0], ankle[2] - legR.ankle[2]).toFixed(4) : null,
      };
    }
    // Crouch body-language QA: torso pitch about the sagittal hinge
    // (+=forward, same fwd frame as above) and the anticipation envelope
    // (meters of added hip dip at this doc time).
    const spineNb = this._kfBone('spine');
    if (spineNb) {
      // toArray(): dot()/up[1] index into plain arrays — a THREE.Vector3
      // has no numeric indices (silently NaN).
      const up = new T.Vector3(0, 1, 0)
        .applyQuaternion(spineNb.node.getWorldQuaternion(new T.Quaternion()))
        .toArray();
      out.spinePitchFwdDeg = +(Math.atan2(dot(up, fwd), up[1]) * 180 / Math.PI)
        .toFixed(2);
    }
    const kk = this.kf;
    out.anticipM = kk && Number.isFinite(kk.anticip) ? +kk.anticip.toFixed(4) : 0;
    if (this.sitState) {
      const s = this.sitState;
      out.sitEdge = this.sitState.edgePx ?? this.sitState.edgeWorldY;
      out.hipsOffset = +this.sitState.offset.toFixed(4);
      out.sitW = +this.sitState.w.toFixed(3);
      const hips = m._node('hips');
      if (hips) out.hipsWorldY = +hips.getWorldPosition(new T.Vector3()).y.toFixed(4);
      if (s.edgePx != null && s.viewH > 0 && m.camera && hips) {
        const p = hips.getWorldPosition(new T.Vector3()).project(m.camera);
        out.hipsPx = +(((1 - p.y) / 2) * s.viewH).toFixed(2);
        out.hipsErrPx = +(out.hipsPx - s.edgePx).toFixed(2);
      }
    }
    return out;
  }
}

const ctx_viewH = (s) => (s.edgeWorldY != null) || (Number.isFinite(s.edgePx) && s.viewH > 0);
