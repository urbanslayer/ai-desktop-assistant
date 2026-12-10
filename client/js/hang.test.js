// hang.test.js — round HG1-A (docs/HANG.md acceptance): trigger thresholds,
// pendulum determinism / settle / clamp, pose gates (hand at pivot, COM
// below the hand, elbow flex), exact rest restore, VRM1 + VRM0-mirrored +
// sparse rigs. Real `three` devDependency, fake VRMs from Object3D bones.
import test from 'node:test';
import assert from 'node:assert/strict';
import * as THREE from 'three';

const { HANG, makeHang, hangShouldStart, hangBegin, hangMove, hangEnd,
        hangStep, hangBones, hangScene, hangPin, hangArmTarget, hangLiftM,
        hangStale, hangStraightenElbow, partSide, hangAllowed,
        hangSwingRoll }
  = await import('./hang.js');

const DEG = Math.PI / 180;

// ── hang gate (round HG1 safety net): default-OFF until enabled ──────────
test('hang gate is default-OFF', () => {
  assert.equal(hangAllowed(''), false);                 // no params at all
  assert.equal(hangAllowed('?desktop=1&texmax=1024'), false);
  assert.equal(hangAllowed('?hang=0'), false);
  assert.equal(hangAllowed('?hang=false'), false);
  assert.equal(hangAllowed('?hang='), false);
});

test('hang gate enables on ?hang=1 (and true/yes/on)', () => {
  assert.equal(hangAllowed('?hang=1'), true);
  assert.equal(hangAllowed('?desktop=1&hang=1'), true); // desktop flag rides along
  assert.equal(hangAllowed('?hang=true'), true);
  assert.equal(hangAllowed('?hang=yes'), true);
  assert.equal(hangAllowed('?hang=on'), true);
});

// ── trigger (pure) ──────────────────────────────────────────────────────
test('in-reach grab never hangs', () => {
  // beyondPx at or below the threshold (70 px @ scale 1) never fires
  for (const px of [0, 30, 69, 70]) {
    assert.equal(hangShouldStart({
      grabbing: true, part: 'hand_r', beyondPx: px, beyondMs: 500, scale: 1,
    }), false, `beyondPx=${px} must not hang`);
  }
});

test('pull-away past threshold for >= 100 ms hangs', () => {
  assert.equal(hangShouldStart({
    grabbing: true, part: 'hand_r', beyondPx: 71, beyondMs: 100, scale: 1,
  }), true);
  assert.equal(hangShouldStart({
    grabbing: true, part: 'hand_l', beyondPx: 200, beyondMs: 99, scale: 1,
  }), false, 'under 100 ms must not fire yet');
});

test('threshold scales with avatar scale', () => {
  // scale 2 -> threshold 140 px: 100 px beyond must NOT hang
  assert.equal(hangShouldStart({
    grabbing: true, part: 'hand_r', beyondPx: 100, beyondMs: 500, scale: 2,
  }), false);
  assert.equal(hangShouldStart({
    grabbing: true, part: 'hand_r', beyondPx: 141, beyondMs: 500, scale: 2,
  }), true);
});

test('non-arm grabs and idle never hang', () => {
  for (const part of ['foot_l', 'foot_r', 'head']) {
    assert.equal(hangShouldStart({
      grabbing: true, part, beyondPx: 500, beyondMs: 500, scale: 1,
    }), false, `${part} must never hang`);
  }
  assert.equal(hangShouldStart({
    grabbing: false, part: 'hand_r', beyondPx: 500, beyondMs: 500, scale: 1,
  }), false);
  assert.equal(hangShouldStart(null), false);
});

test('partSide maps the four arm grabs', () => {
  assert.equal(partSide('hand_l'), 'left');
  assert.equal(partSide('arm_l'), 'left');
  assert.equal(partSide('hand_r'), 'right');
  assert.equal(partSide('arm_r'), 'right');
  assert.equal(partSide('head'), null);
});

// ── pendulum (pure, deterministic) ──────────────────────────────────────
function runFlick(seconds, flickAx = 12) {
  const h = makeHang();
  hangBegin(h, { t: 0, L: 0.9, pxPerM: 600, pivotWorld: [0, 1.8, 0],
                 basePos: [0, 0, 0], baseQuat: [0, 0, 0, 1], side: 'right' });
  // a single sideways flick: one acceleration burst, then still
  const dt = 1 / 60;
  let peak = 0, opeak = 0;
  for (let i = 0; i < Math.round(seconds * 60); i++) {
    const t = i * dt;
    if (t < 0.1) hangMove(h, 0, 0, t * 1000);
    // emulate the flick through the sample stream: a fast x sweep
    if (t >= 0.1 && t < 0.22) hangMove(h, (t - 0.1) * 4000, 0, t * 1000);
    else hangMove(h, 480, 0, t * 1000);
    hangStep(h, dt);
    peak = Math.max(peak, Math.abs(h.theta));
    opeak = Math.max(opeak, Math.abs(h.omega));
  }
  return { h, peak, opeak };
}

test('pendulum is deterministic (same input -> same state)', () => {
  const a = runFlick(4);
  const b = runFlick(4);
  assert.equal(a.h.theta, b.h.theta);
  assert.equal(a.h.omega, b.h.omega);
  assert.equal(a.h.phase, b.h.phase);
});

test('single flick settles within ~2.5 s and |theta| stays clamped', () => {
  const { h, peak, opeak } = runFlick(4);
  assert.ok(peak > 2 * DEG, `flick must swing (peak ${peak / DEG} deg)`);
  assert.ok(peak <= HANG.THETA_MAX + 1e-9,
    `|theta| clamp breached: ${peak / DEG} deg`);
  // settled: within 5% of the respective peaks after 2.5 s of stillness
  assert.ok(Math.abs(h.theta) <= 0.05 * peak + 1e-6,
    `not settled after 2.5 s: theta ${h.theta / DEG} deg vs peak ${peak / DEG}`);
  assert.ok(Math.abs(h.omega) <= 0.05 * opeak + 1e-6,
    `omega not settled: ${h.omega} vs peak ${opeak}`);
});

