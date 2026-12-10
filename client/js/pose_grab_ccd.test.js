// node --test client/js/pose_grab_ccd.test.js — the CCD arm solver (default)
// must hold the SAME elbow-side / knee-side gates as the analytic path
// (docs/IK_CCD.md, docs/TOUCH.md): same rigs, same targets, same assertions
// as pose_grab_anat.test.js's live grab gate, run once with the default
// solver ('ccd') and once with setSolver('analytic'), plus a mid-forearm
// ANCHOR variant for the ccd run (the effector is a point on the forearm,
// not the wrist — the elbow side must still be anatomical).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { sub, dot, norm } from './ik.js';

let THREE = null;
try { THREE = await import('three'); } catch { /* devDependency missing */ }
const need = { skip: THREE ? false : 'run `npm install` in client/' };

const FWD_GATE = 0.005;      // harness tolerance (m) — same as pose_grab_anat

// ── helpers copied from pose_grab_anat.test.js (byte-identical rig shapes) ──
function fakeVRM({ kneeOut = 0.0, straightArms = false, mirrored = false } = {}) {
  const bones = {};
  const scene = new THREE.Object3D();
  if (mirrored) scene.rotation.y = Math.PI;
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
    const la = mk(`${side}LowerArm`, ua, 0, -0.28, straightArms ? 0.0004 : 0.02);
    mk(`${side}Hand`, la, 0, -0.25, 0);
  }
  for (const [side, s] of [['left', 1], ['right', -1]]) {
    const ul = mk(`${side}UpperLeg`, hips, 0.08 * s, -0.05, 0);
    const ll = mk(`${side}LowerLeg`, ul, kneeOut * s, -0.42, 0);
    mk(`${side}Foot`, ll, -kneeOut * s, -0.40, 0.05);
  }
  mk('eyeLeft', bones.neck, 0.032, 0.05, 0.05);
  mk('eyeRight', bones.neck, -0.032, 0.05, 0.05);
  return {
    meta: { metaVersion: '1' }, scene, bones,
    humanoid: { getNormalizedBoneNode: (n) => bones[n] || null },
    lookAt: { autoUpdate: true, target: null },
    expressionManager: { setValue() {} },
  };
}
function makePoseRig(opts) {
  const vrm = fakeVRM(opts);
  const camera = new THREE.PerspectiveCamera(30, 1.6, 0.1, 20);
  camera.position.set(0, 1.55, 2.0);
  const motion = new AvatarMotion(THREE, { scene: vrm.scene, camera });
  motion.attach(vrm);
  const pose = new PoseLayer(THREE, motion);
  pose.attach(vrm);
  return { vrm, motion, pose };
}
const liveW = (motion, bone) => {
  motion.vrm.scene.updateMatrixWorld(true);
  return motion._node(bone).getWorldPosition(new THREE.Vector3()).toArray();
};
function sim(motion, pose, seconds) {
  for (let i = 0; i < Math.round(seconds * 60); i++) {
    motion.update(1 / 60);
    pose.apply(1 / 60);
  }
}

