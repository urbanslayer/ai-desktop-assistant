// node --test client/js/  (via: node --test client/js/)
//
// Regression harness for the M2 VRMA playback bugs (docs/SELF_ANIMATION.md
// 'Round M2 — correctness'):
//   1. three's PropertyMixer skips writing a bone when the accumulated track
//      value is unchanged from the last frame, so constant / all-identity
//      quaternion tracks never reach the bone through the mixer. The clip
//      gesture layer therefore applies quaternion channels by hand; these
//      tests pin that (a constant authored pose HOLDS across non-keyframe
//      frames, and an identity spine track keeps the spine at rest instead
//      of letting the breath offset accumulate ~0.1 rad of drift).
//   2. A stopped clip gesture must ease to rest over BLEND_OUT (not snap,
//      not strand bones at the last mixer write).
// Skips cleanly when three isn't installed (`npm install` in client/).
import { test } from 'node:test';
import assert from 'node:assert/strict';

let THREE = null;
try {
  THREE = await import('three');
} catch { /* three not installed */ }
const need = { skip: THREE ? false : 'run `npm install` in client/ (three is a devDependency)' };

if (THREE) {
  const { AvatarMotion } = await import('./motion.js');

  // fake VRM with the normalized-bone naming a real VRM1 rig exposes
  function fakeVRM() {
    const scene = new THREE.Object3D();
    const bones = {};
    const mk = (humanName, boneName, parent, x = 0, y = 0, z = 0) => {
      const b = new THREE.Object3D();
      b.name = boneName;
      b.position.set(x, y, z);
      (parent || scene).add(b);
      bones[humanName] = b;
      return b;
    };
    const hips = mk('hips', 'Normalized_J_Bip_C_Hips', null, 0, 0.95, 0);
    const spine = mk('spine', 'Normalized_J_Bip_C_Spine', hips, 0, 0.1, 0);
    const chest = mk('chest', 'Normalized_J_Bip_C_Chest', spine, 0, 0.15, 0);
    const upperChest = mk('upperChest', 'Normalized_J_Bip_C_UberChest', chest, 0, 0.2, 0);
    const neck = mk('neck', 'Normalized_J_Bip_C_Neck', upperChest, 0, 0.15, 0);
    mk('head', 'Normalized_J_Bip_C_Head', neck, 0, 0.12, 0);
    for (const [side, s] of [['left', 1], ['right', -1]]) {
      const sh = mk(`${side}Shoulder`, `Normalized_J_Bip_${side[0].toUpperCase()}_Shoulder`, upperChest, 0.1 * s, 0.12, 0);
      const ua = mk(`${side}UpperArm`, `Normalized_J_Bip_${side[0].toUpperCase()}_UpperArm`, sh, 0.18 * s, -0.02, 0);
      ua.rotation.z = (side === 'right' ? -1.3 : 1.3);   // arms-lowered rest
      const la = mk(`${side}LowerArm`, `Normalized_J_Bip_${side[0].toUpperCase()}_LowerArm`, ua, 0, -0.28, 0);
      mk(`${side}Hand`, `Normalized_J_Bip_${side[0].toUpperCase()}_Hand`, la, 0, -0.25, 0);
    }
    for (const [side, s] of [['left', 1], ['right', -1]]) {
      const ul = mk(`${side}UpperLeg`, `Normalized_J_Bip_${side[0].toUpperCase()}_UpperLeg`, hips, 0.08 * s, -0.05, 0);
      const ll = mk(`${side}LowerLeg`, `Normalized_J_Bip_${side[0].toUpperCase()}_LowerLeg`, ul, 0, -0.42, 0);
      mk(`${side}Foot`, `Normalized_J_Bip_${side[0].toUpperCase()}_Foot`, ll, 0, -0.4, 0.05);
    }
    return {
      meta: { metaVersion: '1' },
      scene, bones,
      humanoid: { getNormalizedBoneNode: (n) => bones[n] || null },
      lookAt: { autoUpdate: true, target: null },
      expressionManager: { setValue() {} },
    };
  }

  const quatDist = (a, b) => {
    const d = Math.abs(a.x * b.x + a.y * b.y + a.z * b.z + a.w * b.w);
    return 2 * Math.acos(Math.min(1, d));   // radians between quaternions
  };

  const run = (motion, seconds, dt = 1 / 60) => {
    for (let t = 0; t < seconds; t += dt) motion.update(dt);
  };

  test('identity quaternion tracks keep bones at rest (no breath accumulation drift)', need, () => {
    const vrm = fakeVRM();
    const motion = new AvatarMotion(THREE, { scene: vrm.scene, camera: new THREE.Object3D() });
    motion.attach(vrm);
    const rest = vrm.bones.spine.quaternion.clone();
    const times = Array.from({ length: 61 }, (_, i) => i / 20);
    const spineTrack = new THREE.QuaternionKeyframeTrack(
      'Normalized_J_Bip_C_Spine.quaternion', times, times.flatMap(() => [0, 0, 0, 1]));
    const clip = new THREE.AnimationClip('Clip', 3, [spineTrack]);
    motion.playGesture('vrma_test', { clip });
    run(motion, 3.0);
    // the spine must stay AT rest (identity + a one-shot breath tick), not
    // wander by the ~0.1 rad the old accumulating path produced
    assert.ok(quatDist(vrm.bones.spine.quaternion, rest) < 0.05,
      `spine drifted: ${quatDist(vrm.bones.spine.quaternion, rest).toFixed(3)} rad`);
  });

  test('constant quaternion keyframes hold the authored pose between frames', need, () => {
    const vrm = fakeVRM();
    const motion = new AvatarMotion(THREE, { scene: vrm.scene, camera: new THREE.Object3D() });
    motion.attach(vrm);
    const authored = new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(0, 0, 1), 0.4);
    // one key at t=0, constant through 3 s: 20 fps samples of the same value
    const times = Array.from({ length: 61 }, (_, i) => i / 20);
    const track = new THREE.QuaternionKeyframeTrack(
      'Normalized_J_Bip_C_Spine.quaternion', times,
      times.flatMap(() => [authored.x, authored.y, authored.z, authored.w]));
    const clip = new THREE.AnimationClip('Clip', 3, [track]);
    motion.playGesture('vrma_test', { clip });
    run(motion, 1.0);   // 60 fps frames between 20 fps keys: every frame checked
    assert.ok(quatDist(vrm.bones.spine.quaternion, authored) < 0.05,
      `authored hold lost: ${quatDist(vrm.bones.spine.quaternion, authored).toFixed(3)} rad`);
  });

  test('stopping a clip gesture eases back to rest within BLEND_OUT', need, () => {
    const vrm = fakeVRM();
    const motion = new AvatarMotion(THREE, { scene: vrm.scene, camera: new THREE.Object3D() });
    motion.attach(vrm);
    const rest = vrm.bones.spine.quaternion.clone();
    const authored = new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(0, 0, 1), 0.4);
    const times = Array.from({ length: 61 }, (_, i) => i / 20);
    const track = new THREE.QuaternionKeyframeTrack(
      'Normalized_J_Bip_C_Spine.quaternion', times,
      times.flatMap(() => [authored.x, authored.y, authored.z, authored.w]));
    const clip = new THREE.AnimationClip('Clip', 3, [track]);
    motion.playGesture('vrma_test', { clip });
    run(motion, 1.0);
    const held = quatDist(vrm.bones.spine.quaternion, authored);
    assert.ok(held < 0.05, 'pose not held while playing');
    motion.stopGesture('vrma_test');
    run(motion, 0.6);
    assert.ok(quatDist(vrm.bones.spine.quaternion, rest) < 0.05,
      `did not settle to rest after stop: ${quatDist(vrm.bones.spine.quaternion, rest).toFixed(3)} rad`);
    assert.equal(motion.gesture, null, 'gesture slot never released');
  });

  test('clip gesture plays the full duration then holds (no gesture budget cut)', need, () => {
    const vrm = fakeVRM();
    const motion = new AvatarMotion(THREE, { scene: vrm.scene, camera: new THREE.Object3D() });
    motion.attach(vrm);
    // ramp: 0 at t=0 -> 0.6 rad at t=3 (end of clip)
    const times = [0, 3];
    const q0 = new THREE.Quaternion();
    const q1 = new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(0, 0, 1), 0.6);
    const track = new THREE.QuaternionKeyframeTrack(
      'Normalized_J_Bip_C_Spine.quaternion', times,
      [q0.x, q0.y, q0.z, q0.w, q1.x, q1.y, q1.z, q1.w]);
    const clip = new THREE.AnimationClip('Clip', 3, [track]);
    motion.playGesture('vrma_test', { clip });
    run(motion, 2.9);
    const near = quatDist(vrm.bones.spine.quaternion, q1);
    assert.ok(near < 0.1, `pose at clip end too early: angle ${near.toFixed(3)}`);
    run(motion, 1.5);   // past the end: clampWhenFinished holds the final pose
    assert.ok(quatDist(vrm.bones.spine.quaternion, q1) < 0.05, 'final pose not held after clip end');
    assert.equal(motion.gesture?.name, 'vrma_test', 'clip gesture was cut by a fixed budget');
  });
}