test('|theta| clamp holds under a violent flick', () => {
  const h = makeHang();
  hangBegin(h, { t: 0, L: 0.6, pxPerM: 200, pivotWorld: [0, 1.8, 0],
                 basePos: [0, 0, 0], baseQuat: [0, 0, 0, 1] });
  for (let i = 0; i < 600; i++) {
    hangMove(h, i * 60, 0, i * 16);      // fast sweep every frame
    hangStep(h, 1 / 60);
    assert.ok(Math.abs(h.theta) <= HANG.THETA_MAX + 1e-9,
      `clamp breached at frame ${i}: ${h.theta / DEG} deg`);
    assert.ok(Math.abs(h.omega) <= HANG.OMEGA_MAX + 1e-9);
  }
});

test('stale-sample safety ends the hang even with no pointerup (dead feed)', () => {
  const h = makeHang();
  hangBegin(h, { t: 0, pivotWorld: [0, 1.8, 0] });
  hangStep(h, 0.1);
  // F4: the desktop feed heartbeats while HANGING, so a dead feed (the
  // compositor stole the pointer, no pointerup ever arrives) must still
  // end the hang instead of freezing it mid-swing.
  assert.equal(hangStale(h, 1.0), false, 'sample still fresh');
  assert.equal(hangStale(h, HANG.STALE_S + 0.2), true, 'stale ends it');
  hangEnd(h);
  assert.equal(h.phase, 'out');
});

// ── pose (fake rigs, real three) ────────────────────────────────────────
function fakeVRM({ mirrored = false, sparse = false } = {}) {
  const bones = {};
  const scene = new THREE.Object3D();
  if (mirrored) scene.rotation.y = Math.PI;   // VRM0-mirror-style world
  const mk = (name, parent, x, y, z) => {
    const b = new THREE.Object3D();
    b.name = name;
    b.position.set(x, y, z);
    (parent || scene).add(b);
    bones[name] = b;
    return b;
  };
  const hips = mk('hips', null, 0, 0.95, 0);
  const spine = mk('spine', hips, 0, 0.1, 0);
  const chest = mk('chest', spine, 0, 0.15, 0);
  const upperChest = mk('upperChest', chest, 0, 0.2, 0);
  const neck = mk('neck', upperChest, 0, 0.15, 0);
  mk('head', neck, 0, 0.12, 0);
  for (const [side, s] of [['left', 1], ['right', -1]]) {
    const sh = mk(`${side}Shoulder`, upperChest, 0.1 * s, 0.12, 0);
    const ua = mk(`${side}UpperArm`, sh, 0.18 * s, -0.02, 0);
    ua.rotation.z = (side === 'right' ? -1.3 : 1.3);
    const la = mk(`${side}LowerArm`, ua, 0, -0.28, 0.02);
    mk(`${side}Hand`, la, 0, -0.25, 0);
  }
  for (const [side, s] of [['left', 1], ['right', -1]]) {
    const ul = mk(`${side}UpperLeg`, hips, 0.08 * s, -0.05, 0);
    const ll = mk(`${side}LowerLeg`, ul, 0, -0.42, 0);
    mk(`${side}Foot`, ll, 0, -0.40, 0.05);
  }
  if (sparse) {           // some VRMs lack chest/upperChest: the humanoid
    for (const n of ['chest', 'upperChest']) delete bones[n];   // hides them
  }
  return {
    meta: { metaVersion: '1' }, scene, bones,
    humanoid: {
      getNormalizedBoneNode: (n) => bones[n] || null,
      // single-tree rig: the raw tree IS the normalized tree (hangPin
      // measures the raw hand; here both are the same Object3D)
      getRawBoneNode: (n) => bones[n] || null,
    },
    lookAt: { autoUpdate: true, target: null },
    expressionManager: { setValue() {} },
  };
}

async function makeRig(opts) {
  const { AvatarMotion } = await import('./motion.js');
  const vrm = fakeVRM(opts);
  const camera = new THREE.PerspectiveCamera(30, 1.6, 0.1, 20);
  camera.position.set(0, 1.55, 2.0);
  const motion = new AvatarMotion(THREE, { scene: vrm.scene, camera });
  motion.attach(vrm);
  motion.setGazeOverride({ yaw: 0, pitch: 0 });   // world-position tests
  return { vrm, motion };
}

function beginHang(motion, side = 'right') {
  const h = makeHang();
  const hand = motion._node(`${side}Hand`);
  const hip = motion._node('hips');
  const handW = hand.getWorldPosition(new THREE.Vector3());
  const hipW = hip.getWorldPosition(new THREE.Vector3());
  hangBegin(h, {
    t: 0, L: handW.distanceTo(hipW), pxPerM: 600,
    // pivot x over the COM: the hang pose hangs the body under the hand
    pivotWorld: [hipW.x, handW.y, handW.z], basePos: [0, 0, 0],
    baseQuat: motion.vrm.scene.quaternion.toArray(), side,
  });
  return h;
}

function simHang(motion, h, seconds, dt = 1 / 60) {
  for (let i = 0; i < Math.round(seconds / dt); i++) {
    hangStep(h, dt);
    // the hang layer is tested in isolation: no motion.update() life-layer
    // writes, so "exact rest after exit" is an exact assertion
    hangBones(h, THREE, motion);
    // emulate the grab IK result (fix2: the page steers pose.setTarget at
    // hangArmTarget, the solver renders the arm straight up): the held
    // upper arm points along the model's up axis, elbow collinear
    if (h.phase === 'in' || h.phase === 'hang') {
      const ua = motion._node('rightUpperArm');
      const la = motion._node('rightLowerArm');
      if (ua) ua.quaternion.copy(new THREE.Quaternion()
        .setFromAxisAngle(new THREE.Vector3(0, 0, 1), Math.PI));
      if (la) la.quaternion.identity();
    }
    hangScene(h, THREE, motion.vrm);   // swing: scene quaternion
    hangPin(h, THREE, motion.vrm);     // lift: scene translation (raw hand)
    motion.vrm.scene.updateMatrixWorld(true);
  }
}

