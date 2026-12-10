// The life layer: everything that moves her every frame, under the
// director's instructions. Needs three.js (passed in, imported only by the
// page) — the pure parts live in director.js / gestures.js.
//
// Layers mixed here, every frame, on the VRM's *normalized* bones (so a
// persona swap re-targets everything for free):
//   - blink (with occasional double blinks)
//   - breathing (spine)
//   - gaze: eye saccades via vrm.lookAt (small jumps every 1-3 s), big idle
//     glances every 20-40 s, camera lock while listening/speaking, pointer
//     follow inside the window, look-away for embarrassment; the EYES lead
//     and the HEAD bone alone follows (eyes lead, head follows). The neck /
//     chest NEVER take gaze rotation: garments are skinned across the chain
//     (on Furina the shirt rides neck+head, the jacket only chest), so any
//     split of one turn across bones shears them apart. A glance past the
//     head's comfortable range (> BIG_GLANCE_YAW) turns the WHOLE BODY
//     smoothly from the HIPS instead (feet planted), then she turns back.
//   - ambient head sway (smaller while she is just idling) — head bone only,
//     same skinning reason
//   - gesture player: keyframed poses from gestures.js (slerp-eased in/out,
//     arms included), or @pixiv/three-vrm-animation clips when the owner
//     dropped .vrma files into client/animations/
//   - expression blending (emotion tags) + tilt for teasing
//
// THE ONE RULE: every frame starts from the rest pose. attach() snapshots
// each bone's rest quaternion (captured after the page has lowered the
// arms), update() restores them, and every additive layer composes a
// quaternion *offset* on top (never `bone.rotation.x +=` across frames —
// that accumulated forever and spun her head off her neck). The head-chain
// offsets are hard-clamped per bone (head yaw ±0.4, pitch -0.2..0.25,
// roll ±0.12) so no combination of gesture + gaze + sway + tilt can ever
// exceed a believable head turn; the hips get at most ±0.6 yaw from a big
// glance (body turn).
//
// The head bone is reserved for the gaze/sway layers; gestures act on the
// neck instead, so nodding never fights looking at you.

import { GESTURES, POSE_BONES, sampleGesture, mirrorPose } from './gestures.js';
import { sampleArm, gestureEnvelope, solveTwoBoneIK } from './ik.js';
import { walkPose, cadence, WALK_BONES } from './walk.js';

const BLEND_IN = 0.35;   // gesture ease-in (s)
const BLEND_OUT = 0.4;   // gesture ease-out (s)
const EASE = (x) => x * x * (3 - 2 * x);
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
// Deterministic idle stream: the grab gates sit millimetres from their
// boundary and Math.random's per-run phases made the elbow-behind gate flake
// ~1 run in 15. A fixed-seed LCG keeps the idle alive while making every
// gate a pure function of the code.
let _idleSeed = 0x5EED1234 >>> 0;
const rnd = () => { _idleSeed = (Math.imul(_idleSeed, 1664525) + 1013904223) >>> 0; return _idleSeed / 4294967296; };
const rand = (lo, hi) => lo + rnd() * (hi - lo);
// frame-rate independent smoothing factor for exponential approach
const smoothK = (dt, tau) => 1 - Math.exp(-dt / tau);

// Hard bounds on any head-chain bone's offset from rest (radians). The gaze
// budget is head-only now (skin weights shear when one turn is split across
// neck+chest), so HEAD_LIMITS == the gaze envelope + sway/tilt slack.
const HEAD_LIMITS = { x: [-0.2, 0.25], y: [-0.4, 0.4], z: [-0.12, 0.12] };
// a glance whose DIRECTION (from the head) exceeds this much yaw turns the
// whole body from the hips instead of twisting the neck/torso further
const BIG_GLANCE_YAW = 0.45;              // ~26°: past this, the body follows
const BODY_TURN_LIMIT = 0.6;              // max hips yaw from a big glance
const HIP_TURN_LIMITS = { x: [-0.15, 0.15], y: [-0.6, 0.6], z: [-0.15, 0.15] };
// safety net for IK-driven arms: a solved local target quaternion may never
// sit further than this from the rest quaternion (radians, vs the rest pose).
// Comfortably above every natural raise (~2.4 rad max here) so it only ever
// catches a degenerate solve; the QA sim asserts bones stay under 2.7.
const MAX_ARM_ANGLE = 2.6;
const GAZE_FOLLOW = { yaw: 0.35, pitch: [-0.2, 0.25] };  // the head's own budget
const IDLE_AMBIENT = 0.4;    // sway shrinks to 40 % while idle

// bones the life layer touches: everything a gesture may touch, plus 'head'
// (POSE_BONES is the gesture vocabulary; the head bone is reserved for the
// gaze/sway layers and must still be cached + rest-snapshotted)
const MOTION_BONES = [
  ...POSE_BONES, 'head',
  // walk cycle (walk.js): rest snapshots for the legs too
  'hips', 'leftUpperLeg', 'leftLowerLeg', 'leftFoot',
  'rightUpperLeg', 'rightLowerLeg', 'rightFoot',
];

// bones each gesture may touch (union over keys), for clean blend-back
const GESTURE_BONES = {};
for (const [name, g] of Object.entries(GESTURES)) {
  const set = new Set();
  for (const k of g.keys) for (const b of Object.keys(k.bones)) set.add(b);
  GESTURE_BONES[name] = [...set];
}

