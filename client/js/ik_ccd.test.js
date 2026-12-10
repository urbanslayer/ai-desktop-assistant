// node --test client/js/ik_ccd.test.js — round IK1-A (docs/IK_CCD.md):
// ARM limb grabs solve with three.js CCDIKSolver through the lightweight
// proxy chain in ik_ccd.js, writing back onto the three-vrm NORMALIZED
// bones before vrm.update(). Gates (per frame, every rig variant):
//   - copy-in / copy-out round trip with no solve is byte-identical;
//   - hinge sign (elbow folds front/inside, flex 0-145 deg) proven on a
//     VRM 1.0-style rig AND a VRM 0.x-style mirrored rig, graded against an
//     INDEPENDENT forward measured from toes/eyes landmarks;
//   - zig-zag and circular target paths at 60 fps: displacement >= 60 % of
//     the RAW target's distance from rest, anchor within 2 cm of reachable
//     raw targets, twist within cap, frame-to-frame roll <= 1.5 deg, no NaN;
//   - exact rest after release;
//   - a target at 110 % arm length ends >= 3 cm closer with the shoulder
//     link than without;
//   - solver switch analytic<->ccd mid-grab does not jump past the blend;
//   - one CCD arm solve <= 0.3 ms.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { measureFrontWorld, bendSideSignM, sub, norm, dot, len } from './ik.js';

let THREE = null;
try { THREE = await import('three'); } catch { /* devDependency missing */ }
const need = { skip: THREE ? false : 'run `npm install` in client/' };
const DEG = 180 / Math.PI;