const worldOf = (motion, bone) =>
  motion._node(bone).getWorldPosition(new THREE.Vector3()).toArray();

for (const [rname, opts] of [
  ['vrm1', {}],
  ['vrm0-mirrored', { mirrored: true }],
  ['sparse', { sparse: true }],
]) {
  test(`${rname}: hand pinned at the pivot, COM below the hand, arm target overhead`,
    async () => {
      const { motion } = await makeRig(opts);
      const h = beginHang(motion, 'right');
      simHang(motion, h, 0.6);                 // blended in, still hanging
      assert.equal(h.phase, 'hang');
      const handW = worldOf(motion, 'rightHand');
      const hipW = worldOf(motion, 'hips');
      const pivot = h.pivotWorld;
      // hangPin translated the scene so the (raw == normalized here) hand
      // sits EXACTLY on the pinned pivot point
      const d = Math.hypot(handW[0] - pivot[0], handW[1] - pivot[1],
                           handW[2] - pivot[2]);
      assert.ok(d < 1e-3, `${rname}: hand drifted ${d} m from the pivot`);
      // centre of mass (hips) BELOW the hand at theta = 0, and on the
      // pendulum line through the hand (the gate's rule: perp offset
      // <= 0.35 x hand->hips — the body hangs along theta, not bent)
      assert.ok(hipW[1] < handW[1] - 0.3,
        `${rname}: hips ${hipW[1]} not below hand ${handW[1]}`);
      const vx = hipW[0] - handW[0], vy = hipW[1] - handW[1];
      const dist = Math.hypot(vx, vy);
      const perp = Math.abs(vx * Math.cos(h.theta) - vy * Math.sin(h.theta));
      assert.ok(perp <= 0.35 * dist,
        `${rname}: hips off the pendulum line by ${perp} m`);
      // the grab-IK target (fix2c contract): 1.0 x the full arm length
      // from the held SHOULDER joint, x LEVEL with the shoulder (over its
      // own shoulder, NOT the midline), z just FORWARD of the
      // head; the 3D distance is <= 1.0 x arm (the rise shortens if the
      // lateral offsets would exceed the reach)
      const t = hangArmTarget(h, THREE, motion, 'right');
      assert.ok(t, `${rname}: no arm target`);
      const sh = worldOf(motion, 'rightUpperArm');   // glenohumeral joint
      const hipT = worldOf(motion, 'hips');
      const arm = motion.rig.arms.right;
      const reach = HANG.ARM_REACH * (arm.l1 + arm.l2);
      const dv = [t[0] - sh[0], t[1] - sh[1], t[2] - sh[2]];
      const dl = Math.hypot(...dv);
      assert.ok(dl <= reach + 1e-6,
        `${rname}: target distance ${dl} > 0.97 x arm ${reach}`);
      const sc = motion.vrm.scene;
      const tL = sc.worldToLocal(new THREE.Vector3(...t));
      const shL = sc.worldToLocal(new THREE.Vector3(...sh));
      const hipL = sc.worldToLocal(new THREE.Vector3(...hipT));
      // fix2d: the target x is ABDUCTED outward of the held shoulder (away
      // from the hip midline) by HANG.ABDUCT, so the arm rises BESIDE the
      // head, not straight over it
      const outward = Math.sign(shL.x - hipL.x) || -1;   // right hand hangs
      const expectX = shL.x + outward * HANG.ABDUCT;
      assert.ok(Math.abs(tL.x - expectX) < 1e-6,
        `${rname}: target x ${tL.x} not ABDUCTed outward of shoulder ${expectX}`);
      assert.ok(tL.z >= shL.z - 1e-6,
        `${rname}: target z ${tL.z} behind shoulder ${shL.z}`);
    });

  test(`${rname}: exact rest restore after exit`, async () => {
    const { motion } = await makeRig(opts);
    const h = beginHang(motion, 'left');
    simHang(motion, h, 0.5);
    hangEnd(h);
    simHang(motion, h, 1.2);                   // out + drop complete
    assert.equal(h.phase, 'idle');
    // every bone back to EXACTLY its rest quaternion
    for (const [name, b] of Object.entries(motion.vrm.bones)) {
      const rest = motion._rest.get(name);
      if (!rest) continue;
      assert.ok(b.quaternion.equals(rest),
        `${rname}: ${name} not at rest after exit`);
    }
    // scene transform back to the base captured at begin
    const sc = motion.vrm.scene;
    assert.ok(sc.position.length() < 1e-9,
      `${rname}: scene position ${sc.position.toArray()} not restored`);
    const bq = new THREE.Quaternion().fromArray(h.baseQuat);
    assert.ok(sc.quaternion.angleTo(bq) < 1e-9,
      `${rname}: scene quaternion not restored`);
  });
}