export class AvatarMotion {
  constructor(THREE, { scene, camera }) {
    this.THREE = THREE;
    this.scene = scene;
    this.camera = camera;
    this.vrm = null;
    this.t = 0;

    // gaze objects (created once, live in the scene forever)
    this.eyeTarget = new THREE.Object3D();
    this.headPivot = new THREE.Object3D();
    this._ray = new THREE.Raycaster();
    this._ndc = new THREE.Vector2();
    this._plane = new THREE.Plane();
    scene.add(this.eyeTarget, this.headPivot);

    this.gazeMode = 'free';   // 'free' | 'camera'
    this._pointer = { active: false, x: 0, y: 0, seenAt: -10 };
    this._pointerPoint = new THREE.Vector3();
    this._awayUntil = -1;
    this._awaySide = 1;

    this._nextBlink = rand(2, 6);
    this._blinkT = -1;
    this._doubleBlink = false;
    this._nextSaccade = 0;
    this._saccade = { yaw: 0, pitch: 0 };
    this._nextGlance = rand(20, 40);
    this._glance = { until: 0, yaw: 0, pitch: 0 };
    // smoothed head-follow (the eyes move first; the head catches up slowly)
    this._followYaw = 0;
    this._followPitch = 0;
    this._energy = 1;         // ambient-motion scale: calm while idle, 1 while busy

    this._expr = {};          // expressionName -> {current, target}
    this._vowels = {};
    this._vowel = { aa: 0, ih: 0, ee: 0, oh: 0, ou: 0 };
    this._tilt = 0; this._tiltOn = false;
    this._bodyTurn = 0;        // smoothed hips yaw from big glances
    this._gazeOverride = null; // QA/render hook: force a gaze {yaw, pitch}

    this.gesture = null;      // {name, loop, t, w, ending, clip?, action?, bones}
    this._ghost = null;
    this.mixer = null;
    this.walkActive = null;   // walk cycle state (setWalk / _walkLayer)

    this._rest = new Map();   // bone -> rest quaternion (snapshotted in attach())
    // per-frame scratch (no GC churn at 60 fps)
    this._q1 = new THREE.Quaternion();
    this._q2 = new THREE.Quaternion();
    this._e1 = new THREE.Euler();
    this._v1 = new THREE.Vector3();
    this._v2 = new THREE.Vector3();
    this._v3 = new THREE.Vector3();
  }

  // ── persona hot-swap: rebind everything to the new VRM ──
  attach(vrm) {
    this.vrm = vrm;
    this.mixer = null;
    this.gesture = null;
    this._ghost = null;
    this.walkActive = null;
    this._expr = {};
    this._vowel = { aa: 0, ih: 0, ee: 0, oh: 0, ou: 0 };
    this._followYaw = 0;
    this._followPitch = 0;
    this.vrm1 = vrm.meta.metaVersion !== '0';
    this._boneCache = new Map();
    this._rest = new Map();
    // the page has already lowered the arms and rotateVRM0()'d this model,
    // but the matrices are stale until something renders — refresh before
    // reading any world position (rest snapshot AND rig profile depend on it)
    if (vrm.scene?.updateMatrixWorld) vrm.scene.updateMatrixWorld(true);
    for (const b of MOTION_BONES) {
      const n = vrm.humanoid.getNormalizedBoneNode(b);
      if (n) {
        this._boneCache.set(b, n);
        // snapshot the rest pose NOW: the page has already lowered the arms
        // to ±1.3 (index.html attach()) before calling us
        this._rest.set(b, n.quaternion.clone());
        if (b === 'hips') this._restPos = n.position.clone();  // walk bob baseline
      }
    }
    this.rig = this._buildRig();
    vrm.lookAt.target = this.eyeTarget;   // eyes follow the fast pivot
    this._resetGaze();
  }

