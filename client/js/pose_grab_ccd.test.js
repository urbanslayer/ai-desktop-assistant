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

// Deterministic idle: the elbow-behind gate sits millimetres from its boundary
// and real Math.random made it flake (~1 run in 20). Seed the stream at module
// load so every gate here is a pure function of the code.
{
  let s = 20261210 >>> 0;
  Math.random = () => { s = (Math.imul(s, 1664525) + 1013904223) >>> 0; return s / 4294967296; };
}

let AvatarMotion = null, PoseLayer = null, upperArmHoldTarget = null;
if (THREE) {
  ({ AvatarMotion } = await import('./motion.js'));
  ({ PoseLayer, upperArmHoldTarget } = await import('./pose.js'));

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
    // forearm (50 % of the segment); the held point must land on the target
    // within 1 s and the elbow side must stay anatomical.
    test(`mid-forearm anchor on ${rname} rig (ccd): held point on target, elbow behind`, () => {
      const { motion, pose } = makePoseRig(opts);
      assert.equal(pose.solverMode, 'ccd');
      sim(motion, pose, 0.3);
      const lo = motion._node('rightLowerArm');
      const anchorLocal = [0, -0.14, 0];   // 50 % of the 0.28 m forearm
      lo.updateMatrixWorld(true);
      // MEASURE the anchor sits mid-forearm on this rig (elbow..wrist span)
      const el = liveW(motion, 'rightLowerArm');
      const wr = liveW(motion, 'rightHand');
      const aw = new THREE.Vector3().fromArray(anchorLocal)
        .applyMatrix4(lo.matrixWorld).toArray();
      const ew = norm(sub(wr, el));
      const f = dot(sub(aw, el), ew) / Math.hypot(wr[0] - el[0], wr[1] - el[1], wr[2] - el[2]);
      assert.ok(f > 0.2 && f < 0.8, `${rname}: anchor not mid-forearm (f=${f})`);
      // reachable target: on the anchor's reach sphere (l1 + |local|), pushed
      // forward-up like a cursor drag — inside pose.grabReach by construction
      pose.setTarget('hand_r', aw, { anchor: { bone: 'rightLowerArm', local: anchorLocal } });
      const reachA = pose.grabReach('hand_r');
      const shA = liveW(motion, 'rightUpperArm');
      const dirA = norm([fwd[0] * 0.6, 0.35, fwd[2] * 0.6]);
      const T = shA.map((v, i) => v + dirA[i] * reachA * 0.9);
      pose.setTarget('hand_r', T);
      sim(motion, pose, 1.0);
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
      const gA = pose.grabs.get('hand_r');
      const reach = pose.grabReach('hand_r');
      assert.ok(reach > 0.2, `${rname}: grabReach ${reach}`);
      const shW = liveW(motion, 'rightUpperArm');
      const dT = Math.hypot(T[0] - shW[0], T[1] - shW[1], T[2] - shW[2]);
      assert.ok(dT <= reach + 1e-9, `${rname}: target ${dT} m outside grabReach ${reach}`);
      const heldErr = Math.hypot(held[0] - gA.clamped[0], held[1] - gA.clamped[1], held[2] - gA.clamped[2]);
      assert.ok(heldErr <= 0.02, `${rname}: held point ${heldErr.toFixed(4)} m off target`);
    });

    // upper-arm ANCHOR variant (ccd only): the held point is rigid to the
    // upper arm, so it can only ever sit |local| from the shoulder joint;
    // the target is placed ON that sphere and the held point must land there.
    test(`upper-arm anchor on ${rname} rig (ccd): held point on target sphere`, () => {
      const { motion, pose } = makePoseRig(opts);
      assert.equal(pose.solverMode, 'ccd');
      sim(motion, pose, 0.3);
      const ua = motion._node('rightUpperArm');
      const l1 = motion.rig.arms.right.l1;
      const anchorLocal = [0, -l1 / 2, 0];   // mid upper arm, upperArm frame
      ua.updateMatrixWorld(true);
      const aw = new THREE.Vector3().fromArray(anchorLocal)
        .applyMatrix4(ua.matrixWorld).toArray();
      const shW = liveW(motion, 'rightUpperArm');
      pose.setTarget('hand_r', shW, { anchor: { bone: 'rightUpperArm', local: anchorLocal } });
      const reach = pose.grabReach('hand_r');
      assert.ok(Math.abs(reach - l1 / 2) < 1e-9, `${rname}: upper-arm reach ${reach}`);
      // target ON the anchor sphere, pushed forward-up like a cursor drag
      const dir = norm([fwd[0] * 0.5, 0.35, fwd[2] * 0.5]);
      const T = shW.map((v, i) => v + dir[i] * reach);
      pose.setTarget('hand_r', T);
      sim(motion, pose, 1.0);
      const qa = pose.debug().grabs.hand_r;
      assert.ok(qa, `${rname}: no grab QA`);
      assert.equal(qa.solver, 'ccd');
      ua.updateMatrixWorld(true);
      const held = new THREE.Vector3().fromArray(anchorLocal)
        .applyMatrix4(ua.matrixWorld).toArray();
      const gA = pose.grabs.get('hand_r');
      const heldErr = Math.hypot(held[0] - gA.clamped[0], held[1] - gA.clamped[1], held[2] - gA.clamped[2]);
      assert.ok(heldErr <= 0.02, `${rname}: upper-arm held point ${heldErr.toFixed(4)} m off target`);
      const elw = liveW(motion, 'rightLowerArm');
      const fwv = pose._rigFrame().fwd;
      const axv = norm(sub(held, shW));
      const ov = sub(elw, shW);
      const efA = dot(sub(ov, axv.map((v) => v * dot(axv, ov))), fwv);
      assert.ok(efA <= FWD_GATE, `${rname}: elbow ${efA} m FORWARD of shoulder-held line`);
      assert.ok(qa.elbowFlexDeg <= 145.5 && qa.elbowFlexDeg >= -0.5,
        `${rname}: elbow flex ${qa.elbowFlexDeg}`);
    });

    // ── NEAR-SHOULDER upper-arm anchor (owner capture, riko.vrm): a press
    // ~5 cm from the joint, almost PERPENDICULAR to the bone, used to pick
    // anchor local=0.008,-0.033,-0.037. |local| clamped the cursor onto a
    // 5 cm sphere and the arm swung DOWN across the stomach on an up-drag.
    // The held point is now the anchor's ON-AXIS projection clamped to
    // [0.5*l1, l1], so the bone axis aims at the cursor instead.
    test(`near-shoulder upper-arm anchor on ${rname} rig (ccd): aims at the cursor`, () => {
      const { motion, pose } = makePoseRig(opts);
      assert.equal(pose.solverMode, 'ccd');
      const rnd = (seed) => { let s = seed >>> 0;
        return () => { s = (Math.imul(s, 1664525) + 1013904223) >>> 0; return s / 4294967296; }; };
      Math.random = rnd(7);
      sim(motion, pose, 0.3);
      const ua = motion._node('rightUpperArm');
      const l1 = motion.rig.arms.right.l1;
      const anchorLocal = [0.008, -0.033, -0.037];   // the reviewer's press
      ua.updateMatrixWorld(true);
      // MEASURE this rig's bone axis (local -Y in world) and prove the press
      // really is mostly perpendicular to it — the case the fix targets.
      const axisW = new THREE.Vector3(0, -1, 0)
        .applyQuaternion(ua.getWorldQuaternion(new THREE.Quaternion()));
      const offW = new THREE.Vector3().fromArray(anchorLocal)
        .applyQuaternion(ua.getWorldQuaternion(new THREE.Quaternion()));
      const along = Math.abs(dot(offW.toArray(), axisW.toArray()));
      const perp = Math.hypot(...offW.toArray().map((v, i) =>
        v - axisW.toArray()[i] * dot(offW.toArray(), axisW.toArray())));
      const dLocal = Math.hypot(...anchorLocal);
      // the case the fix targets: a press a few cm from the joint (|local|
      // tiny against l1) whose perpendicular part dominates the along-axis
      // part — |local| alone gave a 5 cm aim sphere and an arbitrary direction.
      assert.ok(dLocal < 0.25 * l1,
        `${rname}: press not near the shoulder (|local|=${dLocal.toFixed(4)} l1=${l1})`);
      assert.ok(perp > along,
        `${rname}: press not mostly perpendicular (along=${along.toFixed(4)} perp=${perp.toFixed(4)})`);
      const alongL = Math.abs(dot(anchorLocal, [0, -1, 0]));
      const sExp = Math.min(l1, Math.max(0.5 * l1, alongL));
      pose.setTarget('hand_r', liveW(motion, 'rightUpperArm'),
                     { anchor: { bone: 'rightUpperArm', local: anchorLocal } });
      const reach = pose.grabReach('hand_r');
      assert.ok(Math.abs(reach - sExp) < 1e-9,
        `${rname}: upper-arm reach ${reach} != on-axis hold ${sExp}`);
      assert.ok(reach > 0.1, `${rname}: hold distance ${reach} too short to aim`);

      const shW = liveW(motion, 'rightUpperArm');
      const hipsY = liveW(motion, 'hips')[1];
      const outR = norm([shW[0], 0, shW[2]]);        // her right, measured
      const cases = {
        'above-out': norm([outR[0] * 0.55, 0.8, outR[2] * 0.55 + fwd[2] * 0.25]),
        'side-out':  norm([outR[0], 0.12, outR[2]]),
        forward:     norm([fwd[0], 0.1, fwd[2] * 0.2]),
      };
      // determinism twin: a second rig driven through the SAME case sequence
      // with the SAME seeded idle draws, so any divergence is the solver's.
      const B = makePoseRig(opts);
      Math.random = rnd(7); sim(B.motion, B.pose, 0.3);
      const shB = liveW(B.motion, 'rightUpperArm');
      B.pose.setTarget('hand_r', shB,
        { anchor: { bone: 'rightUpperArm', local: anchorLocal } });
      const step = (R, T, frames) => {
        for (let i = 0; i < frames; i++) {
          R.pose.setTarget('hand_r', T);
          Math.random = rnd(4242 + i);               // identical idle draws
          R.motion.update(1 / 60); R.pose.apply(1 / 60);
        }
      };
      for (const [tname, dir] of Object.entries(cases)) {
        const T = shW.map((v, i) => v + dir[i] * reach);
        const TB = shB.map((v, i) => v + dir[i] * B.pose.grabReach('hand_r'));
        step({ motion, pose }, T, 60);
        step(B, TB, 60);
        const qa = pose.debug().grabs.hand_r;
        ua.updateMatrixWorld(true);
        const elw = liveW(motion, 'rightLowerArm');
        const handW = liveW(motion, 'rightHand');
        const handB = liveW(B.motion, 'rightHand');
        const armDir = norm(sub(elw, shW));
        const want = norm(sub(T, shW));
        const ang = Math.acos(Math.max(-1, Math.min(1, dot(armDir, want)))) * 180 / Math.PI;
        assert.ok(qa, `${rname}/${tname}: no grab QA`);
        assert.equal(qa.solver, 'ccd');
        assert.ok(ang <= 20,
          `${rname}/${tname}: upper arm ${ang.toFixed(1)} deg off shoulder->target`);
        assert.ok(qa.elbowFlexDeg <= 145.5 && qa.elbowFlexDeg >= -0.5,
          `${rname}/${tname}: elbow flex ${qa.elbowFlexDeg}`);
        if (tname !== 'forward') {
          // the arm must go UP toward the cursor and stay off the midline
          assert.ok(handW[1] > hipsY,
            `${rname}/${tname}: hand y ${handW[1].toFixed(3)} below hips ${hipsY}`);
          assert.ok(Math.sign(handW[0]) === Math.sign(shW[0])
            && Math.abs(handW[0]) > Math.abs(shW[0]) * 0.5,
            `${rname}/${tname}: hand x ${handW[0].toFixed(3)} crossed the midline`);
        }
        const d = Math.hypot(handB[0] - handW[0], handB[1] - handW[1],
                             handB[2] - handW[2]);
        assert.ok(d < 1e-9, `${rname}/${tname}: not deterministic (${d} m apart)`);
      }

      // mid-upper-arm anchor (ON-axis 50 %) still tracks within 2 cm
      const midLocal = [0, -l1 / 2, 0];
      pose.setTarget('hand_r', shW, { anchor: { bone: 'rightUpperArm', local: midLocal } });
      const rMid = pose.grabReach('hand_r');
      assert.ok(Math.abs(rMid - l1 / 2) < 1e-9, `${rname}: mid reach ${rMid}`);
      const dirM = norm([outR[0] * 0.5, 0.6, fwd[2] * 0.5]);
      pose.setTarget('hand_r', shW.map((v, i) => v + dirM[i] * rMid));
      sim(motion, pose, 1.0);
      const gM = pose.grabs.get('hand_r');
      ua.updateMatrixWorld(true);
      const heldM = new THREE.Vector3().fromArray(midLocal)
        .applyMatrix4(ua.matrixWorld).toArray();
      const eM = Math.hypot(heldM[0] - gM.clamped[0], heldM[1] - gM.clamped[1],
                            heldM[2] - gM.clamped[2]);
      assert.ok(eM <= 0.02, `${rname}: mid upper-arm held point ${eM.toFixed(4)} m off`);
    });

    // ── FAR up-and-out upper-arm cursor (owner capture, riko.vrm): cursor
    // dragged up-RIGHT above her head, her left shoulder screen-right of
    // the head. The hold sphere (s ~ 0.1 m) is tiny: the cursor ray misses
    // it, the ray clamp parked the point LEFT of the head and the arm swung
    // ACROSS behind it to the cursor's opposite side. The page now maps the
    // grab with upperArmHoldTarget (aim joint->cursor at the hold distance);
    // this gate drives that mapped target and requires the hand to end on
    // the cursor's side of the midline, above the shoulder line, elbow
    // flex within 0-145 deg.
    test(`far up-out upper-arm cursor on ${rname} rig (ccd): hand stays on the cursor side`, () => {
      const { motion, pose } = makePoseRig(opts);
      assert.equal(pose.solverMode, 'ccd');
      sim(motion, pose, 0.3);
      const ua = motion._node('rightUpperArm');
      const anchorLocal = [0.008, -0.033, -0.037];   // near-shoulder press
      pose.setTarget('hand_r', liveW(motion, 'rightUpperArm'),
                     { anchor: { bone: 'rightUpperArm', local: anchorLocal } });
      const reach = pose.grabReach('hand_r');
      assert.ok(reach > 0.05, `${rname}: hold distance ${reach} too short`);
      const shW = liveW(motion, 'rightUpperArm');
      const outR = norm([shW[0], 0, shW[2]]);          // her right, measured
      // raw cursor point FAR up-and-out on the arm's own side — way past
      // reach, the case that made the ray clamp miss the hold sphere
      const dir = norm([outR[0] * 0.7, 0.9, fwd[2] * 0.3]);
      const raw = shW.map((v, i) => v + dir[i] * reach * 4);
      // the page mapping: aim joint->raw at the hold distance
      const T = upperArmHoldTarget(shW, raw, reach * 0.999);
      pose.setTarget('hand_r', T);
      sim(motion, pose, 1.2);
      const qa = pose.debug().grabs.hand_r;
      assert.ok(qa, `${rname}: no grab QA`);
      assert.equal(qa.solver, 'ccd');
      ua.updateMatrixWorld(true);
      const handW = liveW(motion, 'rightHand');
      // hand on the shoulder's side of the body midline (never across)
      assert.ok(Math.sign(handW[0]) === Math.sign(shW[0])
        && Math.abs(handW[0]) > Math.abs(shW[0]),
        `${rname}: hand x ${handW[0].toFixed(3)} not outboard of shoulder ${shW[0].toFixed(3)}`);
      // above the shoulder line
      assert.ok(handW[1] > shW[1],
        `${rname}: hand y ${handW[1].toFixed(3)} not above shoulder ${shW[1].toFixed(3)}`);
      // elbow flex within 0-145 deg
      assert.ok(qa.elbowFlexDeg >= -0.5 && qa.elbowFlexDeg <= 145.5,
        `${rname}: elbow flex ${qa.elbowFlexDeg}`);
    });
  }

  // ── R2/R3 comparative gates: CCD vs analytic on IDENTICAL inputs ──
  // Same rig shape, same target path, gaze override zero, per-frame:
  //  - wrist-to-target error: ccd <= analytic + 5 mm
  //  - upper-arm roll step:  ccd <= analytic + 1.5 deg
  const lcg = (seed) => { let s = seed >>> 0; return () => { s = (Math.imul(s, 1664525) + 1013904223) >>> 0; return s / 4294967296; }; };
  const rollStep = (motion, prev) => {
    const b = motion._node('rightUpperArm');
    const q = b.getWorldQuaternion(new THREE.Quaternion());
    if (!prev) return { step: 0, q: q.clone() };
    const d = q.clone().multiply(prev.q.clone().invert());
    const w = Math.min(1, Math.abs(d.w));
    const ang = 2 * Math.acos(w);
    const s = Math.sqrt(Math.max(1e-12, 1 - w * w));
    const sign = d.w < 0 ? -1 : 1;
    const ax = new THREE.Vector3(sign * d.x / s, sign * d.y / s, sign * d.z / s);
    const boneAxis = new THREE.Vector3(0, 1, 0).applyQuaternion(q);
    return { step: Math.abs(ang * ax.dot(boneAxis)), q: q.clone() };
  };

  for (const [rname, opts] of [['normal', {}], ['apose', { straightArms: true }]]) {
    test(`tracking + roll gates on ${rname} rig: ccd <= analytic + 5mm / +1.5deg`, () => {
      const A = makePoseRig(opts);
      const B = makePoseRig(opts);
      assert.equal(A.pose.setSolver('ccd'), true);
      assert.equal(B.pose.setSolver('analytic'), true);
      for (const R of [A, B]) R.motion.setGazeOverride({ yaw: 0, pitch: 0 });
      const fwd = [0, 0, 1];
      const restW = liveW(A.motion, 'rightHand');
      const T1 = restW.map((v, i) => v + [fwd[0] * 0.3, 0.18, fwd[2] * 0.3][i]);
      let prevA = null, prevB = null;
      let maxExcess = 0, maxRollExcess = 0;
      for (let i = 0; i < 120; i++) {
        const t = i / 60;
        const u = Math.min(1, t / 0.7);           // fast drag, then parked
        const T = restW.map((v, k) => v + (T1[k] - v) * u);
        A.pose.setTarget('hand_r', T); B.pose.setTarget('hand_r', T);
        Math.random = lcg(1000 + i);              // identical idle draws
        A.motion.update(1 / 60); A.pose.apply(1 / 60);
        Math.random = lcg(1000 + i);
        B.motion.update(1 / 60); B.pose.apply(1 / 60);
        const gA = A.pose.grabs.get('hand_r'), gB = B.pose.grabs.get('hand_r');
        const wA = liveW(A.motion, 'rightHand'), wB = liveW(B.motion, 'rightHand');
        const eA = Math.hypot(wA[0] - gA.clamped[0], wA[1] - gA.clamped[1], wA[2] - gA.clamped[2]);
        const eB = Math.hypot(wB[0] - gB.clamped[0], wB[1] - gB.clamped[1], wB[2] - gB.clamped[2]);
        maxExcess = Math.max(maxExcess, eA - eB);
        const rA = rollStep(A.motion, prevA), rB = rollStep(B.motion, prevB);
        prevA = rA; prevB = rB;
        maxRollExcess = Math.max(maxRollExcess, rA.step - rB.step);
      }
      assert.ok(maxExcess <= 0.001,
        `ccd wrist error exceeded analytic by ${maxExcess.toFixed(4)} m`);
      assert.ok(maxRollExcess <= 1.5 * Math.PI / 180,
        `ccd roll step exceeded analytic by ${(maxRollExcess * 180 / Math.PI).toFixed(2)} deg`);
    });
  }
}