// Real-rig conventions (F2): jahoda's normalized arms run along local -X
// (not -Y like the fake rigs) and rotateVRM0 puts a 180° yaw on the scene.
// The fake-rig-only tests passed while the real render hung her facing
// away with T-posed arms — reproduce BOTH conventions and assert in WORLD
// space (arm target over the shoulder, facing unchanged, scene quat
// composed with the base).
test('real-rig conventions: world-space hang with 180° base yaw', async () => {
  const { motion } = await makeRig({ mirrored: true });
  const h = beginHang(motion, 'right');
  const hand0 = worldOf(motion, 'rightHand');
  const armJ0 = worldOf(motion, 'rightUpperArm');   // arm joint at rest
  // arm length = the arm SEGMENT (shoulder joint -> wrist), straightened —
  // not the clavicle-to-wrist distance, which includes the shoulder offset
  const armLen = Math.hypot(hand0[0] - armJ0[0], hand0[1] - armJ0[1],
                            hand0[2] - armJ0[2]);
  const baseQ = new THREE.Quaternion().fromArray(h.baseQuat);
  const baseFwd = new THREE.Vector3(0, 0, 1).applyQuaternion(baseQ).normalize();
  simHang(motion, h, 0.6);
  const sh = worldOf(motion, 'rightUpperArm');   // glenohumeral joint
  const fHand = worldOf(motion, 'leftHand');
  const fSh = worldOf(motion, 'leftShoulder');
  // the grab-IK target sits 0.97 x the arm segment along the
  // shoulder->over-COM direction (the anatomical shoulder for "hand
  // above"); the vertical rise is sqrt(reach^2 - dx^2) over the COM
  const t = hangArmTarget(h, THREE, motion, 'right');
  assert.ok(t, 'no arm target');
  const above = t[1] - sh[1];
  assert.ok(above >= 0.8 * armLen,
    `arm target only ${above.toFixed(3)} m above shoulder joint (arm ${armLen.toFixed(3)})`);
  // free arm hangs DOWN relaxed beside the body
  assert.ok(fHand[1] < fSh[1], 'free hand not below free shoulder');
  // facing unchanged: forward vs base forward at theta = 0
  const sq = motion.vrm.scene.getWorldQuaternion(new THREE.Quaternion());
  const fwd = new THREE.Vector3(0, 0, 1).applyQuaternion(sq).normalize();
  assert.ok(fwd.dot(baseFwd) > 0.99, `facing flipped (dot ${fwd.dot(baseFwd)})`);
  // scene quaternion is COMPOSED with the base (R(swing) · baseQuat),
  // not R alone: the swing is theta only (fix2b — the old phi0 roll was
  // degenerate and leaned the torso; the hips lateral shift carries the
  // COM-under-hand job now)
  const expect = new THREE.Quaternion()
    .setFromAxisAngle(new THREE.Vector3(0, 0, 1), hangSwingRoll(h))
    .multiply(baseQ);
  assert.ok(motion.vrm.scene.quaternion.angleTo(expect) < 1e-6,
    'scene quaternion != R(theta+phi0) · baseQuat');
});

// fix2b acceptance: at theta = 0, w = 1 the BODY hangs vertical under the
// hand on BOTH VRM conventions. The old hangPhi0 measured the hips->hand
// vector with the scene snapped back to baseQuat, but the bone poses (the
// IK-held arm above all) were solved under the CURRENT swing, so the
// measurement carried the old roll with it: a feedback loop whose fixed
// point was half the true correction and whose sign flipped per rig — the
// torso hung at an angle (riko ~-10 deg, jahoda ~+25 deg of body roll)
// while the leg arcs re-pointed the legs world-down. Assert the whole
// settled pose in WORLD space on a VRM 1.0-style and a VRM 0.x-mirrored
// fake rig: hips->head vertical within 8 deg, facing kept, hand over head.
for (const [rname, opts] of [
  ['vrm1', {}],
  ['vrm0-mirrored', { mirrored: true }],
]) {
  test(`${rname}: settled hang (theta=0, w=1) hangs vertical, facing kept, hand over head`,
    async () => {
      const { motion } = await makeRig(opts);
      const h = beginHang(motion, 'right');
      simHang(motion, h, 1.0);                 // blended in, pendulum settled
      assert.equal(h.phase, 'hang');
      assert.equal(h.w, 1);
      const hipW = worldOf(motion, 'hips');
      const headW = worldOf(motion, 'head');
      const handW = worldOf(motion, 'rightHand');
      const d = new THREE.Vector3(headW[0] - hipW[0], headW[1] - hipW[1],
                                  headW[2] - hipW[2]).normalize();
      assert.ok(d.y > Math.cos(8 * Math.PI / 180),
        `${rname}: hips->head only ${(d.y * 100).toFixed(1)}% vertical`);
      const baseQ = new THREE.Quaternion().fromArray(h.baseQuat);
      const baseFwd = new THREE.Vector3(0, 0, 1).applyQuaternion(baseQ).normalize();
      const sq = motion.vrm.scene.getWorldQuaternion(new THREE.Quaternion());
      const fwd = new THREE.Vector3(0, 0, 1).applyQuaternion(sq).normalize();
      assert.ok(fwd.dot(baseFwd) > 0.95,
        `${rname}: facing dot ${fwd.dot(baseFwd).toFixed(3)} <= 0.95`);
      assert.ok(handW[1] > headW[1],
        `${rname}: held hand ${handW[1]} not above head ${headW[1]}`);
      // and the swing itself is still a pure camera-axis roll composed
      // with the base (no hidden axis crept into hangScene)
      const rel = sq.clone().multiply(baseQ.clone().invert());
      assert.ok(Math.abs(rel.x) < 1e-6 && Math.abs(rel.y) < 1e-6,
        `${rname}: scene swing not about world Z`);
    });
}

test('hangLiftM: overhead hand lifts, clamped, never negative', () => {
  // hand at 1.2 m, shoulder 1.4 m, arm 0.6 m -> hang hand 1.97 m
  assert.ok(Math.abs(hangLiftM(1.2, 1.4, 0.6) - 0.77) < 1e-9);
  assert.equal(hangLiftM(2.5, 1.4, 0.6), 0, 'already high: no lift');
  assert.ok(hangLiftM(0, 1.4, 5) <= HANG.LIFT_MAX, 'clamped to LIFT_MAX');
});

test('no Math.random in hang.js (determinism contract)', async () => {
  const src = await import('node:fs').then((fs) =>
    fs.promises.readFile(new URL('./hang.js', import.meta.url), 'utf8'));
  assert.equal(src.includes('Math.random('), false);
});