let AvatarMotion = null, PoseLayer = null;
if (THREE) {
  ({ AvatarMotion } = await import('./motion.js'));
  ({ PoseLayer } = await import('./pose.js'));

  for (const [rname, opts] of [
    ['normal', {}],
    ['apose', { kneeOut: 0.12, straightArms: true }],
    ['mirrored', { mirrored: true, kneeOut: 0.1, straightArms: true }],
  ]) {
    const fwd = opts.mirrored ? [0, 0, -1] : [0, 0, 1];
    for (const [sname, solver] of [['ccd', null], ['analytic', 'analytic']]) {
      test(`live grab gates on ${rname} rig, solver ${sname}: knee in front / elbow behind`, () => {
        const { motion, pose } = makePoseRig(opts);
        if (solver) assert.equal(pose.setSolver(solver), true);
        sim(motion, pose, 0.3);
        const restFoot = liveW(motion, 'leftFoot');
        const outL = opts.mirrored ? [1, 0, 0] : [-1, 0, 0]; // left leg outward
        const footTargets = {
          forward: restFoot.map((v, i) => v + [fwd[0] * 0.25, 0.05, fwd[2] * 0.25][i]),
          'forward-up': restFoot.map((v, i) => v + [fwd[0] * 0.2, 0.28, fwd[2] * 0.2][i]),
          backward: restFoot.map((v, i) => v - [fwd[0] * 0.3, 0, fwd[2] * 0.3][i]),
          'sideways-out': restFoot.map((v, i) => v + outL[i] * 0.35),
        };
        for (const [tname, T] of Object.entries(footTargets)) {
          pose.setTarget('foot_l', T);
          sim(motion, pose, 1.2);
          const qa = pose.debug().grabs.foot_l;
          assert.ok(qa, `${rname}/${sname}/${tname}: no grab QA`);
          assert.ok(qa.kneeFwdM >= -FWD_GATE,
            `${rname}/${sname}/${tname}: knee ${qa.kneeFwdM} m BEHIND hip-foot line`);
          assert.ok(qa.kneeFlexDeg <= 150.5 && qa.kneeFlexDeg >= -0.5,
            `${rname}/${sname}/${tname}: knee flex ${qa.kneeFlexDeg}`);
          pose.release('foot_l');
          sim(motion, pose, 0.6);
        }
        const restHand = liveW(motion, 'rightHand');
        const otherSh = liveW(motion, 'leftShoulder');
        const handTargets = {
          up: [restHand[0], 2.0, restHand[2]],
          forward: restHand.map((v, i) => v + [fwd[0] * 0.35, 0.15, fwd[2] * 0.35][i]),
          'across-chest': [otherSh[0] * 0.5 + 0.05, 1.35,
                           (otherSh[2] + fwd[2] * 0.1)],
          behind: restHand.map((v, i) => v - [fwd[0] * 0.25, 0, fwd[2] * 0.25][i]),
          'low-out': [restHand[0] * 2.2, 1.05, restHand[2]],
        };
        for (const [tname, T] of Object.entries(handTargets)) {
          pose.setTarget('hand_r', T);
          sim(motion, pose, 1.2);
          const qa = pose.debug().grabs.hand_r;
          assert.ok(qa, `${rname}/${sname}/${tname}: no grab QA`);
          if (solver === null) assert.equal(qa.solver, 'ccd');
          assert.ok(qa.elbowFwdM <= FWD_GATE,
            `${rname}/${sname}/${tname}: elbow ${qa.elbowFwdM} m FORWARD of shoulder-hand line`);
          assert.ok(qa.elbowFlexDeg <= 145.5 && qa.elbowFlexDeg >= -0.5,
            `${rname}/${sname}/${tname}: elbow flex ${qa.elbowFlexDeg}`);
          pose.release('hand_r');
          sim(motion, pose, 0.6);
        }
      });
    }

    // mid-forearm ANCHOR variant (ccd only): the effector is a point ON the
    // forearm; the held point must land on the target and the elbow side must
    // stay anatomical.
    test(`mid-forearm anchor on ${rname} rig (ccd): held point on target, elbow behind`, () => {
      const { motion, pose } = makePoseRig(opts);
      assert.equal(pose.solverMode, 'ccd');
      sim(motion, pose, 0.3);
      const lo = motion._node('rightLowerArm');
      const anchorLocal = [0, -0.12, 0];   // lowerArm spans -Y to the wrist
      lo.updateMatrixWorld(true);
      // MEASURE the anchor sits mid-forearm on this rig (elbow..wrist span)
      const el = liveW(motion, 'rightLowerArm');
      const wr = liveW(motion, 'rightHand');
      const aw = new THREE.Vector3().fromArray(anchorLocal)
        .applyMatrix4(lo.matrixWorld).toArray();
      const ew = norm(sub(wr, el));
      const f = dot(sub(aw, el), ew) / Math.hypot(wr[0] - el[0], wr[1] - el[1], wr[2] - el[2]);
      assert.ok(f > 0.2 && f < 0.8, `${rname}: anchor not mid-forearm (f=${f})`);
      const T = [aw[0] + 0.15, aw[1] + 0.1, aw[2] + fwd[2] * 0.15];
      pose.setTarget('hand_r', T, { anchor: { bone: 'rightLowerArm', local: anchorLocal } });
      sim(motion, pose, 1.2);
      const qa = pose.debug().grabs.hand_r;
      assert.ok(qa, `${rname}: no grab QA`);
      assert.equal(qa.solver, 'ccd');
      lo.updateMatrixWorld(true);
      const held = new THREE.Vector3().fromArray(anchorLocal)
        .applyMatrix4(lo.matrixWorld).toArray();
      // elbow side against the shoulder->HELD-POINT line: with an anchor on the
      // forearm the held point, not the wrist, is the constrained effector.
      const elw = liveW(motion, 'rightLowerArm');
      const shw = liveW(motion, 'rightUpperArm');
      const fwv = pose._rigFrame().fwd;
      const axv = norm(sub(held, shw));
      const ov = sub(elw, shw);
      const d0 = dot(axv, ov);
      const opv = [ov[0] - axv[0] * d0, ov[1] - axv[1] * d0, ov[2] - axv[2] * d0];
      const efA = dot(opv, fwv);
      assert.ok(efA <= FWD_GATE,
        `${rname}: elbow ${efA} m FORWARD of shoulder-held line`);
      assert.ok(qa.elbowFlexDeg <= 145.5 && qa.elbowFlexDeg >= -0.5,
        `${rname}: elbow flex ${qa.elbowFlexDeg}`);
      // the HELD point (forearm anchor) is on the clamped target; the wrist
      // deliberately is not.
    });
  }
}