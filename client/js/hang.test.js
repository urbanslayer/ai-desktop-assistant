// hang.test.js — round HG1-A (docs/HANG.md acceptance): trigger thresholds,
// pendulum determinism / settle / clamp, pose gates (hand at pivot, COM
// below the hand, elbow flex), exact rest restore, VRM1 + VRM0-mirrored +
// sparse rigs. Real `three` devDependency, fake VRMs from Object3D bones.
import test from 'node:test';
import assert from 'node:assert/strict';
import * as THREE from 'three';

const { HANG, makeHang, hangShouldStart, hangBegin, hangMove, hangEnd,
        hangStep, hangBones, hangRoot, hangLiftM, hangStale, partSide }
  = await import('./hang.js');

const DEG = Math.PI / 180;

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
    humanoid: { getNormalizedBoneNode: (n) => bones[n] || null },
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
    const handW = hangBones(h, THREE, motion);
    hangRoot(h, THREE, motion.vrm, handW);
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
  test(`${rname}: hand stays at the pivot, COM below the hand, elbow <= 15 deg`,
    async () => {
      const { motion } = await makeRig(opts);
      const h = beginHang(motion, 'right');
      simHang(motion, h, 0.6);                 // blended in, still hanging
      assert.equal(h.phase, 'hang');
      const handW = worldOf(motion, 'rightHand');
      const hipW = worldOf(motion, 'hips');
      const pivot = h.pivotWorld;
      // hand at the pivot within 1 px-equivalent (~3 mm at 600 px/m)
      const d = Math.hypot(handW[0] - pivot[0], handW[1] - pivot[1],
                           handW[2] - pivot[2]);
      assert.ok(d < 0.003, `${rname}: hand drifted ${d} m from the pivot`);
      // centre of mass (hips) BELOW the hand at theta = 0, within 2 cm
      assert.ok(hipW[1] < handW[1] - 0.3,
        `${rname}: hips ${hipW[1]} not below hand ${handW[1]}`);
      assert.ok(Math.abs(hipW[0] - handW[0]) <= 0.02,
        `${rname}: COM ${Math.abs(hipW[0] - handW[0])} m off plumb`);
      // held elbow flex <= 15 deg (angle between upper- and lower-arm axes)
      const ua = motion._node('rightUpperArm');
      const la = motion._node('rightLowerArm');
      const axU = new THREE.Vector3(0, -1, 0)
        .applyQuaternion(ua.getWorldQuaternion(new THREE.Quaternion()));
      const axL = new THREE.Vector3(0, -1, 0)
        .applyQuaternion(la.getWorldQuaternion(new THREE.Quaternion()));
      const flex = Math.acos(Math.min(1, Math.max(-1, axU.dot(axL)))) / DEG;
      assert.ok(flex <= HANG.ELBOW_MAX / DEG + 0.5,
        `${rname}: elbow flex ${flex} deg > 15`);
      // held arm points UP over the head
      assert.ok(axU.y > 0.7, `${rname}: upper arm not overhead (${axU.y})`);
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
// space (held hand over held shoulder, free hand down, facing unchanged).
test('real-rig conventions: world-space hang pose with 180° base yaw', async () => {
  const { motion } = await makeRig({ mirrored: true });
  const h = beginHang(motion, 'right');
  const hand0 = worldOf(motion, 'rightHand');
  const sh0 = worldOf(motion, 'rightShoulder');
  const armJ0 = worldOf(motion, 'rightUpperArm');   // arm joint at rest
  // arm length = the arm SEGMENT (shoulder joint -> wrist), straightened —
  // not the clavicle-to-wrist distance, which includes the shoulder offset
  const armLen = Math.hypot(hand0[0] - armJ0[0], hand0[1] - armJ0[1],
                            hand0[2] - armJ0[2]);
  const baseQ = new THREE.Quaternion().fromArray(h.baseQuat);
  const baseFwd = new THREE.Vector3(0, 0, 1).applyQuaternion(baseQ).normalize();
  simHang(motion, h, 0.6);
  const hand = worldOf(motion, 'rightHand');
  const sh = worldOf(motion, 'rightShoulder');
  const armJ = worldOf(motion, 'rightUpperArm');   // glenohumeral joint
  const fHand = worldOf(motion, 'leftHand');
  const fSh = worldOf(motion, 'leftShoulder');
  // held hand straight up over the shoulder JOINT by >= 0.85 arm length
  // (the 'rightShoulder' bone is the clavicle — it sits above the arm joint,
  // so the joint is the anatomical shoulder for "hand above shoulder")
  const above = hand[1] - armJ[1];
  assert.ok(above >= 0.85 * armLen,
    `held hand only ${above.toFixed(3)} m above shoulder joint (arm ${armLen.toFixed(3)})`);
  assert.ok(hand[1] > sh[1], 'held hand not above the shoulder bone');
  // free arm hangs DOWN relaxed beside the body
  assert.ok(fHand[1] < fSh[1], 'free hand not below free shoulder');
  // facing unchanged: forward vs base forward at theta = 0
  const sq = motion.vrm.scene.getWorldQuaternion(new THREE.Quaternion());
  const fwd = new THREE.Vector3(0, 0, 1).applyQuaternion(sq).normalize();
  assert.ok(fwd.dot(baseFwd) > 0.99, `facing flipped (dot ${fwd.dot(baseFwd)})`);
  // scene quaternion is COMPOSED with the base (R · baseQuat), not R alone
  const expect = new THREE.Quaternion()
    .setFromAxisAngle(new THREE.Vector3(0, 0, 1), h.theta).multiply(baseQ);
  assert.ok(motion.vrm.scene.quaternion.angleTo(expect) < 1e-6,
    'scene quaternion != R · baseQuat');
});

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
    humanoid: { getNormalizedBoneNode: (n) => norm[n] || null },
    lookAt: { autoUpdate: true, target: null },
    expressionManager: { setValue() {} },
    // vrm.update equivalent: copy the normalized local transforms onto the
    // drawn raw tree, mirror the scene transform (hangRoot moves vrm.scene),
    // then refresh both world matrices.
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

test('R1: the drawn (raw) arm is the hang arm after vrm.update propagation',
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
    // real frame order: hangBones writes normalized, hangRoot places the
    // scene, then propagate (the vrm.update equivalent) pushes it onto the
    // drawn raw tree
    for (let i = 0; i < 36; i++) {
      hangStep(h, 1 / 60);
      const handW2 = hangBones(h, THREE, motion);
      hangRoot(h, THREE, { scene: vrm.scene }, handW2);
      vrm.propagate();
    }
    assert.equal(h.phase, 'hang');
    const rawHand = vrm.rawBones.rightHand.getWorldPosition(new THREE.Vector3());
    const rawHead = vrm.rawBones.head.getWorldPosition(new THREE.Vector3());
    const rawHip = vrm.rawBones.hips.getWorldPosition(new THREE.Vector3());
    assert.ok(rawHand.y > rawHead.y + 0.2,
      `drawn hand ${rawHand.y.toFixed(3)} not above drawn head ${rawHead.y.toFixed(3)}`);
    assert.ok(rawHip.y < rawHand.y - 0.3,
      `drawn hips ${rawHip.y.toFixed(3)} not below the hand ${rawHand.y.toFixed(3)}`);
    // the DRAWN held elbow is straight (<= 20 deg, the gate's cap)
    const axU = new THREE.Vector3(0, -1, 0)
      .applyQuaternion(vrm.rawBones.rightUpperArm.getWorldQuaternion(new THREE.Quaternion()));
    const axL = new THREE.Vector3(0, -1, 0)
      .applyQuaternion(vrm.rawBones.rightLowerArm.getWorldQuaternion(new THREE.Quaternion()));
    const flex = Math.acos(Math.min(1, Math.max(-1, axU.dot(axL)))) / DEG;
    assert.ok(flex <= 20, `drawn elbow flex ${flex.toFixed(1)} deg > 20`);
    // and the drawn arm matches the normalized hang solution (hand at pivot)
    const normHand = motion._node('rightHand').getWorldPosition(new THREE.Vector3());
    assert.ok(rawHand.distanceTo(normHand) < 0.02,
      `drawn hand ${rawHand.distanceTo(normHand).toFixed(3)} m off the hang solution`);
  });