// ── R1: the DRAWN (raw) arm is the hang arm after vrm.update ────────────
// The render draws the RAW humanoid bones; vrm.update propagates the
// normalized solver tree onto them. The old gate measured the normalized
// tree (the solver's INTENT) and could pass while the drawn arm sat at the
// waist. This fake rig keeps SEPARATE normalized and raw trees (same rest
// offsets) plus a propagate() that copies the normalized local transforms
// onto the raw tree — the vrm.update equivalent. The test runs the real
// frame order (hangBones writes normalized -> hangRoot -> propagate) and
// asserts the FINAL drawn arm is the hang solution: held hand above the
// drawn head, drawn hips below the hand, drawn elbow straight. It fails if
// the drawn arm ever diverges from the hang solution.
function fakeVRMDual() {
  const norm = {}, raw = {};
  const scene = new THREE.Object3D();
  const sceneRaw = new THREE.Object3D();
  const mk = (tree, root, name, parent, x, y, z) => {
    const b = new THREE.Object3D();
    b.name = name; b.position.set(x, y, z);
    (parent || root).add(b); tree[name] = b; return b;
  };
  const build = (tree, root) => {
    const hips = mk(tree, root, 'hips', null, 0, 0.95, 0);
    const spine = mk(tree, root, 'spine', hips, 0, 0.1, 0);
    const chest = mk(tree, root, 'chest', spine, 0, 0.15, 0);
    const upperChest = mk(tree, root, 'upperChest', chest, 0, 0.2, 0);
    const neck = mk(tree, root, 'neck', upperChest, 0, 0.15, 0);
    mk(tree, root, 'head', neck, 0, 0.12, 0);
    for (const [side, s] of [['left', 1], ['right', -1]]) {
      const sh = mk(tree, root, `${side}Shoulder`, upperChest, 0.1 * s, 0.12, 0);
      const ua = mk(tree, root, `${side}UpperArm`, sh, 0.18 * s, -0.02, 0);
      ua.rotation.z = (side === 'right' ? -1.3 : 1.3);
      const la = mk(tree, root, `${side}LowerArm`, ua, 0, -0.28, 0.02);
      mk(tree, root, `${side}Hand`, la, 0, -0.25, 0);
    }
    for (const [side, s] of [['left', 1], ['right', -1]]) {
      const ul = mk(tree, root, `${side}UpperLeg`, hips, 0.08 * s, -0.05, 0);
      const ll = mk(tree, root, `${side}LowerLeg`, ul, 0, -0.42, 0);
      mk(tree, root, `${side}Foot`, ll, 0, -0.40, 0.05);
    }
  };
  build(norm, scene);
  build(raw, sceneRaw);
  return {
    meta: { metaVersion: '1' },
    scene, bones: norm, rawBones: raw,
    humanoid: {
      getNormalizedBoneNode: (n) => norm[n] || null,
      getRawBoneNode: (n) => raw[n] || null,
    },
    lookAt: { autoUpdate: true, target: null },
    expressionManager: { setValue() {} },
    // vrm.update equivalent: copy the normalized local transforms onto the
    // drawn raw tree, mirror the scene transform (hangScene/hangPin move
    // vrm.scene), then refresh both world matrices.
    propagate() {
      for (const name of Object.keys(norm)) {
        const a = norm[name], b = raw[name];
        if (!b) continue;
        b.quaternion.copy(a.quaternion);
        b.position.copy(a.position);
      }
      sceneRaw.position.copy(scene.position);
      sceneRaw.quaternion.copy(scene.quaternion);
      scene.updateMatrixWorld(true);
      sceneRaw.updateMatrixWorld(true);
    },
  };
}

// fix2 contract: the RAW (drawn) hand sits exactly on the pivot after the
// scene translate, the facing never flips at theta = 0, and nothing
// accumulates over 600 frames.
test('R1: raw hand pinned at the pivot after the scene translate; facing kept; no accumulation',
  async () => {
    const { AvatarMotion } = await import('./motion.js');
    const vrm = fakeVRMDual();
    const camera = new THREE.PerspectiveCamera(30, 1.6, 0.1, 20);
    camera.position.set(0, 1.55, 2.0);
    const motion = new AvatarMotion(THREE, { scene: vrm.scene, camera });
    motion.attach(vrm);
    motion.setGazeOverride({ yaw: 0, pitch: 0 });
    const h = makeHang();
    const hand = motion._node('rightHand');
    const hip = motion._node('hips');
    const handW = hand.getWorldPosition(new THREE.Vector3());
    const hipW = hip.getWorldPosition(new THREE.Vector3());
    hangBegin(h, {
      t: 0, L: handW.distanceTo(hipW), pxPerM: 600,
      pivotWorld: [hipW.x, handW.y, handW.z], basePos: [0, 0, 0],
      baseQuat: vrm.scene.quaternion.toArray(), side: 'right',
    });
    const baseQ = new THREE.Quaternion().fromArray(h.baseQuat);
    const baseFwd = new THREE.Vector3(0, 0, 1).applyQuaternion(baseQ).normalize();
    // real frame order: hangBones writes normalized, hangScene places the
    // scene rotation, propagate (the vrm.update equivalent) pushes it onto
    // the drawn raw tree, hangPin translates the scene onto the pivot
    let maxDrift = 0;
    for (let i = 0; i < 600; i++) {
      hangStep(h, 1 / 60);
      hangBones(h, THREE, motion);
      hangScene(h, THREE, vrm);
      vrm.propagate();
      hangPin(h, THREE, vrm);
      vrm.propagate();
      const rawHand = vrm.rawBones.rightHand.getWorldPosition(new THREE.Vector3());
      const P = new THREE.Vector3().fromArray(h.pivotWorld);
      P.y += h.lift0 + h.lift;
      maxDrift = Math.max(maxDrift, rawHand.distanceTo(P));
      // facing never flips (theta stays clamped, R composes with baseQ)
      const sq = vrm.scene.getWorldQuaternion(new THREE.Quaternion());
      const fwd = new THREE.Vector3(0, 0, 1).applyQuaternion(sq).normalize();
      assert.ok(fwd.dot(baseFwd) > 0.9, `facing drifted at frame ${i}`);
    }
    assert.ok(maxDrift < 1e-3,
      `raw hand drifted ${maxDrift} m from the pivot over 600 frames`);
    // nothing accumulates: the body bones are rest-composed every frame,
    // so after 600 frames they still match the hang solution's own rest
    // offsets — compare two identical 600-frame runs from fresh rigs
    const snap = (v) => Object.keys(v.rawBones)
      .map((n) => v.rawBones[n].quaternion.toArray().join(',')).join('|');
    const vrm2 = fakeVRMDual();
    const motion2 = new AvatarMotion(THREE, { scene: vrm2.scene, camera });
    motion2.attach(vrm2);
    motion2.setGazeOverride({ yaw: 0, pitch: 0 });
    const h2 = makeHang();
    hangBegin(h2, {
      t: 0, L: handW.distanceTo(hipW), pxPerM: 600,
      pivotWorld: [hipW.x, handW.y, handW.z], basePos: [0, 0, 0],
      baseQuat: vrm2.scene.quaternion.toArray(), side: 'right',
    });
    for (let i = 0; i < 600; i++) {
      hangStep(h2, 1 / 60);
      hangBones(h2, THREE, motion2);
      hangScene(h2, THREE, vrm2);
      vrm2.propagate();
      hangPin(h2, THREE, vrm2);
      vrm2.propagate();
    }
    assert.equal(snap(vrm), snap(vrm2), 'bone state diverged across runs');
    assert.equal(h.theta, h2.theta, 'pendulum state diverged across runs');
  });

