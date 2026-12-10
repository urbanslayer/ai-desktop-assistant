// node --test client/js/hang_raise.test.js — P1 regression: the held hand
// must sit CLEARLY above the crown of the head (>= 0.5 head-length) with
// the held arm fully extended and level with its own shoulder, on both a
// VRM1 fake rig and a VRM0-mirrored fake rig (180 deg scene yaw + mirrored
// upperArm z, exactly what VRMUtils.rotateVRM0 does).
//
// Pre-fix the target leaned 20% inward of the shoulder and the post-solve
// straighten capped the elbow at 15 deg, so the hand landed beside the hat
// (captured: riko 0.15 headLen, jahoda 0.33 headLen above the crown, with
// the forearm crossing in front of the face on jahoda). The assertions
// below are red on the pre-fix pose (elbow flex 15 deg > 5) and green now.
import { test } from 'node:test';
import assert from 'node:assert/strict';

let THREE = null;
try { THREE = await import('three'); } catch { /* devDependency missing */ }
const need = { skip: THREE ? false : 'run `npm install` in client/' };

// jahoda-like proportions: arm 0.32 m, shoulder->crown 0.24 m, head 0.14 m
function fakeVRM(vrm0) {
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
  const spine = mk('spine', hips, 0, 0.08, 0);
  const chest = mk('chest', spine, 0, 0.12, 0);
  const upperChest = mk('upperChest', chest, 0, 0.14, 0);
  const neck = mk('neck', upperChest, 0, 0.10, 0);
  mk('head', neck, 0, 0.10, 0);
  const armZ = vrm0 ? -1.3 : 1.3;   // VRM0 after rotateVRM0 mirrors upperArm z
  for (const [side, s] of [['left', 1], ['right', -1]]) {
    const sh = mk(`${side}Shoulder`, upperChest, 0.1 * s, 0.12, 0);
    const ua = mk(`${side}UpperArm`, sh, 0.18 * s, -0.02, 0);
    ua.rotation.z = (side === 'right' ? -armZ : armZ);
    const la = mk(`${side}LowerArm`, ua, 0, -0.17, 0.02);
    mk(`${side}Hand`, la, 0, -0.15, 0);
  }
  for (const [side, s] of [['left', 1], ['right', -1]]) {
    const ul = mk(`${side}UpperLeg`, hips, 0.08 * s, -0.05, 0);
    const ll = mk(`${side}LowerLeg`, ul, 0, -0.42, 0);
    mk(`${side}Foot`, ll, 0, -0.40, 0.05);
  }
  mk('eyeLeft', bones.neck, 0.032, 0.05, 0.05);
  mk('eyeRight', bones.neck, -0.032, 0.05, 0.05);
  if (vrm0) scene.rotation.y = Math.PI;   // VRMUtils.rotateVRM0
  return {
    meta: { metaVersion: vrm0 ? '0' : '1' }, scene, bones,
    humanoid: {
      getNormalizedBoneNode: (n) => bones[n] || null,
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
const HEAD_LEN = 0.14;   // hangQA crown = head bone + head-up * 0.14

function runHang(vrm0) {
  const vrm = fakeVRM(vrm0);
  const camera = new THREE.PerspectiveCamera(30, 1.6, 0.1, 20);
  camera.position.set(0, 1.55, 2.0);
  const motion = new AvatarMotion(THREE, { scene: vrm.scene, camera });
  motion.attach(vrm);
  const pose = new PoseLayer(THREE, motion);
  pose.attach(vrm);
  const nb = (b) => vrm.humanoid.getNormalizedBoneNode(b);

  const ANCH = { bone: 'rightHand', local: [-0.003, -0.003, -0.060] };
  const w0 = nb('rightHand').localToWorld(
    new THREE.Vector3().fromArray(ANCH.local));
  pose.setTarget('hand_r', w0.toArray(), { anchor: ANCH });
  for (let i = 0; i < 30; i++) { motion.update(DT); pose.apply(DT, {}); }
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
    side: 'right', lift: 0.76, floorY: 0,
  });

  const scene = vrm.scene;
  const out = { aboveCrown: [], flex: [], lean: [] };
  for (let i = 0; i < 240; i++) {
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
    scene.updateMatrixWorld(true);
    const d = hangPin(h, THREE, vrm);
    if (d) {
      const g = pose.grabs.get('hand_r');
      if (g) for (let k = 0; k < 3; k++) {
        g.raw[k] += d.getComponent(k);
        g.cur[k] += d.getComponent(k);
      }
    }
    scene.updateMatrixWorld(true);
    if (i < 60 || h.w < 0.95) continue;   // settle first
    const handW = nb('rightHand').getWorldPosition(new THREE.Vector3());
    const headW = nb('head').getWorldPosition(new THREE.Vector3());
    const up = new THREE.Vector3(0, 1, 0)
      .applyQuaternion(nb('head').getWorldQuaternion(new THREE.Quaternion()));
    const crown = headW.clone().add(up.multiplyScalar(HEAD_LEN));
    const elW = nb('rightLowerArm').getWorldPosition(new THREE.Vector3());
    const shW = nb('rightUpperArm').getWorldPosition(new THREE.Vector3());
    const v1 = elW.clone().sub(shW), v2 = handW.clone().sub(elW);
    out.aboveCrown.push(handW.y - crown.y);
    out.flex.push(v1.angleTo(v2) * 180 / Math.PI);
    // forearm not in front of the face: the elbow->hand segment must stay
    // clear of the head centre (pre-fix jahoda's forearm crossed the face)
    const hd = handW.clone().sub(elW);
    const t = Math.max(0, Math.min(1, headW.clone().sub(elW).dot(hd) / hd.lengthSq()));
    out.lean.push(elW.clone().add(hd.multiplyScalar(t)).distanceTo(headW));
  }
  return out;
}

const med = (a) => a.slice().sort((x, y) => x - y)[Math.floor(a.length / 2)];

for (const [label, vrm0] of [['VRM1', false], ['VRM0-mirrored', true]]) {
  test(`hang raises the held hand >= 0.5 head-length above the crown (${label})`,
    need, () => {
      const o = runHang(vrm0);
      assert.ok(o.aboveCrown.length > 60, 'not enough settled frames');
      const m = med(o.aboveCrown);
      assert.ok(m >= 0.5 * HEAD_LEN,
        `median hand-above-crown ${m.toFixed(3)} m < ${0.5 * HEAD_LEN} m`);
      const f = med(o.flex);
      assert.ok(f <= 5, `median held elbow flex ${f.toFixed(1)} deg > 5`);
      const l = med(o.lean);
      assert.ok(l >= 0.5 * HEAD_LEN,
        `forearm passes ${l.toFixed(3)} m from the head centre (< 0.5 head-len: in front of the face)`);
    });
}