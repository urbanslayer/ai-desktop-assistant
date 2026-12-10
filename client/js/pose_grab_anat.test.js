// node --test client/js/pose_grab_anat.test.js — the owner's limb-grab fix
// (docs/TOUCH.md): "when you hold her limbs, they bend the wrong way; they
// should only bend in natural ways — pull her leg forwards and the knee
// bends up, not backwards". Bend PLANES come from the rig's measured world
// frame (anatomicalPole), never the rest perpendicular, which degenerates
// or points sideways on A-pose / near-straight rigs. Runs on THREE rig
// variants: normal, A-pose (knees splayed / arms near-straight) and a
// MIRRORED VRM0-style rig (scene turned 180 deg: forward -z, sides swap) —
// the gates must read IDENTICAL signs on all three.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  solveTwoBoneIK, anatomicalPole, clampHipTarget, bendSideSignM, sub, dot, norm, len,
} from './ik.js';

let THREE = null;
try { THREE = await import('three'); } catch { /* devDependency missing */ }
const need = { skip: THREE ? false : 'run `npm install` in client/' };

const FWD_GATE = 0.005;      // harness tolerance (m)

// ── pure-function gates (no three) ────────────────────────────
const rigs = {
  normal: { fwd: [0, 0, 1] },
  mirrored: { fwd: [0, 0, -1] },   // VRM0-style mirrored: facing -z, +x = her right
};

for (const [name, rig] of Object.entries(rigs)) {
  test(`anatomical pole: knee forward / elbow backward on the ${name} rig`, () => {
    const { fwd } = rig;
    const up = [0, 1, 0];
    const hip = [0, 0.9, 0], foot = [0, 0.1, 0];
    const kp = anatomicalPole(sub(foot, hip), fwd, up, 'knee');
    assert.ok(dot(kp, fwd) > 0.99, `knee pole ${kp} not forward (${name})`);
    const ep = anatomicalPole(sub(foot, hip), fwd, up, 'elbow');
    assert.ok(dot(ep, fwd) < -0.99, `elbow pole ${ep} not backward (${name})`);
    // foot dragged straight FORWARD -> knee pole swings UP (leg lift)
    const lifted = anatomicalPole(sub([0, 0.89, fwd[2] * 0.5], hip), fwd, up, 'knee');
    assert.ok(lifted[1] > 0.9, `forward-drag knee pole ${lifted} not up (${name})`);
    // hand dragged straight BACK -> elbow pole drops DOWN (behind-back fold)
    const back = anatomicalPole(sub([0, 0.9, -fwd[2] * 0.5], hip), fwd, up, 'elbow');
    assert.ok(back[1] < -0.9, `backward-drag elbow pole ${back} not down (${name})`);
  });

  test(`knee solve keeps the knee IN FRONT of the hip-foot line (${name})`, () => {
    const { fwd } = rig;
    const up = [0, 1, 0];
    const hip = [0, 0.9, 0];
    const l1 = 0.42, l2 = 0.4;
    const targets = {
      down: [0, 0.1, 0],
      forward: [0, 0.25, fwd[2] * 0.3],
      'forward-up': [0, 0.55, fwd[2] * 0.3],
      backward: [0, 0.15, -fwd[2] * 0.25],
      'sideways-out': [rig === rigs.normal ? 0.3 : -0.3, 0.2, 0],
    };
    for (const [tname, T] of Object.entries(targets)) {
      const pole = anatomicalPole(sub(T, hip), fwd, up, 'knee');
      const sol = solveTwoBoneIK(hip, T, l1, l2, pole, { maxFlexDeg: 150 });
      assert.ok(sol, `no solve for ${tname}`);
      const sign = bendSideSignM(hip, sol.elbow, sol.wrist, fwd);
      assert.ok(sign >= -FWD_GATE,
        `${name}/${tname}: knee ${sign} m BEHIND hip-foot line (pole ${pole})`);
      const flex = 180 - Math.acos(Math.max(-1, Math.min(1,
        dot(norm(sub(hip, sol.elbow)), norm(sub(sol.wrist, sol.elbow))))))
        * 180 / Math.PI;
      assert.ok(flex <= 150.5 && flex >= -0.5, `${name}/${tname}: knee flex ${flex}`);
    }
  });

  test(`elbow solve keeps the elbow BEHIND the shoulder-hand line (${name})`, () => {
    const { fwd } = rig;
    const up = [0, 1, 0];
    const S = [rig === rigs.normal ? -0.18 : 0.18, 1.45, 0];
    const l1 = 0.29, l2 = 0.27;
    const targets = {
      down: [S[0], 0.9, 0],
      up: [S[0], 1.95, 0],
      forward: [S[0], 1.3, fwd[2] * 0.45],
      'across-chest': [-S[0] * 0.6, 1.35, fwd[2] * 0.1],
      behind: [S[0], 1.2, -fwd[2] * 0.35],
      'low-out': [S[0] * 2.2, 1.0, 0],
    };
    for (const [tname, T] of Object.entries(targets)) {
      const pole = anatomicalPole(sub(T, S), fwd, up, 'elbow');
      const sol = solveTwoBoneIK(S, T, l1, l2, pole, { maxFlexDeg: 145 });
      assert.ok(sol, `no solve for ${tname}`);
      const sign = bendSideSignM(S, sol.elbow, sol.wrist, fwd);
      assert.ok(sign <= FWD_GATE,
        `${name}/${tname}: elbow ${sign} m FORWARD of shoulder-hand line (pole ${pole})`);
      const flex = 180 - Math.acos(Math.max(-1, Math.min(1,
        dot(norm(sub(S, sol.elbow)), norm(sub(sol.wrist, sol.elbow))))))
        * 180 / Math.PI;
      assert.ok(flex <= 145.5 && flex >= -0.5, `${name}/${tname}: elbow flex ${flex}`);
    }
  });
}