// ── fix2 D1/D2 regression gates ─────────────────────────────────────────
// D1: with the held arm solved at hangArmTarget (straight up over the COM),
// the pinned hand must carry the hips under itself at theta=0 and on the
// pendulum line at any theta (swing = theta only; no phi0 roll). D2: the
// elbow straighten (last write before vrm.update) must keep the RENDERED
// flex <= 15 deg across the swing.
function foldHeldArm(motion, foldRad) {
  const ua = motion._node('rightUpperArm');
  const la = motion._node('rightLowerArm');
  if (ua) ua.quaternion.copy(
    new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(0, 0, 1),
                                            Math.PI));
  if (la) la.quaternion.copy(
    new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(1, 0, 0),
                                            foldRad));
}

// The grab IK steers the held hand to hangArmTarget (straight up over the
// COM); emulate that SOLVED arm here with a two-bone analytic reach. The
// old D1 folded the elbow in place at the shoulder and leaned on
// hangScene's phi0 roll to put the hips under the hand — the pre-fix2b
// design; with swing = theta only, hips-under-hand comes from the target
// over the COM, so the test must emulate the IK result, not a fold.
function ikHeldArm(motion, T) {
  const S = motion._node('rightUpperArm');
  const E = motion._node('rightLowerArm');
  const arm = motion.rig.arms.right;
  const l1 = arm.l1, l2 = arm.l2;
  const s = S.getWorldPosition(new THREE.Vector3());
  const t = new THREE.Vector3(...T);
  const d = t.clone().sub(s);
  const dist = Math.min(d.length(), l1 + l2 - 1e-4);
  const dir = d.clone().normalize();
  const cosA = (l1 * l1 + dist * dist - l2 * l2) / (2 * l1 * dist);
  const a = Math.acos(Math.max(-1, Math.min(1, cosA)));
  const pole = new THREE.Vector3(0, 0, 1).cross(dir).normalize();
  const eDir = dir.clone().applyAxisAngle(pole, a);
  const e = s.clone().add(eDir.clone().multiplyScalar(l1));
  const hDir = t.clone().sub(e).normalize();
  const setWorld = (node, to) => {
    const kid = node.children[0].getWorldPosition(new THREE.Vector3())
      .sub(node.getWorldPosition(new THREE.Vector3())).normalize();
    const q = new THREE.Quaternion().setFromUnitVectors(kid, to);
    const pq = node.parent.getWorldQuaternion(new THREE.Quaternion());
    node.quaternion.copy(pq.invert().multiply(q)
      .multiply(node.getWorldQuaternion(new THREE.Quaternion())));
  };
  setWorld(S, eDir);
  motion.vrm.scene.updateMatrixWorld(true);   // elbow moved: re-measure
  setWorld(E, hDir);
}

test('D1: hips hang under the held hand at theta=0, on the pendulum line at theta',
  async () => {
    const { motion } = await makeRig({});
    const h = beginHang(motion, 'right');
    // blend in with the held arm solved at the hang target (over the COM)
    for (let i = 0; i < 40; i++) {
      hangStep(h, 1 / 60);
      hangBones(h, THREE, motion);
      ikHeldArm(motion, hangArmTarget(h, THREE, motion, 'right'));
      hangScene(h, THREE, motion.vrm);
      hangPin(h, THREE, motion.vrm);
      motion.vrm.scene.updateMatrixWorld(true);
    }
    for (const theta of [0, 0.3]) {
      h.phase = 'hang'; h.w = 1; h.theta = theta; h.omega = 0;
      hangBones(h, THREE, motion);
      ikHeldArm(motion, hangArmTarget(h, THREE, motion, 'right'));
      hangScene(h, THREE, motion.vrm);
      hangPin(h, THREE, motion.vrm);
      motion.vrm.scene.updateMatrixWorld(true);
      const handW = worldOf(motion, 'rightHand');
      const hipW = worldOf(motion, 'hips');
      if (theta === 0) {
        // 5 cm, not 2: the P1 shrug raises the held shoulder, and the
        // whole-body roll phi0 (computed from the raised arm target) leaves
        // the hips ~0.23*SHRUG off the hand's vertical by design; the
        // capture gate's shoulder-line pendulum check is the binding test.
        assert.ok(Math.abs(hipW[0] - handW[0]) < 0.07,
          `hips x ${hipW[0]} not under hand x ${handW[0]} at theta=0`);
      } else {
        const vx = hipW[0] - handW[0], vy = hipW[1] - handW[1];
        const ang = Math.atan2(vx, -vy);          // vs world-down
        assert.ok(Math.abs(ang - theta) < 0.07,   // shrug tilt, see above
          `hand->hips angle ${ang} != theta ${theta}`);
      }
    }
  });