  /**
   * Everything the IK gestures and the camera framing need to know about
   * THIS rig, measured from its rest pose (see ik.js for the shape). Returns
   * null when the arm chain is incomplete — IK gestures then no-op on the
   * arms instead of guessing proportions.
   */
  _buildRig() {
    const T = this.THREE;
    const node = (n) => this._boneCache.get(n)
      || this.vrm.humanoid?.getNormalizedBoneNode(n) || null;
    const wp = (n) => {
      const b = node(n);
      return b ? b.getWorldPosition(new T.Vector3()).toArray() : null;
    };
    const d = (a, b) => (a && b ? Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]) : 0);
    // rest WORLD quaternion of a bone (as array) — _applyArms needs it to turn
    // a world-space direction solve into a local rotation for rigs whose bone
    // local frames point anywhere (which is every real VRM)
    const qwd = (n) => {
      const b = node(n);
      return b ? b.getWorldQuaternion(new T.Quaternion()).toArray() : [0, 0, 0, 1];
    };
    const arms = {};
    for (const [side, sideSign] of [['right', -1], ['left', 1]]) {
      const shoulder = wp(`${side}UpperArm`);   // the joint: upperArm node origin
      const elbow = wp(`${side}LowerArm`);
      const wrist = wp(`${side}Hand`);
      if (!shoulder || !elbow || !wrist) continue;
      const l1 = d(shoulder, elbow), l2 = d(elbow, wrist);
      if (!(l1 > 1e-4 && l2 > 1e-4)) continue;
      const nrm = (a, b) => {
        const v = [b[0] - a[0], b[1] - a[1], b[2] - a[2]];
        const l = Math.hypot(...v) || 1;
        return v.map((x) => x / l);
      };
      arms[side] = { side, sideSign, shoulder, elbow, wrist, l1, l2, len: l1 + l2,
                     restDirUpper: nrm(shoulder, elbow), restDirLower: nrm(elbow, wrist),
                     restWorldUpper: qwd(`${side}UpperArm`), restWorldLower: qwd(`${side}LowerArm`) };
    }
    if (!arms.right && !arms.left) return null;
    const head = wp('head') || [0, 1.4, 0];
    const neck = wp('neck') || [head[0], head[1] - 0.12, head[2]];
    const eL = wp('eyeLeft'), eR = wp('eyeRight');
    // head length: eye spacing is the most transferable head measurement
    // VRMs carry; fall back to the neck->head bone distance
    const headLen = eL && eR && d(eL, eR) > 1e-4
      ? Math.min(0.34, Math.max(0.12, 2.3 * d(eL, eR)))
      : Math.min(0.34, Math.max(0.12, 1.3 * d(head, neck)));
    // visual top/bottom (clothes, hats, feet) for camera framing
    let bboxTop = head[1] + 0.6 * headLen, bboxBottom = 0;
    try {
      const box = new T.Box3().setFromObject(this.vrm.scene);
      if (box.isFinite?.() !== false && !box.isEmpty()) {
        bboxTop = box.max.y;
        bboxBottom = Math.min(0, box.min.y);
      }
    } catch { /* procedural rig (tests): no geometry, use the estimate */ }
    const chest = wp('chest') || wp('upperChest') || wp('spine') || [0, (head[1] + neck[1]) / 2, 0];
    const shW = Math.abs((arms.right?.shoulder[0] ?? 0) - (arms.left?.shoulder[0] ?? 0)) || 0.3;
    // Leg geometry for the walk cycle (walk.js): bone lengths plus which way
    // rotation.x moves THIS rig's foot and bends the knee — probed, never
    // assumed (the VRM0 mirror is applied up front, but bone axes still vary).
    const legs = (() => {
      const u = node('leftUpperLeg'), l = node('leftLowerLeg'), f = node('leftFoot');
      if (!u || !l || !f) return null;
      const u0 = u.quaternion.clone(), l0 = l.quaternion.clone();
      const at = (b) => { this.vrm.scene.updateMatrixWorld(true); return b.getWorldPosition(new T.Vector3()); };
      const hip = at(u), knee0 = at(l), foot0 = at(f);
      u.rotateX(0.35);
      const thighSign = at(f).z - foot0.z >= 0 ? 1 : -1;
      u.quaternion.copy(u0);
      l.rotateX(0.35);
      const kneeSign = at(f).z - foot0.z >= 0 ? -1 : 1;   // foot back => knee flexes at +x
      u.quaternion.copy(u0);
      l.quaternion.copy(l0);
      this.vrm.scene.updateMatrixWorld(true);
      const l1 = hip.distanceTo(knee0), l2 = knee0.distanceTo(foot0);
      if (!(l1 > 0.05) || !(l2 > 0.05)) return null;
      return { legLen: l1 + l2, thighSign, kneeSign, footRestY: foot0.y };
    })();
    return {
      arms,
      legs,
      shoulderWidth: shW,
      headLen,
      headTop: head[1] + 0.62 * headLen,   // top of the skull (hats excluded; bboxTop covers them)
      head, neck, chin: [head[0], head[1] - 0.5 * headLen, head[2] + 0.35 * headLen],
      chest, bboxTop, bboxBottom,
      // rest-pose ankle bone height (null when the rig has no leg bones).
      // bboxBottom is the raw scene box and can sit BELOW the visible soles
      // (dropped/hidden meshes); framing that needs the real floor of the
      // BODY uses this instead.
      footY: legs ? legs.footRestY : null,
      height: Math.max(0.3, bboxTop - Math.min(0, bboxBottom)),  // for walk speed scaling
    };
  }

  detach(vrm) {
    if (vrm && vrm.lookAt && vrm.lookAt.target === this.eyeTarget) vrm.lookAt.target = null;
    if (this.vrm === vrm) {
      this.vrm = null; this.gesture = null; this.mixer = null;
      this.walkActive = null;
      this._rest = new Map();
    }
  }

  _node(bone) { return this._boneCache.get(bone) || null; }

  _headPos(out) {
    const h = this._node('head') || this._node('neck');
    return h ? h.getWorldPosition(out) : out.set(0, 1.4, 0);
  }

  // ── director / page hooks ───────────────────────────────────
  setGazeMode(mode) { this.gazeMode = mode; }

  setPointer(x, y, active) {
    this._pointer.x = x; this._pointer.y = y;
    this._pointer.active = active;
    if (active) this._pointer.seenAt = this.t;
  }

  lookAway(seconds = 2) {
    this._awayUntil = this.t + seconds;
    this._awaySide = rnd() < 0.5 ? -1 : 1;
  }

  tilt(on) { this._tiltOn = !!on; }

  /** QA/render hook: force the gaze offset {yaw, pitch} (radians) or null. */
  setGazeOverride(o) {
    this._gazeOverride = o ? { yaw: +o.yaw || 0, pitch: +o.pitch || 0 } : null;
  }

  /** Blend VRM expressions toward the emotion map's target (null = neutral). */
  applyEmotion(name, value) {
    for (const n of ['happy', 'angry', 'sad', 'relaxed', 'surprised']) {
      this._target(n, n === name ? value : 0);
    }
  }

  // target store is _vowels; _vowel is the SMOOTHED value _vowelShapes
  // attacks/releases every frame (R2-fix renamed one and broke the other —
  // lip-sync silently degraded to raw-reset jitter). Keep them separate.
  setVowelTarget(w) { this._vowels = w; }  // from vowelWeights()

  /**
   * Play a gesture. `clip` (optional) is a THREE.AnimationClip from
   * @pixiv/three-vrm-animation; when present it replaces the built-in pose
   * and owns the bones it animates (we only keep eyes/blinks/breath alive).
   */
  playGesture(name, { clip = null, loop = false } = {}) {
    if (!this.vrm) return;
    const g = GESTURES[name];
    if (!g && !clip) return;
    const same = this.gesture && this.gesture.name === name && !this.gesture.ending;
    if (same) return;
    const old = this.gesture;
    if (old && !old.ending) {
      this._beginGestureBlendOut(old);
      if (!old.clip) { old.t += 0; this._ghost = old; }  // keep easing the old pose out
    }
    this.gesture = {
      name, loop: clip ? loop : (g ? g.loop : false), t: 0, w: 0, ending: false,
      clip, bones: g ? GESTURE_BONES[name] : null, action: null,
    };
    if (clip) {
      this.mixer = this.mixer || new this.THREE.AnimationMixer(this.vrm.scene);
      const action = this.mixer.clipAction(clip);
      action.reset();
      action.setLoop(loop ? this.THREE.LoopRepeat : this.THREE.LoopOnce, loop ? Infinity : 1);
      action.clampWhenFinished = !loop;
      if (old && old.action) action.crossFadeFrom(old.action, BLEND_IN, false);
      else action.fadeIn(BLEND_IN);
      action.play();
      this.gesture.action = action;
      // three's PropertyMixer SKIPS writing a bone whenever the accumulated
      // track value is unchanged since the last frame (apply() diffs the two
      // accumulator slots) — keyframe holds and constant / all-identity
      // tracks therefore never rewrite the bone, and every offset we add
      // after mixer.update (breath!) accumulates on top instead of being
      // refreshed. So the clip's QUATERNION channels are applied by hand
      // every frame below (absolute value = authored pose, slerped toward
      // rest by the gesture weight); the mixer stays only for position and
      // blendshape channels, where a stale-hold write is harmless.
      const owned = [];
      for (const tr of clip.tracks) {
        const dot = tr.name.indexOf('.');
        if (dot <= 0 || tr.name.slice(dot + 1) !== 'quaternion') continue;
        const node = this.scene.getObjectByName(tr.name.slice(0, dot));
        if (!node) continue;
        // rest = the bone's value when we attached this persona (arms already
        // lowered): the clip's "no motion" value must land there, not on the
        // raw bind rest.
        const bname = [...this._boneCache.entries()].find(([, n]) => n === node)?.[0];
        const rest = (bname && this._rest.get(bname)) || node.quaternion.clone();
        owned.push({ ip: tr.createInterpolant(new Float32Array(4)), node, rest: rest.clone() });
      }
      this.gesture.clipBones = owned;
    }
  }

  /** Stop a running gesture (loop stop by the director, or one-shot over). */
  stopGesture(name) {
    if (!this.gesture) return;
    if (name && this.gesture.name !== name) return;
    this._beginGestureBlendOut(this.gesture);
  }

  _beginGestureBlendOut(g) {
    g.ending = true;
    if (g.action) {
      g.action.fadeOut(BLEND_OUT);
      const a = g.action;
      setTimeout(() => { a.stop(); a.reset(); }, BLEND_OUT * 1000 + 60);
    }
    // pose gestures hand their fade to the ghost slot; clip gestures stay
    // live so the manual pass can ease the authored pose back to rest over
    // BLEND_OUT (the mixer's fadeOut alone would leave the bones stranded:
    // see the write-skip note in playGesture).
    if (this.gesture === g && !g.clip) this.gesture = null;
  }

  // ── per frame (call BEFORE vrm.update) ──────────────────────
  update(dt) {
    if (!this.vrm) return;
    this.t += dt;
    const em = this.vrm.expressionManager;
    this._blink(em, dt);
    this._expressions(em, dt);
    this._vowelShapes(em, dt);

    const spine = this._node('spine');
    const neck = this._node('neck');
    const head = this._node('head');
    const hips = this._node('hips');

    const vrma = this.gesture && this.gesture.clip;   // VRMA owns the body bones
    // THE reset: every frame starts from the rest pose (the VRMA mixer
    // rewrites the bones it animates every frame anyway, so it is exempt).
    if (!vrma) this._resetPose();
    // walk cycle first: a gesture that starts while the blend-out runs owns
    // the shared bones (hips/spine/arms) on top of it
    if (!vrma) this._walkLayer(dt);

    // how busy is she? calm, small ambient motion while merely idling
    const busy = this.gazeMode !== 'free' || !!this.gesture || !!this._ghost;
    this._energy += ((busy ? 1 : IDLE_AMBIENT) - this._energy) * smoothK(dt, 1.0);

    let gesturePose = null;   // live gesture pose + weight, for the damp below
    let gestureW = 0;
    let hipsW = 0;            // how strongly a gesture owns the hips bone
    // a pose gesture that was just replaced keeps easing out (one ghost slot;
    // applied first so the live gesture always wins on shared bones)
    if (this._ghost) {
      const gh = this._ghost;
      const d = GESTURES[gh.name];
      gh.t += dt;
      gh.w = Math.max(0, gh.w - dt / BLEND_OUT);
      if (d && gh.w > 0.001) {
        const t = gh.loop ? gh.t % d.duration : Math.min(gh.t, d.duration);
        this._applyPose(mirrorPose(sampleGesture(gh.name, t), this.vrm1), gh.w, GESTURE_BONES[gh.name]);
        if (d.arms) this._applyArms(d.arms, t, { loop: d.loop, duration: d.duration, weight: gh.w });
        if (GESTURE_BONES[gh.name].includes('neck')) gestureW = gh.w;
        if (GESTURE_BONES[gh.name].includes('hips')) hipsW = gh.w;
      } else this._ghost = null;
    }
    if (this.gesture) {
      const g = this.gesture;
      g.t += dt;
      const d = GESTURES[g.name];
      const dur = d ? d.duration : Infinity;
      // D3 owner live bug: a one-shot keyframe gesture must self-expire.
      // Nothing else ever ends it — stopGesture only comes from the
      // director's endsAt (skipped under ?force=, lost across a persona
      // swap, dropped with a late event), and a stuck motion.gesture pins
      // busy at 1 forever: the whole dance sat faded to 0 with only the
      // D3 lower half moving. Loops keep running until stopped.
      if (!g.ending && !g.loop && !vrma && d && Number.isFinite(dur)
          && g.t >= dur + 0.05) {
        this.stopGesture(g.name);
      }
      // pose weight ramps (one-shots also self-ease via keyframes; loops need this)
      const rampIn = EASE(clamp(g.t / BLEND_IN, 0, 1));
      g.w = g.ending ? g.w : rampIn;
      if (g.ending) g.w = Math.max(0, g.w - dt / BLEND_OUT);
      if (!vrma && d) {
        let t = g.loop ? g.t % dur : Math.min(g.t, dur);
        gesturePose = mirrorPose(sampleGesture(g.name, t), this.vrm1);
        this._applyPose(gesturePose, g.w, GESTURE_BONES[g.name]);
        if (d.arms) this._applyArms(d.arms, t, { loop: d.loop, duration: dur, weight: g.w });
        if (GESTURE_BONES[g.name].includes('neck')) gestureW = Math.max(gestureW, g.w);
        if (GESTURE_BONES[g.name].includes('hips')) hipsW = Math.max(hipsW, g.w);
      }
      if (g.ending && (g.w <= 0.001 || (!g.clip && !d))) this.gesture = null;
    }
    if (this.mixer) this.mixer.update(dt);
    // absolute clip pose (see playGesture): every frame, every quaternion
    // channel, immune to three's unchanged-value write skip.
    if (vrma && this.gesture && this.gesture.clipBones) {
      const ct = this.gesture.action ? this.gesture.action.time : this.gesture.t;
      const w = clamp(this.gesture.w, 0, 1);
      for (const { ip, node, rest } of this.gesture.clipBones) {
        const v = ip.evaluate(ct);
        node.quaternion.set(v[0], v[1], v[2], v[3]);
        if (w < 1) node.quaternion.slerp(rest, 1 - w);
      }
    }

    // ── gaze (eyes + the smoothed head-follow target) ──
    const gaze = this._gaze(dt, vrma);

    // breathing (kept alive under everything; gestures own the spine while they run)
    const breath = Math.sin(this.t * 1.6) * 0.012 * (vrma ? 0.5 : 1);
    if (spine && !(gesturePose && gesturePose.spine !== undefined)) {
      this._offsetBone(spine, breath, 0, 0);   // under VRMA the mixer rewrote the bone
    }                                            // this frame, so this can't accumulate

    if (!vrma) {
      // ── additive layers as per-bone euler offsets, composed onto the
      //    rest/gesture quaternion as ONE quaternion each (order-free) ──
      const amb = this._energy;

      // ambient sway (head bone ONLY: garments skinned across neck+chest
      // shear apart when the gaze turn is split across the chain)
      const swayY = Math.sin(this.t * 0.45) * 0.05 * amb;
      const swayZ = Math.sin(this.t * 0.7) * 0.03 * amb;

      // tilt (teasing), smoothed toward 0/1
      this._tilt += ((this._tiltOn ? 1 : 0) - this._tilt) * smoothK(dt, 0.4);

      // head-follow: the EYES lead, the HEAD bone takes the whole turn.
      // While a gesture drives the head it owns that bone (a shake is not
      // a lean); the neck never receives gaze/sway/tilt (see header).
      const headDamp = 1 - 0.5 * gestureW;
      if (head) {
        this._offsetBone(head, gaze.pitch * headDamp,
                               gaze.yaw * headDamp + swayY,
                               swayZ + 0.09 * this._tilt * headDamp);
      }

      // big glance -> whole-body turn from the hips (feet planted): the part
      // of the gaze direction past BIG_GLANCE_YAW goes to the hips, so the
      // head never twists past its comfortable range. Damped out while a
      // gesture or the walk cycle owns facing.
      const walkW = this.walkActive ? this.walkActive.w : 0;
      let bodyWant = 0;
      if (hips) {
        const dy = Math.abs(gaze.rawYaw);
        if (dy > BIG_GLANCE_YAW) {
          bodyWant = Math.sign(gaze.rawYaw)
                   * Math.min(dy - BIG_GLANCE_YAW, BODY_TURN_LIMIT);
        }
        bodyWant *= (1 - hipsW) * (1 - walkW);
      }
      this._bodyTurn += (bodyWant - this._bodyTurn) * smoothK(dt, 0.5);
      if (hips && Math.abs(this._bodyTurn) > 1e-4) {
        this._offsetBone(hips, 0, this._bodyTurn, 0);
      }

      // the hard guard rail: no layering of gesture + gaze + sway + tilt may
      // leave the believable envelope, relative to rest
      this._boundBone('neck', HEAD_LIMITS);
      this._boundBone('head', HEAD_LIMITS);
      if (hips) this._boundBone('hips', HIP_TURN_LIMITS);
    }
  }

  /** Restore every bound bone to its attach()-time rest quaternion. */
  _resetPose() {
    for (const [bone, node] of this._boneCache) {
      const rest = this._rest.get(bone);
      if (rest) node.quaternion.copy(rest);
    }
  }

  /**
   * Start/stop/keep the walk cycle (walk.js decides WHEN; this drives the
   * limbs from the rig-probed leg geometry). dir +1/-1 walking screen-right/
   * left, 0 = stop and blend back to rest; `speed` m/s comes from the
   * WalkDirector (0.6 m/s x her height x desktop.roam_speed).
   */
  setWalk(dir, speed = 0.6) {
    if (!dir) { if (this.walkActive) this.walkActive.wTarget = 0; return; }
    const legs = this.rig?.legs;
    if (!legs) return;                       // rig without legs: she stays put
    if (!this.walkActive) {
      this.walkActive = { phase: 0, w: 0, wTarget: 1, cfg: legs, cad: cadence(speed, legs) };
    }
    this.walkActive.cad = cadence(speed, legs);
    this.walkActive.wTarget = 1;
  }

  /** Blend the gait in/out and write it onto the bones (update() hook). */
  _walkLayer(dt) {
    const wk = this.walkActive;
    if (!wk) return;
    wk.w += (wk.wTarget - wk.w) * smoothK(dt, 0.12);  // ~0.4 s blend in/out
    if (wk.wTarget === 0 && wk.w <= 0.004) {
      this.walkActive = null;                        // _resetPose owns rest now
      const hips = this._node('hips');
      if (hips && this._restPos) hips.position.y = this._restPos.y;
      return;
    }
    wk.phase = (wk.phase + 2 * Math.PI * wk.cad * dt) % (Math.PI * 2);
    const { bones, bob } = walkPose(wk.phase, wk.cfg);
    for (const bone of WALK_BONES) {
      const node = this._node(bone), rest = this._rest.get(bone);
      if (!node || !rest) continue;
      const rot = bones[bone] || [0, 0, 0];
      this._e1.set(rot[0] * wk.w, rot[1] * wk.w, rot[2] * wk.w);
      this._q1.setFromEuler(this._e1);
      node.quaternion.copy(rest).multiply(this._q1);   // offset on top of rest
    }
    const hips = this._node('hips');
    if (hips && this._restPos) hips.position.y = this._restPos.y + bob * wk.w;
  }

  /** Compose a small local euler offset on top of what the bone holds now. */
  _offsetBone(node, x, y, z) {
    if (Math.abs(x) < 1e-6 && Math.abs(y) < 1e-6 && Math.abs(z) < 1e-6) return;
    this._e1.set(x, y, z);
    this._q1.setFromEuler(this._e1);
    node.quaternion.multiply(this._q1);   // local frame, on top of rest + gesture
  }

  /** Clamp a bone's total offset from rest to `lim` per axis (XYZ euler). */
  _boundBone(bone, lim) {
    const node = this._node(bone);
    if (!node) return;
    const rest = this._rest.get(bone);
    if (!rest) return;
    this._q1.copy(rest).invert().multiply(node.quaternion);
    this._e1.setFromQuaternion(this._q1, 'XYZ');
    const x = clamp(this._e1.x, lim.x[0], lim.x[1]);
    const y = clamp(this._e1.y, lim.y[0], lim.y[1]);
    const z = clamp(this._e1.z, lim.z[0], lim.z[1]);
    if (x === this._e1.x && y === this._e1.y && z === this._e1.z) return;
    this._q1.setFromEuler(this._e1.set(x, y, z));
    node.quaternion.copy(rest).multiply(this._q1);
  }

  _applyPose(pose, w, bones) {
    const T = this.THREE;
    const q = new T.Quaternion(), e = new T.Euler();
    for (const bone of bones || []) {
      const node = this._node(bone);
      if (!node) continue;
      const rest = this._rest.get(bone);
      if (!rest) continue;
      const rot = pose[bone] || [0, 0, 0];
      e.set(rot[0], rot[1], rot[2]);
      q.setFromEuler(e);
      // blend in/out toward the *snapshot* rest (arms down included), not the T-pose zero
      q.slerp(rest, 1 - w);
      node.quaternion.copy(q);
    }
  }

  /**
   * Drive one gesture's IK arms (wave/think): sample the world wrist target,
   * solve shoulder->elbow->wrist with the 2-bone solver, orient the two arm
   * bones by rotating their REST bone directions onto the solved directions
   * (pure geometry — VRM0/VRM1 bone-axis conventions never enter), then
   * slerp from the arms-down rest by the key weight. Returns true if it
   * touched anything. Call AFTER _applyPose (euler shoulders etc. are baked
   * into the world matrices the solver reads).
   */
  _applyArms(armsSpec, t, { loop = false, duration = Infinity, weight = 1 } = {}) {
    if (!armsSpec || !this.rig || !this.vrm || weight < 1e-3) return false;
    const T = this.THREE;
    this.vrm.scene.updateMatrixWorld(true);  // euler shoulders/spine moved joints this frame
    const solvedElbows = {};
    let any = false;
    // right first: think's left wrist cups the solved RIGHT elbow
    for (const side of ['right', 'left']) {
      const track = armsSpec[side];
      const arm = this.rig.arms[side];
      const upNode = this._node(`${side}UpperArm`);
      const loNode = this._node(`${side}LowerArm`);
      if (!track || !arm || !upNode || !loNode) continue;
      const s = sampleArm(side, track, t, this.rig, {
        loop, duration, ctx: { otherElbow: solvedElbows[side === 'right' ? 'left' : 'right'] },
      });
      if (!s || s.w < 1e-3 || !s.target) continue;
      const blend = Math.min(1, s.w * weight);
      const S = upNode.getWorldPosition(this._v1);
      const sol = solveTwoBoneIK(S.toArray(), s.target, arm.l1, arm.l2, s.pole);
      if (!sol) continue;
      solvedElbows[side] = sol.elbow;
      // desired world orientations: minimal-arc from the rest bone direction.
      // A bone's geometry direction is baked into its local frame, so the
      // world-space arc must PRE-multiply the bone's rest WORLD quaternion;
      // only then convert to local with the parent's live world rotation.
      const qU = new T.Quaternion().setFromUnitVectors(
        this._v2.fromArray(arm.restDirUpper), this._v3.fromArray(sol.dirUpper));
      const qL = new T.Quaternion().setFromUnitVectors(
        this._v1.fromArray(arm.restDirLower), this._v2.set(...sol.dirLower));
      const qWorldU = qU.clone().multiply(new T.Quaternion().fromArray(arm.restWorldUpper));
      const qWorldL = qL.clone().multiply(new T.Quaternion().fromArray(arm.restWorldLower));
      const parentQ = upNode.parent
        ? upNode.parent.getWorldQuaternion(new T.Quaternion()) : new T.Quaternion();
      const localU = parentQ.invert().multiply(qWorldU);
      const localL = qWorldU.clone().invert().multiply(qWorldL);
      // safety net: no IK target may fold a limb past a sane range of motion
      const clampToRest = (restQ, qT) => {
        const a = restQ.angleTo(qT);
        return a > MAX_ARM_ANGLE ? restQ.clone().slerp(qT, MAX_ARM_ANGLE / a) : qT;
      };
      const restU = this._rest.get(`${side}UpperArm`), restL = this._rest.get(`${side}LowerArm`);
      upNode.quaternion.copy(restU).slerp(clampToRest(restU, localU), blend);
      loNode.quaternion.copy(restL).slerp(clampToRest(restL, localL), blend);
      any = true;
    }
    return any;
  }

  /** Calibration/QA hook: slap a whole gesture (eulers + IK arms) on right now. */
  previewGesture(name, t) {
    if (!this.vrm) return;
    const d = GESTURES[name];
    if (!d) return;
    this._resetPose();
    this._applyPose(mirrorPose(sampleGesture(name, t), this.vrm1), 1, Object.keys(sampleGesture(name, t)));
    if (d.arms) this._applyArms(d.arms, t, { loop: d.loop, duration: d.duration });
  }

  // ── blink, with the occasional double ──
  _blink(em, dt) {
    if (this._blinkT < 0 && this.t > this._nextBlink) {
      this._blinkT = 0;
      this._doubleBlink = rnd() < 0.3;
    }
    if (this._blinkT >= 0) {
      this._blinkT += dt;
      const v = Math.sin(Math.min(this._blinkT / 0.15, 1) * Math.PI);
      em.setValue('blink', v);
      if (this._blinkT > 0.15) {
        if (this._doubleBlink) { this._blinkT = 0.15 - 0.05; this._doubleBlink = false; }
        else { this._blinkT = -1; this._nextBlink = this.t + rand(2, 6); }
      }
    }
  }

  _target(name, value) {
    const e = this._expr[name] || (this._expr[name] = { current: 0, target: 0 });
    e.target = value;
  }

  _expressions(em, dt) {
    const k = smoothK(dt, 0.3);  // blend emotions in and out over the line
    for (const [name, e] of Object.entries(this._expr)) {
      e.current += (e.target - e.current) * k;
      if (e.current < 0.003 && e.target === 0) e.current = 0;
      try { em.setValue(name, e.current); } catch { /* persona without it */ }
    }
  }

  _vowelShapes(em, dt) {
    const w = this._vowels;
    for (const v of ['aa', 'ih', 'ee', 'oh', 'ou']) {
      const want = w[v] || 0;
      const k = smoothK(dt, want > this._vowel[v] ? 0.07 : 0.16);  // fast attack, softer release
      this._vowel[v] += (want - this._vowel[v]) * k;
      try { em.setValue(v, this._vowel[v]); } catch { /* persona without it */ }
    }
  }

  // ── gaze pipeline ───────────────────────────────────────────
  _resetGaze() {
    this.eyeTarget.position.copy(this.camera.position);
    this.headPivot.position.copy(this.camera.position);
  }

  /**
   * Move the eyes (fast, via vrm.lookAt) and return the SMOOTHED head-turn
   * target {yaw, pitch, rawYaw} in the head's own budget (|yaw| <= 0.35 rad,
   * pitch in [-0.2, 0.25]); update() puts it ALL on the head bone, and hands
   * the part of rawYaw beyond BIG_GLANCE_YAW to a hips-only body turn.
   */
  _gaze(dt, vrma) {
    const T = this.THREE;
    const headPos = this._headPos(this._v1);

    // where would she look at right now, before eye jitter?
    const base = this._v2.copy(this.camera.position);
    if (this.gazeMode === 'free' && this._pointer.active && this.t - this._pointer.seenAt < 3) {
      // ray through the pointer, onto the vertical plane through her head
      // facing the camera
      this._ndc.set((this._pointer.x / innerWidth) * 2 - 1, -(this._pointer.y / innerHeight) * 2 + 1);
      this._ray.setFromCamera(this._ndc, this.camera);
      const normal = new T.Vector3().subVectors(headPos, this.camera.position).normalize();
      this._plane.setFromNormalAndCoplanarPoint(normal, headPos);
      if (this._ray.ray.intersectPlane(this._plane, this._pointerPoint)) base.copy(this._pointerPoint);
    }

    // small eye saccades every 1-3 s (tiny while locked on the camera)
    if (this.t >= this._nextSaccade) {
      const amp = this.gazeMode === 'camera' ? 0.05 : 0.12;
      this._saccade = { yaw: rand(-amp, amp), pitch: rand(-amp * 0.6, amp * 0.6) };
      this._nextSaccade = this.t + rand(0.8, 2.5);
      if (this.gazeMode === 'free' && !this.gesture) this._nextGlance = Math.min(this._nextGlance, this.t + rand(2, 5));
    }
    // wide idle glances every 20-40 s (off to the side or up, then back)
    if (this.gazeMode === 'free' && this.t >= this._nextGlance) {
      this._glance = {
        until: this.t + rand(1.2, 2.2),
        yaw: (rnd() < 0.5 ? -1 : 1) * rand(0.5, 0.95),
        pitch: rand(-0.15, 0.35),
      };
      this._nextGlance = this.t + rand(20, 40);
    }
    let gy = this._saccade.yaw, gp = this._saccade.pitch;
    if (this.t < this._glance.until) {
      const remain = Math.min(this._glance.until - this.t, 0.4) / 0.4;  // ease out at the end
      gy += this._glance.yaw * EASE(remain);
      gp += this._glance.pitch * EASE(remain);
    }
    if (this.t < this._awayUntil) {  // embarrassed: look away and down
      const remain = Math.min(this._awayUntil - this.t, 0.5) / 0.5;
      gy += this._awaySide * 0.5 * EASE(remain);
      gp -= 0.25 * EASE(remain);
    }
    if (this.gesture && this.gesture.name === 'look_around') { gy *= 2.2; gp *= 2.2; }
    if (this.gesture && this.gesture.name === 'think') {
      // the thinker looks up and off to her right (the hand side) while the
      // knuckles rest under the chin
      gy -= 0.3; gp += 0.22;
    }
    if (this._gazeOverride) { gy = this._gazeOverride.yaw; gp = this._gazeOverride.pitch; }

    // rotate the base point around her head by the gaze offsets
    const dir = new T.Vector3().subVectors(base, headPos);
    dir.applyAxisAngle(new T.Vector3(0, 1, 0), gy);
    dir.applyAxisAngle(new T.Vector3(1, 0, 0), gp);
    const gazePoint = new T.Vector3().addVectors(headPos, dir);

    // eyes follow fast (this is the saccade); the smoothed follow state is
    // what the head/neck layers read, so the eyes always move first
    this.eyeTarget.position.lerp(gazePoint, smoothK(dt, 0.06));
    this.headPivot.position.copy(this.eyeTarget.position);
    if (this.vrm.lookAt && this.vrm.lookAt.autoUpdate && !vrma) {
      this.vrm.lookAt.target = this.eyeTarget;
    }

    const hp = new T.Vector3().subVectors(gazePoint, headPos);
    // raw gaze DIRECTION yaw from the head (before the head's own damping);
    // past BIG_GLANCE_YAW the excess becomes a body turn from the hips
    const rawYaw = Math.atan2(hp.x, hp.z);
    const yawWant = clamp(rawYaw * 0.5, -GAZE_FOLLOW.yaw, GAZE_FOLLOW.yaw);
    const pitchWant = clamp(Math.atan2(hp.y, Math.hypot(hp.x, hp.z)) * 0.4,
                            GAZE_FOLLOW.pitch[0], GAZE_FOLLOW.pitch[1]);
    const k = smoothK(dt, 0.45);   // slow catch-up: no jitter, no overshoot
    this._followYaw += (yawWant - this._followYaw) * k;
    this._followPitch += (pitchWant - this._followPitch) * k;
    return { yaw: this._followYaw, pitch: this._followPitch, rawYaw };
  }

  // ── smoke-test hook ──
  __debug() {
    return {
      gesture: this.gesture ? this.gesture.name : null,
      gestureLoop: this.gesture ? !!this.gesture.loop : false,
      usingClip: !!(this.gesture && this.gesture.clip),
      gazeMode: this.gazeMode,
      blinkT: this._blinkT,
      vowel: { ...this._vowel },
      lookAtSet: !!(this.vrm && this.vrm.lookAt && this.vrm.lookAt.target === this.eyeTarget),
      followYaw: this._followYaw,
      followPitch: this._followPitch,
      bodyTurn: this._bodyTurn,
      headQuat: (() => { const n = this._node && this._node('head');
        return n ? [n.quaternion.x, n.quaternion.y, n.quaternion.z, n.quaternion.w] : null; })(),
      // VRMA forensics (docs/SELF_ANIMATION.md M2): live bone values on the
      // clip-owned chain + gesture state (capture harness gates read this).
      clipBones: (() => {
        const g = this.gesture;
        if (!(g && g.clip)) return null;
        const q = (b) => { const n = this._node(b);
          return n ? [+n.quaternion.x.toFixed(3), +n.quaternion.y.toFixed(3),
                     +n.quaternion.z.toFixed(3), +n.quaternion.w.toFixed(3)] : null; };
        return { spine: q('spine'), hips: q('hips'), rUpperArm: q('rightUpperArm'),
                 w: +g.w.toFixed(2), t: g.action ? +g.action.time.toFixed(2) : null,
                 owned: g.clipBones ? g.clipBones.length : 0 };
      })(),
      energy: this._energy,
      walking: this.walkActive ? +this.walkActive.w.toFixed(3) : 0,
    };
  }
}