test('hip range clamp: backward extension 30 deg, outward abduction 45 deg', () => {
  const fwd = [0, 0, 1], up = [0, 1, 0], right = [-1, 0, 0];
  const H = [0.08, 0.9, 0];
  const farBack = clampHipTarget(H, [0.08, 0.2, -0.8], fwd, up, right);
  const dBack = norm(sub(farBack, H));
  assert.ok(-dot(dBack, fwd) <= Math.sin(Math.PI / 6) + 1e-6,
    `backward extension ${-dot(dBack, fwd)} > sin30`);
  assert.ok(dBack[1] < 0, 'foot clamp flipped above the hip');
  const farOut = clampHipTarget(H, [0.9, 0.4, 0], fwd, up, right); // right leg out = -x
  const dOut = norm(sub(farOut, H));
  assert.ok(dot(dOut, right) <= Math.sin(Math.PI / 4) + 1e-6,
    `abduction ${dot(dOut, right)} > sin45`);
  // forward and up stay FREE (leg lifts)
  const fwdUp = clampHipTarget(H, [0.08, 1.1, 0.5], fwd, up, right);
  assert.ok(Math.hypot(fwdUp[0] - 0.08, fwdUp[1] - 1.1, fwdUp[2] - 0.5) < 1e-9,
    'forward-up must not be clamped');
});

test('solveTwoBoneIK maxFlexDeg stops the fold at the cap (both rigs)', () => {
  const S = [0, 0.9, 0];
  for (const maxFlex of [150, 145]) {
    // free target (chain reaches, fold under cap) + a target INSIDE the
    // min-radius shell (far "inside" — behind/above the hip) that forces
    // the cap to bind: the wrist clamps out and flex == maxFlex.
    for (const [tname, T] of [
      ['free', [0, 0.55, -0.02]],
      ['capped', [0, 0.75, -0.01]],
    ]) {
      const sol = solveTwoBoneIK(S, T, 0.42, 0.4, [0, 0, 1],
        { maxFlexDeg: maxFlex });
      const flex = 180 - Math.acos(Math.max(-1, Math.min(1,
        dot(norm(sub(S, sol.elbow)), norm(sub(sol.wrist, sol.elbow))))))
        * 180 / Math.PI;
      assert.ok(flex <= maxFlex + 0.5, `${tname} maxFlex ${maxFlex}: got ${flex}`);
      if (tname === 'capped') {
        assert.ok(flex > maxFlex - 1,
          `${tname}: cap never engaged (flex ${flex} vs maxFlex ${maxFlex})`);
      }
      // bone lengths exact at and below the cap (norm() returns a plain
      // array — .length is the ARRAY size, the metric is len())
      assert.ok(Math.abs(len(sub(sol.elbow, S)) - 0.42) < 1e-9,
        `${tname}: upper bone ${len(sub(sol.elbow, S))} != 0.42`);
      assert.ok(Math.abs(len(sub(sol.wrist, sol.elbow)) - 0.4) < 1e-9,
        `${tname}: lower bone ${len(sub(sol.wrist, sol.elbow))} != 0.4`);
    }
  }
});