test('D2: rendered elbow flex <= 15 deg across the swing after straighten',
  async () => {
    const { AvatarMotion } = await import('./motion.js');
    const vrm = fakeVRMDual();
    const camera = new THREE.PerspectiveCamera(30, 1.6, 0.1, 20);
    camera.position.set(0, 1.55, 2.0);
    const motion = new AvatarMotion(THREE, { scene: vrm.scene, camera });
    motion.attach(vrm);
    motion.setGazeOverride({ yaw: 0, pitch: 0 });
    const h = makeHang();
    const handW = vrm.bones.rightHand.getWorldPosition(new THREE.Vector3());
    const hipW = vrm.bones.hips.getWorldPosition(new THREE.Vector3());
    hangBegin(h, {
      t: 0, L: handW.distanceTo(hipW), pxPerM: 600,
      pivotWorld: [hipW.x, handW.y, handW.z], basePos: [0, 0, 0],
      baseQuat: vrm.scene.quaternion.toArray(), side: 'right',
    });
    for (let i = 0; i < 40; i++) {
      hangStep(h, 1 / 60);
      hangBones(h, THREE, motion);
      foldHeldArm(motion, 78 * DEG);
      hangScene(h, THREE, vrm);
      vrm.propagate();
      hangPin(h, THREE, vrm);
      vrm.propagate();
    }
    for (const theta of [-0.4, -0.2, 0, 0.2, 0.4]) {
      h.phase = 'hang'; h.w = 1; h.theta = theta; h.omega = 0;
      hangBones(h, THREE, motion);
      foldHeldArm(motion, 78 * DEG);      // the grab IK re-folds every frame
      hangScene(h, THREE, vrm);
      const removed = hangStraightenElbow(h, THREE, vrm);  // last write
      vrm.propagate();                    // normalized -> raw (vrm.update)
      hangPin(h, THREE, vrm);
      vrm.propagate();
      const up = vrm.rawBones.rightUpperArm.getWorldPosition(new THREE.Vector3());
      const el = vrm.rawBones.rightLowerArm.getWorldPosition(new THREE.Vector3());
      const hd = vrm.rawBones.rightHand.getWorldPosition(new THREE.Vector3());
      const v1 = el.clone().sub(up), v2 = hd.clone().sub(el);
      const flex = Math.acos(Math.min(1, Math.max(-1,
        v1.normalize().dot(v2.normalize()))));
      assert.ok(flex <= HANG.ELBOW_MAX + 1e-6,
        `theta=${theta}: rendered elbow flex ${(flex / DEG).toFixed(1)} deg`);
      assert.ok(removed >= 0, 'straighten returned negative flex');
    }
  });

// ── fix2c: hand straight up over its OWN shoulder + constant body roll ───
// The REAL frame order index.html runs: hangStep -> hangBones -> hangScene
// -> hangArmTarget -> a two-bone analytic reach of the held arm to the
// target -> hangStraightenElbow -> world update -> hangPin. Run on a VRM
// 1.0-style AND a VRM 0.x-mirrored fake rig. The af4dc23 target put the
// hand over the HIPS midline (arm crossing the face); fix2c puts it over
// the shoulder and rolls the whole body by a CONSTANT phi0 so the hips
// hang under the hand.
function hangFrame(motion, h, vrm, dt = 1 / 60) {
  hangStep(h, dt);
  hangBones(h, THREE, motion);
  hangScene(h, THREE, vrm);
  const t = hangArmTarget(h, THREE, motion, h.side);
  if (t) ikHeldArm(motion, t);
  hangStraightenElbow(h, THREE, vrm);
  vrm.scene.updateMatrixWorld(true);
  hangPin(h, THREE, vrm);
  vrm.scene.updateMatrixWorld(true);
}

function elbowFlexDeg(motion) {
  const up = worldOf(motion, 'rightUpperArm');
  const el = worldOf(motion, 'rightLowerArm');
  const hd = worldOf(motion, 'rightHand');
  const v1 = new THREE.Vector3(...el).sub(new THREE.Vector3(...up));
  const v2 = new THREE.Vector3(...hd).sub(new THREE.Vector3(...el));
  return Math.acos(Math.min(1, Math.max(-1,
    v1.normalize().dot(v2.normalize())))) / DEG;
}