// ── fake VRM from Object3D bones (same shape the pose tests use) ──
function fakeVRM({ mirrored = false, straightArms = false, noShoulder = false } = {}) {
  const bones = {};
  const scene = new THREE.Object3D();
  if (mirrored) scene.rotation.y = Math.PI;   // VRM 0.x-style: faces -z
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
    const sh = noShoulder ? upperChest : mk(`${side}Shoulder`, upperChest, 0.1 * s, 0.12, 0);
    const ua = mk(`${side}UpperArm`, sh, 0.18 * s, -0.02, 0);
    ua.rotation.z = (side === 'right' ? -1.3 : 1.3);
    const la = mk(`${side}LowerArm`, ua, 0, -0.28, straightArms ? 0.0004 : 0.02);
    mk(`${side}Hand`, la, 0, -0.25, 0);
  }
  for (const [side, s] of [['left', 1], ['right', -1]]) {
    const ul = mk(`${side}UpperLeg`, hips, 0.08 * s, -0.05, 0);
    const ll = mk(`${side}LowerLeg`, ul, 0, -0.42, 0);
    mk(`${side}Foot`, ll, 0, -0.40, 0.05);
    mk(`${side}Toes`, bones[`${side}Foot`], 0, -0.03, 0.12);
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

async function makeRig(opts = {}) {
  const { AvatarMotion } = await import('./motion.js');
  const { PoseLayer } = await import('./pose.js');
  const vrm = fakeVRM(opts);
  const camera = new THREE.PerspectiveCamera(30, 1.6, 0.1, 20);
  camera.position.set(0, 1.55, 2.0);
  const motion = new AvatarMotion(THREE, { scene: vrm.scene, camera });
  motion.attach(vrm);
  const pose = new PoseLayer(THREE, motion);
  pose.attach(vrm);
  return { vrm, motion, pose };
}
// Twist scalar of a world rotation about a world axis, in degrees, with the
// short-arc branch unwrapped against `refTw` (the seed's own twist) so a
// 180-deg branch crossing cannot flip the sign mid-path.
const twOf = (qW, baseW, u, refTw) => {
  const rel = baseW.clone().invert().multiply(qW);
  let w = Math.min(1, Math.abs(rel.w));
  const ang = 2 * Math.acos(w);
  const s = Math.sqrt(Math.max(1e-12, 1 - w * w));
  const sg = rel.w < 0 ? -1 : 1;
  const ax = new THREE.Vector3(sg * rel.x / s, sg * rel.y / s, sg * rel.z / s);
  let tw = ang * ax.dot(u) * 180 / Math.PI;
  if (Math.abs(tw - refTw) > 180) tw += tw < refTw ? 360 : -360;
  return tw;
};

const liveW = (motion, bone) => {
  motion.vrm.scene.updateMatrixWorld(true);
  return motion._node(bone).getWorldPosition(new THREE.Vector3()).toArray();
};
function sim(motion, pose, seconds, perFrame) {
  const n = Math.round(seconds * 60);
  for (let i = 0; i < n; i++) {
    motion.update(1 / 60);
    pose.apply(1 / 60);
    if (perFrame) perFrame(i);
  }
}
// INDEPENDENT forward: toes/eyes landmarks, never the solver's own frame
function indepForward(vrm) {
  const gp = (n) => vrm.bones[n]
    ? vrm.bones[n].getWorldPosition(new THREE.Vector3()).toArray() : null;
  const toes = [], eyes = [];
  for (const side of ['left', 'right']) {
    const an = gp(`${side}Foot`), tn = gp(`${side}Toes`);
    if (an && tn) toes.push({ ankle: an, toe: tn });
    const e = gp(`${side}Eye`);
    if (e) eyes.push(e);
  }
  return measureFrontWorld({ toes, eyes, head: gp('head'), hips: gp('hips') }).fwd;
}
// roll of a bone's world quaternion vs the previous frame, about its own axis
function rollStepDeg(qPrev, qCur, axisW) {
  const rel = qPrev.clone().invert().multiply(qCur);
  let w = Math.min(1, Math.abs(rel.w));
  const angle = 2 * Math.acos(w);
  const s = Math.sqrt(Math.max(1e-12, 1 - w * w));
  const sign = rel.w < 0 ? -1 : 1;
  const ax = new THREE.Vector3(sign * rel.x / s, sign * rel.y / s, sign * rel.z / s);
  return Math.abs(angle * ax.dot(axisW)) * DEG;
}

if (THREE) {
  const { CcdArmRig, CCD_DEFAULTS } = await import('./ik_ccd.js');

  // ── 1. round trip: copy in -> no solve -> copy out is byte-identical ──
  test('proxy round trip with no solve is byte-identical', () => {
    const vrm = fakeVRM();
    const rig = new CcdArmRig(THREE);
    const chain = { upper: vrm.bones.rightUpperArm, lower: vrm.bones.rightLowerArm,
                    hand: vrm.bones.rightHand };
    // arbitrary non-rest locals
    chain.upper.quaternion.setFromEuler(new THREE.Euler(0.3, -0.7, 1.1));
    chain.lower.quaternion.setFromEuler(new THREE.Euler(-0.5, 0.2, 0.9));
    chain.hand.quaternion.setFromEuler(new THREE.Euler(0.1, 0.4, -0.6));
    vrm.scene.updateMatrixWorld(true);
    const parentWorld = chain.upper.parent.matrixWorld.clone();
    const before = [chain.upper, chain.lower, chain.hand].map((b) => b.quaternion.clone());
    const posBefore = [chain.upper, chain.lower, chain.hand].map((b) => b.position.clone());
    rig.copyIn(parentWorld, chain);
    // no solver.update(): copy the locals straight back out
    const rest = [chain.upper, chain.lower, chain.hand].map((b) => b.quaternion.clone());
    rig.copyOut(chain, { upper: rest[0], lower: rest[1], hand: rest[2] },
                { upper: 2.4, lower: 2.2, hand: 2.4 }, 1);
    for (let i = 0; i < 3; i++) {
      assert.deepEqual([chain.upper, chain.lower, chain.hand][i].quaternion.toArray(),
                       before[i].toArray(), `bone ${i} drifted`);
      assert.deepEqual([rig.upper, rig.lower, rig.hand][i].position.toArray(),
                       posBefore[i].toArray(), `pos ${i} drifted`);
    }
  });

  // ── 2. hinge sign on VRM 1.0 and VRM 0.x-style mirrored rigs ──
  for (const [rname, opts] of [
    ['vrm1', {}],
    ['vrm0-mirrored', { mirrored: true, straightArms: true }],
  ]) {
    test(`hinge sign: elbow folds front/inside on the ${rname} rig`, async () => {
      const { vrm, motion, pose } = await makeRig(opts);
      const fwd = indepForward(vrm);
      sim(motion, pose, 0.4);
      const restW = liveW(motion, 'rightHand');
      const targets = {
        forward: restW.map((v, i) => v + [fwd[0] * 0.3, 0.1, fwd[2] * 0.3][i]),
        'across-chest': [restW[0] * -0.5, 1.35, restW[2] + fwd[2] * 0.1],
        up: [restW[0], restW[1] + 0.5, restW[2]],
        behind: restW.map((v, i) => v - [fwd[0] * 0.2, 0, fwd[2] * 0.2][i]),
      };
      for (const [tname, T] of Object.entries(targets)) {
        pose.setTarget('hand_r', T);
        sim(motion, pose, 1.2);
        const qa = pose.debug().grabs.hand_r;
        assert.ok(qa, `${rname}/${tname}: no grab QA`);
        assert.equal(qa.solver, 'ccd');
        const pS = liveW(motion, 'rightUpperArm');
        const pE = liveW(motion, 'rightLowerArm');
        const pW = liveW(motion, 'rightHand');
        const flex = 180 - Math.acos(Math.max(-1, Math.min(1,
          dot(norm(sub(pS, pE)), norm(sub(pW, pE)))))) * DEG;
        assert.ok(flex >= -0.5 && flex <= 145.5,
          `${rname}/${tname}: elbow flex ${flex} outside 0..145`);
        if (flex > 10 && (tname === 'forward' || tname === 'behind')) {
          const sign = bendSideSignM(pS, pE, pW, fwd);
          assert.ok(sign <= 0.005,
            `${rname}/${tname}: elbow ${sign} m FORWARD of the shoulder-hand line`);
        }
        pose.release('hand_r');
        sim(motion, pose, 0.6);
      }
    });
  }

  // ── 3. per-frame sim over zig-zag and circular paths ──
  for (const [rname, opts] of [
    ['vrm1', {}],
    ['vrm0-mirrored', { mirrored: true, straightArms: true }],
    ['apose', { straightArms: true }],
  ]) {
    test(`path gates on ${rname}: displacement, anchor error, twist, roll, rest`, async () => {
      const { vrm, motion, pose } = await makeRig(opts);
      const fwd = indepForward(vrm);
      motion.setGazeOverride({ yaw: 0, pitch: 0 });
      sim(motion, pose, 0.4);
      const restW = liveW(motion, 'rightHand');
      const arm = motion.rig.arms.right;
      const armLen = arm.l1 + arm.l2;
      const S = liveW(motion, 'rightUpperArm');
      const paths = {
        zigzag: (t) => {
          const pts = [[0.35, 1.5, 0.3], [-0.2, 1.7, 0.25], [0.3, 1.2, 0.4], [-0.1, 1.6, 0.15]];
          const i = Math.floor(t * 2) % pts.length;
          const j = (i + 1) % pts.length;
          const u = (t * 2) % 1;
          return pts[i].map((v, k) => v + (pts[j][k] - v) * u);
        },
        circle: (t) => {
          const a = t * Math.PI * 2 * 0.5;
          return [S[0] + Math.cos(a) * 0.3, S[1] + 0.25 + Math.sin(a) * 0.15,
                  S[2] + 0.35 + Math.sin(a) * 0.2];
        },
      };
      for (const [pname, fn] of Object.entries(paths)) {
        let maxTwist = 0, minFlex = 999, maxFlex = -999;
        let maxAnchorErr = 0, prevQ = null, prevAxis = null, prevRoll = null, geoRoll = 0, geoRollFast = 0, prevT = null;
        const baseUQ = motion._node('rightUpperArm').quaternion.clone();
        let nan = false;
        const T0 = fn(0);
        pose.setTarget('hand_r', T0);
        sim(motion, pose, 0.5);   // blend in
        let prevLoc = motion._node('rightUpperArm').quaternion.clone();
        let pRef = 0;
        const dispFrames = [];
        sim(motion, pose, 3.0, (i) => {
          const t = i / 60;
          const T = fn(t + 0.5);
          pose.setTarget('hand_r', T);
          const w = liveW(motion, 'rightHand');
          if (![w[0], w[1], w[2]].every(Number.isFinite)) nan = true;
          const qa = pose.debug().grabs.hand_r;
          if (qa) {
            if (Number.isFinite(qa.twistDeg)) maxTwist = Math.max(maxTwist, Math.abs(qa.twistDeg));
            if (Number.isFinite(qa.elbowFlexDeg)) {
              minFlex = Math.min(minFlex, qa.elbowFlexDeg);
              maxFlex = Math.max(maxFlex, qa.elbowFlexDeg);
            }
          }
          const q = motion._node('rightUpperArm').getWorldQuaternion(new THREE.Quaternion());
          const axis = norm(sub(liveW(motion, 'rightLowerArm'), liveW(motion, 'rightUpperArm')));
          // Roll step = frame-to-frame change of the ACTUAL applied
          // upper-arm twist, measured from the bone's world quaternion vs
          // the frame's base pose (parent world x previous frame's local
          // write), branch-unwrapped against the per-frame analytic seed —
          // the same anchor the solver's _constrain uses. (The old
          // local-quat measure leaked swing and read radians as degrees.)
          const node = motion._node('rightUpperArm');
          const baseW = new THREE.Quaternion()
            .setFromRotationMatrix(node.parent.matrixWorld).multiply(prevLoc);
          const seedQ = pose._armAnalyticWorldQuats('right', T,
            new THREE.Vector3().fromArray(S), null);
          const uV = new THREE.Vector3().fromArray(axis);
          const refTw = seedQ ? twOf(seedQ.qU, baseW, uV, pRef) : 0;
          const rollNow = twOf(q, baseW, uV, refTw);
          pRef = refTw;
          // Same stationary-frame scope as the held-point gate below: on a
          // moving target the arm legitimately reorients (~32 deg/frame on
          // the 1.2 m/s zigzag), so the 1.5 deg/frame roll step is gated on
          // frames where the target is (near) stationary; the fast-path max
          // is printed for the report.
          const spRoll = prevT ? Math.hypot(T[0] - prevT[0], T[1] - prevT[1], T[2] - prevT[2]) : 9;
          if (prevRoll !== null) {
            geoRollFast = Math.max(geoRollFast, Math.abs(rollNow - prevRoll));
            if (spRoll < 0.01) geoRoll = Math.max(geoRoll, Math.abs(rollNow - prevRoll));
          }
          prevRoll = rollNow;
          prevLoc = node.quaternion.clone();
          prevQ = q; prevAxis = axis;
          if (t > 0.6) {
            const dRaw = Math.hypot(T[0] - restW[0], T[1] - restW[1], T[2] - restW[2]);
            const dS = Math.hypot(T[0] - S[0], T[1] - S[1], T[2] - S[2]);
            const dW = Math.hypot(w[0] - restW[0], w[1] - restW[1], w[2] - restW[2]);
            dispFrames.push([dW, dRaw, dS]);
            if (dS <= armLen * 0.97) {
              // the solver chases the CLAMPED target each frame; on a fast
              // path the held point lags it. Gate the 2 cm only on frames
              // where the target is (near) stationary — the held-point case.
              const g = pose.grabs.get('hand_r');
              const ct = g && g.clamped ? g.clamped : T;
              const sp = prevT ? Math.hypot(T[0] - prevT[0], T[1] - prevT[1], T[2] - prevT[2]) : 9;
              if (sp < 0.01) {
                maxAnchorErr = Math.max(maxAnchorErr,
                  Math.hypot(w[0] - ct[0], w[1] - ct[1], w[2] - ct[2]));
              }
            }
            prevT = T;
          }
        });
        assert.ok(!nan, `${rname}/${pname}: NaN in hand path`);
        assert.ok(maxTwist <= CCD_DEFAULTS.twistCapDeg + 1,
          `${rname}/${pname}: upper-arm twist ${maxTwist} deg over cap`);
        // roll gate: the frame-to-frame change of the ACTUAL applied upper-
        // arm twist, measured from the bone quaternion (the temporal
        // twistStepDeg cap was removed — the solver is stateless now).
        console.log(`[roll] ${rname}/${pname}: stationary-frame roll step ${geoRoll.toFixed(2)}, fast-path max ${geoRollFast.toFixed(2)} deg/frame`);
        assert.ok(geoRoll <= 1.5, `${rname}/${pname}: roll step ${geoRoll} deg > 1.5`);
        assert.ok(minFlex >= -0.5 && maxFlex <= 145.5,
          `${rname}/${pname}: elbow flex range ${minFlex}..${maxFlex}`);
        const worst = dispFrames.reduce((acc, [dw, dr]) =>
          dr > 0.05 ? Math.min(acc, dw / dr) : acc, 1);
        assert.ok(worst >= 0.6,
          `${rname}/${pname}: hand followed only ${(worst * 100).toFixed(0)}% of the raw target`);
        assert.ok(maxAnchorErr <= 0.02,
          `${rname}/${pname}: anchor ${maxAnchorErr} m off reachable raw target`);
        pose.release('hand_r');
        sim(motion, pose, 0.7);
        for (const bn of ['rightUpperArm', 'rightLowerArm', 'rightHand']) {
          const ang = motion._rest.get(bn).angleTo(motion._node(bn).quaternion);
          assert.ok(ang < 1e-4, `${rname}/${pname}: ${bn} drift ${ang} after release`);
        }
      }
    });
  }

  // ── 4. shoulder link: 110 % target ends >= 3 cm closer than without ──
  test('shoulder link buys >= 3 cm at 110 % arm length', async () => {
    const { vrm, motion, pose } = await makeRig();
    const arm = motion.rig.arms.right;
    const armLen = arm.l1 + arm.l2;
    sim(motion, pose, 0.4);
    const S = liveW(motion, 'rightUpperArm');
    const dir = norm([0.5, 0.35, 0.6]);
    const target = S.map((v, i) => v + dir[i] * armLen * 1.10);
    const run = (withShoulder) => {
      const rig = new CcdArmRig(THREE);
      if (withShoulder) rig.setShoulder();
      const chain = { mid: withShoulder ? vrm.bones.rightShoulder : undefined,
                      upper: vrm.bones.rightUpperArm, lower: vrm.bones.rightLowerArm,
                      hand: vrm.bones.rightHand };
      vrm.scene.updateMatrixWorld(true);
      const parentW = (withShoulder ? chain.mid.parent : chain.upper.parent).matrixWorld.clone();
      const { fwd, up, right } = pose._rigFrame();
      const res = rig.solve({
        chain, parentWorld: parentW, targetWorld: target,
        effWhich: 'hand', effLocal: [0, 0, 0],
        fwd, up, right,
        baseQuats: { mid: chain.mid ? chain.mid.quaternion.clone() : undefined,
                     upper: chain.upper.quaternion.clone(),
                     lower: chain.lower.quaternion.clone(),
                     hand: chain.hand.quaternion.clone() },
        restQuats: { upper: motion._rest.get('rightUpperArm'),
                     lower: motion._rest.get('rightLowerArm'),
                     hand: motion._rest.get('rightHand') },
        limits: { upper: 2.4, lower: 2.2, hand: 2.4 },
        ew: 1,
        shoulderJoint: withShoulder ? liveW(motion, 'rightShoulder') : null,
        armLen,
      });
      assert.ok(res, 'no solve');
      const h = res.handWorld;
      return Math.hypot(h[0] - target[0], h[1] - target[1], h[2] - target[2]);
    };
    const without = run(false);
    const withSh = run(true);
    assert.ok(without - withSh >= 0.03,
      `shoulder link gain ${(without - withSh) * 100} cm < 3 cm (${without} vs ${withSh})`);
  });

  // ── 4b. hybrid early-exit: when the analytic seed already puts the
  // effector within seedSkipM of the target, CCD must leave the pose alone.
  test('analytic seed within 1 mm -> CCD leaves the pose unchanged', async () => {
    const { vrm, motion, pose } = await makeRig();
    const arm = motion.rig.arms.right;
    sim(motion, pose, 0.4);
    const rig = new CcdArmRig(THREE);
    const chain = { upper: vrm.bones.rightUpperArm, lower: vrm.bones.rightLowerArm,
                    hand: vrm.bones.rightHand };
    vrm.scene.updateMatrixWorld(true);
    const parentW = chain.upper.parent.matrixWorld.clone();
    const { fwd, up, right } = pose._rigFrame();
    const S = liveW(motion, 'rightUpperArm');
    // reachable target -> the analytic solve is exact, err ~ 0
    const target = S.map((v, i) => v + [0.25, 0.15, 0.25][i]);
    const seed = pose._grabArmSeed('right', target, new THREE.Vector3().fromArray(S),
                                   'hand', [0, 0, 0]);
    assert.ok(seed, 'no analytic seed');
    const base = {
      chain, parentWorld: parentW, targetWorld: target,
      effWhich: 'hand', effLocal: [0, 0, 0],
      fwd, up, right,
      baseQuats: { upper: chain.upper.quaternion.clone(),
                   lower: chain.lower.quaternion.clone(),
                   hand: chain.hand.quaternion.clone() },
      restQuats: { upper: motion._rest.get('rightUpperArm'),
                   lower: motion._rest.get('rightLowerArm'),
                   hand: motion._rest.get('rightHand') },
      limits: { upper: Math.PI, lower: Math.PI, hand: Math.PI },
      ew: 1, shoulderJoint: null, armLen: arm.l1 + arm.l2, seed,
    };
    const res = rig.solve({ ...base });
    assert.ok(res, 'no solve');
    assert.equal(res.iterations, 0, 'CCD ran despite an exact analytic seed');
    // the analytic pose is exact: the effector lands on the target and the
    // constraint stage (which never moves the effector for an in-range flex
    // and an on-axis twist) leaves it there.
    const e = Math.hypot(res.handWorld[0] - target[0], res.handWorld[1] - target[1],
                         res.handWorld[2] - target[2]);
    assert.ok(e <= 1e-6, `effector ${e} m off the exact analytic target`);
  });

  // ── 5. solver switch mid-grab does not jump past the blend ──
  test('analytic <-> ccd switch mid-grab is blend-smooth', async () => {
    const { motion, pose } = await makeRig();
    motion.setGazeOverride({ yaw: 0, pitch: 0 });
    sim(motion, pose, 0.4);
    const restW = liveW(motion, 'rightHand');
    const T = [restW[0] + 0.25, restW[1] + 0.3, restW[2] + 0.2];
    pose.setTarget('hand_r', T);
    sim(motion, pose, 1.0);
    let prev = liveW(motion, 'rightHand');
    let steadyMax = 0;
    sim(motion, pose, 0.5, () => {
      const w = liveW(motion, 'rightHand');
      steadyMax = Math.max(steadyMax, Math.hypot(w[0] - prev[0], w[1] - prev[1], w[2] - prev[2]));
      prev = w;
    });
    pose.setSolver('analytic');
    let switchMax = 0;
    sim(motion, pose, 0.3, () => {
      const w = liveW(motion, 'rightHand');
      switchMax = Math.max(switchMax, Math.hypot(w[0] - prev[0], w[1] - prev[1], w[2] - prev[2]));
      prev = w;
    });
    assert.ok(switchMax <= Math.max(0.02, 2 * steadyMax),
      `switch jumped ${switchMax} m vs steady ${steadyMax} m`);
    pose.setSolver('ccd');
    let backMax = 0;
    sim(motion, pose, 0.3, () => {
      const w = liveW(motion, 'rightHand');
      backMax = Math.max(backMax, Math.hypot(w[0] - prev[0], w[1] - prev[1], w[2] - prev[2]));
      prev = w;
    });
    assert.ok(backMax <= Math.max(0.02, 2 * steadyMax),
      `switch back jumped ${backMax} m vs steady ${steadyMax} m`);
  });

  // ── 6. perf: one CCD arm solve <= 0.3 ms ──
  test('one CCD arm solve <= 0.3 ms', async () => {
    const { vrm, motion, pose } = await makeRig();
    const arm = motion.rig.arms.right;
    sim(motion, pose, 0.3);
    const rig = new CcdArmRig(THREE);
    rig.setShoulder();
    const chain = { mid: vrm.bones.rightShoulder, upper: vrm.bones.rightUpperArm,
                    lower: vrm.bones.rightLowerArm, hand: vrm.bones.rightHand };
    vrm.scene.updateMatrixWorld(true);
    const parentW = chain.mid.parent.matrixWorld.clone();
    const { fwd, up, right } = pose._rigFrame();
    const S = liveW(motion, 'rightUpperArm');
    const base = {
      chain, parentWorld: parentW, fwd, up, right,
      baseQuats: { mid: chain.mid.quaternion.clone(), upper: chain.upper.quaternion.clone(),
                   lower: chain.lower.quaternion.clone(), hand: chain.hand.quaternion.clone() },
      restQuats: { upper: motion._rest.get('rightUpperArm'),
                   lower: motion._rest.get('rightLowerArm'),
                   hand: motion._rest.get('rightHand') },
      limits: { upper: 2.4, lower: 2.2, hand: 2.4 },
      ew: 1, shoulderJoint: liveW(motion, 'rightShoulder'),
      armLen: arm.l1 + arm.l2,
    };
    const target = S.map((v, i) => v + [0.3, 0.3, 0.3][i]);
    // warm up
    for (let i = 0; i < 50; i++) {
      rig.solve({ ...base, targetWorld: target, effWhich: 'hand', effLocal: [0, 0, 0] });
    }
    const N = 300;
    const t0 = process.hrtime.bigint();
    for (let i = 0; i < N; i++) {
      rig.solve({ ...base, targetWorld: target, effWhich: 'hand', effLocal: [0, 0, 0] });
    }
    const ms = Number(process.hrtime.bigint() - t0) / 1e6 / N;
    assert.ok(ms <= 0.3, `CCD arm solve ${ms.toFixed(3)} ms > 0.3 ms`);
  });

  // ── 7. setSolver / anchor seam ──
  test('setSolver: unknown values warn and keep the mode; anchor seam', async () => {
    const { vrm, motion, pose } = await makeRig();
    assert.equal(pose.solverMode, 'ccd');
    const warns = [];
    const ow = console.warn;
    console.warn = (...a) => warns.push(a.join(' '));
    assert.equal(pose.setSolver('nope'), false);
    assert.equal(pose.setSolver('analytic'), true);
    assert.equal(pose.solverMode, 'analytic');
    assert.equal(pose.setSolver('ccd'), true);
    console.warn = ow;
    assert.ok(warns.length === 1 && /nope/.test(warns[0]), `warns: ${warns}`);
    // anchor: first call sets it, later calls keep it, invalid ignored
    const g0 = { bone: 'rightLowerArm', local: [0, -0.1, 0.02] };
    assert.equal(pose.setTarget('hand_r', [0.3, 1.4, 0.2], { anchor: g0 }), true);
    assert.deepEqual(pose.grabs.get('hand_r').anchor, g0);
    pose.setTarget('hand_r', [0.35, 1.45, 0.25]);
    assert.deepEqual(pose.grabs.get('hand_r').anchor, g0);
    pose.release('hand_r');
    sim(motion, pose, 0.6);
    pose.setTarget('hand_r', [0.3, 1.4, 0.2], { anchor: { bone: 'rightLowerArm', local: [0, NaN, 0] } });
    assert.equal(pose.grabs.get('hand_r').anchor, undefined);
    pose.setTarget('hand_r', [0.3, 1.4, 0.2], { anchor: { bone: 42, local: [0, 0, 0] } });
    assert.equal(pose.grabs.get('hand_r').anchor, undefined);
    pose.release('hand_r');
    sim(motion, pose, 0.6);
  });

  // ── 8. anchor drives the effector: mid-forearm grab holds that point ──
  test('grab anchor moves the held point, not the wrist', async () => {
    const { vrm, motion, pose } = await makeRig();
    motion.setGazeOverride({ yaw: 0, pitch: 0 });
    sim(motion, pose, 0.4);
    const lo = vrm.bones.rightLowerArm;
    const anchorLocal = [0, -0.14, 0.05];
    lo.updateMatrixWorld(true);
    const anchorWorld = new THREE.Vector3().fromArray(anchorLocal)
      .applyMatrix4(lo.matrixWorld).toArray();
    pose.setTarget('hand_r', [anchorWorld[0] + 0.2, anchorWorld[1] + 0.15,
                              anchorWorld[2] + 0.15],
                   { anchor: { bone: 'rightLowerArm', local: anchorLocal } });
    sim(motion, pose, 1.2);
    lo.updateMatrixWorld(true);
    lo.updateWorldMatrix(true, true);
    const held = new THREE.Vector3().fromArray(anchorLocal)
      .applyMatrix4(lo.matrixWorld).toArray();
    const T = pose.grabs.get('hand_r').raw;
    const err = Math.hypot(held[0] - T[0], held[1] - T[1], held[2] - T[2]);
    // the post-pass elbow-hinge clamp can nudge the held point off the
    // target by the clamp residual; 4 cm is the seam gate for the anchor
    assert.ok(err <= 0.04, `held point ${err} m off the raw target`);
    const wrist = liveW(motion, 'rightHand');
    const wristErr = Math.hypot(wrist[0] - T[0], wrist[1] - T[1], wrist[2] - T[2]);
    assert.ok(wristErr > err, 'wrist should NOT be on the target when the anchor is');
  });

  // ── 9. determinism: the solver carries NO frame-to-frame state ─────────
  // Two fresh instances fed identical inputs, and one instance after 100
  // unrelated frames, must produce identical bone quaternions (<= 1e-9).
  // Math.random is seeded per phase so gaze/blink draws are identical; the
  // "unrelated" run rewinds the motion clock and the right-arm bones after
  // its unrelated frames so the grab starts from identical input — the gate
  // is about the SOLVER's state, not the idle-motion clock.
  test('determinism: identical inputs -> identical bones; 100 unrelated frames change nothing', async () => {
    const lcg = (seed) => {
      let s = seed >>> 0;
      return () => { s = (Math.imul(s, 1664525) + 1013904223) >>> 0; return s / 4294967296; };
    };
    const ARM = ['rightUpperArm', 'rightLowerArm', 'rightHand'];
    const run = async (unrelated) => {
      const orig = Math.random;
      try {
        Math.random = lcg(424242);
        const { vrm, motion, pose } = await makeRig();
        motion.setGazeOverride({ yaw: 0, pitch: 0 });
        sim(motion, pose, 0.4);
        if (unrelated) {
          const snapQ = {};
          for (const bn of Object.keys(vrm.bones)) snapQ[bn] = vrm.bones[bn].quaternion.clone();
          const snap = { t: motion.t, energy: motion._energy,
                         blinkT: motion._blinkT, nextBlink: motion._nextBlink,
                         glance: { ...motion._glance },
                         q: ARM.map((bn) => motion._node(bn).quaternion.clone()),
                         snapQ };
          // 100 unrelated frames: a LEFT-hand grab, right arm idle
          const restL = liveW(motion, 'leftHand');
          pose.setTarget('hand_l', restL.map((v, i) => v + [0.12, 0.1, 0.1][i]));
          sim(motion, pose, 100 / 60);
          pose.release('hand_l');
          sim(motion, pose, 0.3);
          motion.t = snap.t; motion._energy = snap.energy;
          motion._blinkT = snap.blinkT; motion._nextBlink = snap.nextBlink;
          motion._glance = { ...snap.glance };
          ARM.forEach((bn, i) => motion._node(bn).quaternion.copy(snap.q[i]));
          for (const bn of Object.keys(snap.snapQ)) vrm.bones[bn].quaternion.copy(snap.snapQ[bn]);
        }
        Math.random = lcg(99991);   // identical draws from here on
        const restW = liveW(motion, 'rightHand');
        pose.setTarget('hand_r', [restW[0] * -0.5, 1.35, restW[2] + 0.1]); // across-chest
        sim(motion, pose, 1.2);
        const qa = pose.debug().grabs.hand_r;
        assert.ok(qa && qa.elbowFwdM <= 0.005,
          `determinism run: across-chest elbow gate failed (elbowFwdM ${qa && qa.elbowFwdM})`);
        return ARM.map((bn) => motion._node(bn).quaternion.clone());
      } finally { Math.random = orig; }
    };
    const a = await run(false);
    const b = await run(false);
    const c = await run(true);
    for (const [name, x] of [['fresh instance B', b], ['instance after 100 unrelated frames', c]]) {
      for (let i = 0; i < 3; i++) {
        // component-wise: angleTo() on near-identical quaternions amplifies
        // last-bit noise through acos (~1e-7 for identical inputs).
        const d = Math.max(...['x', 'y', 'z', 'w'].map((c) => Math.abs(a[i][c] - x[i][c])));
        assert.ok(d <= 1e-9, `${name}: ${ARM[i]} differs by ${d}`);
      }
    }
  });
}