// ── integration through PoseLayer (fake rigs, real three) ─────
if (THREE) {
  const { AvatarMotion } = await import('./motion.js');
  const { PoseLayer } = await import('./pose.js');

  // kneeOut: rest knees splayed outward (A-pose rigs — the old rest
  // perpendicular pointed SIDEWAYS here and the knee bent wrong);
  // straightArms: near-straight rest arms (the old pole degenerated).
  // mirrored: scene turned 180 deg — VRM0-mirror-style world (forward -z).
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

  for (const [rname, opts] of [
    ['normal', {}],
    ['apose', { kneeOut: 0.12, straightArms: true }],
    ['mirrored', { mirrored: true, kneeOut: 0.1, straightArms: true }],
  ]) {
    const fwd = opts.mirrored ? [0, 0, -1] : [0, 0, 1];
    test(`live grab gates on ${rname} rig: knee in front / elbow behind`, () => {
      const { motion, pose } = makePoseRig(opts);
      // these gates assert the ANALYTIC bend plane (elbow behind the
      // shoulder-hand line); the CCD hinge folds front/inside by contract
      pose.setSolver('analytic');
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
        assert.ok(qa, `${rname}/${tname}: no grab QA`);
        assert.ok(qa.kneeFwdM >= -FWD_GATE,
          `${rname}/${tname}: knee ${qa.kneeFwdM} m BEHIND hip-foot line`);
        assert.ok(qa.kneeFlexDeg <= 150.5 && qa.kneeFlexDeg >= -0.5,
          `${rname}/${tname}: knee flex ${qa.kneeFlexDeg}`);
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
        assert.ok(qa, `${rname}/${tname}: no grab QA`);
        assert.ok(qa.elbowFwdM <= FWD_GATE,
          `${rname}/${tname}: elbow ${qa.elbowFwdM} m FORWARD of shoulder-hand line`);
        assert.ok(qa.elbowFlexDeg <= 145.5 && qa.elbowFlexDeg >= -0.5,
          `${rname}/${tname}: elbow flex ${qa.elbowFlexDeg}`);
        pose.release('hand_r');
        sim(motion, pose, 0.6);
      }
    });
  }
}

test('_hipOutVec: outward = measured hip line, facing-invariant (regression: +z-facing rigs)', async () => {
  const { PoseLayer } = await import('./pose.js');
  const f = PoseLayer.prototype._hipOutVec;
  // VRM rigs author Left on local +x regardless of scene facing; deriving
  // outward from fwd x up flipped sign on the +z-facing sample rig and
  // silently turned the 45 deg ABDUCTION cap into an ADDUCTION cap.
  const got = f.call({ _legRest: {
    left: { hip: [0.0772, 0.909, 0.0385] }, right: { hip: [-0.0772, 0.909, 0.0385] } } });
  assert.ok(got && Math.abs(got[0] - 1) < 1e-6 && Math.abs(got[1]) < 1e-6
            && Math.abs(got[2]) < 1e-6);
  // y component is flattened out; missing rest -> null (guarded callers)
  const tilt = f.call({ _legRest: {
    left: { hip: [0.05, 1.1, 0.03] }, right: { hip: [0.05, 0.7, -0.03] } } });
  assert.ok(tilt && Math.abs(tilt[1]) < 1e-9);
  assert.equal(f.call({ _legRest: null }), null);
});