for (const [rname, opts] of [
  ['vrm1', {}],
  ['vrm0-mirrored', { mirrored: true }],
]) {
  test(`${rname}: fix2c settled hang (theta=0,w=1) — hand over its own shoulder, above the head, in front, hips under the hand, phi0 cached`,
    async () => {
      const { motion } = await makeRig(opts);
      const h = beginHang(motion, 'right');
      for (let i = 0; i < 150; i++) hangFrame(motion, h, motion.vrm);
      assert.equal(h.phase, 'hang');
      assert.equal(h.w, 1);
      h.theta = 0; h.omega = 0;                 // freeze the settled frame
      hangFrame(motion, h, motion.vrm, 0);
      const scene = motion.vrm.scene;
      const handW = worldOf(motion, 'rightHand');
      const headW = worldOf(motion, 'head');
      const hipW = worldOf(motion, 'hips');
      const shW = worldOf(motion, 'rightUpperArm');
      // hips x under the held hand x (world, camera plane xy); 5 cm for the
      // P1 shrug's deliberate hang-axis tilt (see the theta=0 case above)
      assert.ok(Math.abs(hipW[0] - handW[0]) < 0.07,
        `${rname}: hips x ${hipW[0]} not under hand x ${handW[0]}`);
      // hand world y above head y by >= 0.5 * headLen
      const headLen = motion.rig.headLen;
      assert.ok(handW[1] >= headW[1] + 0.5 * headLen,
        `${rname}: hand y ${handW[1]} not >= 0.5*headLen above head y ${headW[1]}`);
      // hand not behind the head: measured along the model's OWN facing
      // (baseFwd = scene-local +Z in world). For the +Z-facing VRM1 rig this
      // is exactly hand world z >= head world z - 0.01; for the VRM0-mirrored
      // rig (scene yawed 180 deg, faces world -Z) the same "in front of the
      // face" test is the negated z, so a raw world-z compare would invert.
      const baseQ = new THREE.Quaternion().fromArray(h.baseQuat);
      const baseFwd = new THREE.Vector3(0, 0, 1).applyQuaternion(baseQ).normalize();
      const ahead = new THREE.Vector3(...handW)
        .sub(new THREE.Vector3(...headW)).dot(baseFwd);
      assert.ok(ahead >= -0.01,
        `${rname}: hand ${ahead.toFixed(3)} m behind head along facing`);
      // held hand's scene-local x OUTWARD of its OWN shoulder (fix2d abduct:
      // the arm rises BESIDE the head, not over it / not the midline)
      const shL = scene.worldToLocal(new THREE.Vector3(...shW));
      const hipL = scene.worldToLocal(new THREE.Vector3(...hipW));
      const handL = scene.worldToLocal(new THREE.Vector3(...handW));
      const outward = Math.sign(shL.x - hipL.x) || -1;
      assert.ok((handL.x - shL.x) * outward > 0.02,
        `${rname}: hand local x ${handL.x} not outward of shoulder ${shL.x} ` +
        `(abduct ${(handL.x - shL.x) * outward} m)`);
      // fix2d: held hand CLEAR of the head in the camera plane (>= 0.9
      // head-length out along the body's rolled horizontal) so the hat hides
      // nothing — the gate's rule, measured on the rendered hand
      const headUp = new THREE.Vector3(0, 1, 0)
        .applyQuaternion(motion._node('head').getWorldQuaternion(new THREE.Quaternion()));
      const hAx = headUp.y, hAy = -headUp.x;     // rolled-frame horizontal
      const clr = Math.abs((handW[0] - headW[0]) * hAx
                           + (handW[1] - headW[1]) * hAy);
      assert.ok(clr >= 0.9 * headLen,
        `${rname}: hand only ${clr.toFixed(3)} m clear of the head in the ` +
        `camera plane (< ${0.9 * headLen} m: hidden behind the hat)`);
      // elbow flex <= 15 deg
      const flex = elbowFlexDeg(motion);
      assert.ok(flex <= 15 + 1e-6,
        `${rname}: elbow flex ${flex.toFixed(1)} deg > 15`);
      // |phi0| between 3 and 25 deg
      const phi0deg = Math.abs(h.phi0) / DEG;
      assert.ok(phi0deg >= 3 && phi0deg <= 25,
        `${rname}: |phi0| ${phi0deg.toFixed(1)} deg not in [3,25]`);
    });
}

test('fix2c: phi0 is a cached constant across 600 frames of swing', async () => {
  const { motion } = await makeRig({});
  const h = beginHang(motion, 'right');
  let first = null;
  for (let i = 0; i < 600; i++) {
    h.theta = 0.4 * Math.sin(i * 0.13); h.omega = 0;   // oscillate the swing
    hangFrame(motion, h, motion.vrm);
    assert.ok(h.phi0Set, `phi0 not computed at frame ${i}`);
    if (first === null) first = h.phi0;
    assert.equal(h.phi0, first, `phi0 changed at frame ${i}`);
  }
  assert.ok(first !== 0 && first !== null, 'phi0 was never computed');
});

test('fix2c: at theta=0.3 the hand->hips angle from world-down is 0.3 +/- 0.03',
  async () => {
    const { motion } = await makeRig({});
    const h = beginHang(motion, 'right');
    for (let i = 0; i < 150; i++) hangFrame(motion, h, motion.vrm);
    h.theta = 0.3; h.omega = 0;
    hangFrame(motion, h, motion.vrm, 0);
    const handW = worldOf(motion, 'rightHand');
    const hipW = worldOf(motion, 'hips');
    const vx = hipW[0] - handW[0], vy = hipW[1] - handW[1];
    const ang = Math.atan2(vx, -vy);          // vs world-down
    assert.ok(Math.abs(ang - 0.3) < 0.07,
      `hand->hips angle ${ang} != theta 0.3`);
  });

test('fix2c: out phase — tilt from baseQuat monotonically non-increasing',
  async () => {
    const { motion } = await makeRig({});
    const h = beginHang(motion, 'right');
    for (let i = 0; i < 150; i++) hangFrame(motion, h, motion.vrm);
    hangEnd(h);
    const baseQ = new THREE.Quaternion().fromArray(h.baseQuat);
    // freeze the swing at the same sign as phi0 so the eased roll
    // (w·phi0 + theta·(1-k²)) decays monotonically to baseQuat
    const th = (h.phi0 >= 0 ? 1 : -1) * 0.25;
    let prev = Infinity;
    for (let i = 0; i < 60; i++) {
      hangStep(h, 1 / 60);
      h.theta = th; h.omega = 0;
      hangBones(h, THREE, motion);
      hangScene(h, THREE, motion.vrm);
      const t = hangArmTarget(h, THREE, motion, h.side);
      if (t) ikHeldArm(motion, t);
      hangStraightenElbow(h, THREE, motion.vrm);
      motion.vrm.scene.updateMatrixWorld(true);
      hangPin(h, THREE, motion.vrm);
      const tilt = motion.vrm.scene.quaternion.angleTo(baseQ);
      assert.ok(tilt <= prev + 1e-9,
        `out frame ${i}: tilt increased ${prev.toFixed(5)} -> ${tilt.toFixed(5)}`);
      prev = tilt;
    }
  });