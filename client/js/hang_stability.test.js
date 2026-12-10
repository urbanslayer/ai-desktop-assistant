// node --test client/js/hang_stability.test.js — fix2 D3 regression: the
// jahoda hang limit cycle. While hanging, hangFrame expresses the held-arm
// target with the PRE-pin scene matrix, but next frame's solve measures the
// shoulder with the POST-pin one; the pin translation Δ corrupts the
// shoulder->target vector every frame, the analytic seed rotates, the elbow
// folds past the straighten cap, hangPin lifts the body — and the cycle
// repeats (captured: head above the pinned hand at t4.63 on jahoda.vrm).
//
// Fake rig reproduces the cause: grab with a hand anchor dragged past reach,
// then the real hang pipeline (hangStep/hangBones/hangScene/hangArmTarget ->
// pose.setTarget/limitsUpper/hangHold/hangStraightenElbow -> vrm.update ->
// hangPin + delta feedback). 300 frames at 60 Hz, theta forced 0 (no window
// samples). Gates: after frame 30 the solved hand (scene-local) moves < 1 cm
// frame-to-frame, and the hand stays above the head every frame.
import { test } from 'node:test';
import assert from 'node:assert/strict';

let THREE = null;
try { THREE = await import('three'); } catch { /* devDependency missing */ }
const need = { skip: THREE ? false : 'run `npm install` in client/' };

// ── fake rig: same bone shape as pose_grab_ccd.test.js's fakeVRM ──
function fakeVRM() {
  const bones = {};
  const scene = new THREE.Object3D();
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
  mk('eyeLeft', bones.neck, 0.032, 0.05, 0.05);
  mk('eyeRight', bones.neck, -0.032, 0.05, 0.05);
  return {
    meta: { metaVersion: '1' }, scene, bones,
    humanoid: {
      getNormalizedBoneNode: (n) => bones[n] || null,
      // hangPin pins the RAW hand; the fake rig has no raw/normalized split
      getRawBoneNode: (n) => bones[n] || null,
    },
    lookAt: { autoUpdate: true, target: null },
    expressionManager: { setValue() {} },
  };
}

const { AvatarMotion } = await import('./motion.js');
const { PoseLayer } = await import('./pose.js');
const { makeHang, hangBegin, hangStep, hangBones, hangScene, hangPin,
        hangArmTarget, hangStraightenElbow } = await import('./hang.js');

const DT = 1 / 60;

function runHang() {
  const vrm = fakeVRM();
  const camera = new THREE.PerspectiveCamera(30, 1.6, 0.1, 20);
  camera.position.set(0, 1.55, 2.0);
  const motion = new AvatarMotion(THREE, { scene: vrm.scene, camera });
  motion.attach(vrm);
  const pose = new PoseLayer(THREE, motion);
  pose.attach(vrm);
  const nb = (b) => vrm.humanoid.getNormalizedBoneNode(b);

  // grab the right hand with the capture's anchor (6 cm past the wrist)
  const ANCH = { bone: 'rightHand', local: [-0.003, -0.003, -0.060] };
  const w0 = nb('rightHand').localToWorld(
    new THREE.Vector3().fromArray(ANCH.local));
  pose.setTarget('hand_r', w0.toArray(), { anchor: ANCH });
  for (let i = 0; i < 30; i++) { motion.update(DT); pose.apply(DT, {}); }

  // drag the cursor down past reach: the arm fully extends downward before
  // the hang starts (the real capture pulled 126 px + a 240 px flick)
  const dragW = nb('rightUpperArm').getWorldPosition(new THREE.Vector3())
    .add(new THREE.Vector3(0.0, -0.47, 0.03));
  for (let i = 0; i < 60; i++) {
    motion.update(DT);
    pose.setTarget('hand_r', dragW.toArray());
    pose.apply(DT, {});
  }

  const handAtHang = nb('rightHand').getWorldPosition(new THREE.Vector3());
  const hipW0 = nb('hips').getWorldPosition(new THREE.Vector3());
  const h = makeHang();
  hangBegin(h, {
    t: 0, L: Math.max(0.3, handAtHang.distanceTo(hipW0)), pxPerM: 600,
    pivotWorld: [hipW0.x, handAtHang.y, handAtHang.z],
    basePos: vrm.scene.position.toArray(),
    baseQuat: vrm.scene.quaternion.toArray(),
    side: 'right', lift: 0.7616, floorY: 0,
  });

  const scene = vrm.scene;
  const rows = [];
  for (let i = 0; i < 300; i++) {
    // real per-frame order (index.html animate)
    motion.update(DT);
    pose.apply(DT, { viewH: 2 });
    hangStep(h, DT);
    hangBones(h, THREE, motion);
    hangScene(h, THREE, vrm);
    if (h.phase === 'in' || h.phase === 'hang') {
      const t = hangArmTarget(h, THREE, motion, h.side);
      if (t) pose.setTarget('hand_r', t);
      const g = pose.grabs.get('hand_r');
      if (g) { g.limitsUpper = 3.0; g.hangHold = true; }
      hangStraightenElbow(h, THREE, vrm);
    }
    // vrm.update stands in for the normalized->raw copy + skinning
    scene.updateMatrixWorld(true);
    const d = hangPin(h, THREE, vrm);
    // fix2 D3: feed the pin delta back into the held target
    if (d) {
      const g = pose.grabs.get('hand_r');
      if (g) for (let k = 0; k < 3; k++) {
        g.raw[k] += d.getComponent(k);
        g.cur[k] += d.getComponent(k);
      }
    }
    scene.updateMatrixWorld(true);
    const handL = scene.worldToLocal(
      nb('rightHand').getWorldPosition(new THREE.Vector3()));
    const headY = nb('head').getWorldPosition(new THREE.Vector3()).y;
    const handY = nb('rightHand').getWorldPosition(new THREE.Vector3()).y;
    rows.push({ handL: handL.clone(), handAboveHead: handY > headY });
  }
  return rows;
}

test('hang holds the arm overhead without a limit cycle (fix2 D3)', need, () => {
  const rows = runHang();
  const after30 = rows.slice(30);
  let maxStep = 0;
  for (let i = 1; i < after30.length; i++) {
    maxStep = Math.max(maxStep, after30[i].handL.distanceTo(after30[i - 1].handL));
  }
  assert.ok(maxStep < 0.01,
    `solved hand moved ${maxStep.toFixed(4)} m between frames (> 1 cm): ` +
    'the hang limit cycle is back');
  const below = after30.filter((r) => !r.handAboveHead).length;
  assert.equal(below, 0,
    `hand below the head in ${below}/${after30.length} frames after entry`);
});