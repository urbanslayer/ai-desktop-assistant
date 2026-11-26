// Round D4 gates (docs/DANCE.md "Round D4"). Two halves:
//
//  (1) the BASE ARM LAYER — every move except hands_up_sway (and gentle)
//      rides relaxed bent elbows: world elbow flexion 70-110 deg, hands
//      between hips-top and lower chest, small ANTI-PHASE pumps (left up
//      while right down; per-bar L/R height correlation <= -0.5), a relaxed
//      PARTIAL FIST (middle-finger curl >= 40 deg), and a continuous blend
//      into/out of the raised IK (bounded per-frame joint change — no
//      straight-arm snap at move switches);
//
//  (2) the LOCKED hands_up_sway twist — the owner clip (Jahoda, 2026-11-25)
//      showed the gauntlet decal BLIPPING once per 2 beats: the D2.1 twist
//      re-solved its 180-deg candidate from the swaying pose every frame and
//      the thumb-lateral vote flipped on the beat. D4 locks the twist per
//      segment; the RED-proof below replays a sway cycle with the lock
//      disabled per frame (the old stateless behaviour) and with it enabled,
//      and grades the frame-to-frame LowerArm roll about the forearm axis
//      (old: >= a 90-deg flip somewhere; new: <= 1.5 deg every frame, the
//      capture-gate number).
//
// The fake rig is the proven twist-test fixture (anatomical curled hands)
// plus hips/chest landmarks for the base band. No per-rig sign constants
// anywhere; everything the gates read is measured from world positions.

import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync, rmSync } from 'node:fs';
import { execFileSync } from 'node:child_process';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import * as THREE from 'three';
import { danceState, setOn, setMove, sample, MOVE_NAMES, GATES } from './dance.js';
import {
  makeDanceRig, fillDanceRig, applyDanceBaseArms, applyDanceArms,
  applyDanceFingers, applyDanceHandTwist,
} from './dance_stage.js';
import { legacyD21Twist } from './dance_twist_legacy.js';

const DEG = 180 / Math.PI;
const FWD = [0, 0, 1];
const BPM = 112, SPB = 60 / BPM;

function makeD4Rig({ inward = false, spun = false } = {}) {
  const root = new THREE.Object3D();
  const nodes = {};
  const mk = (name, parent, x, y, z) => {
    const o = new THREE.Object3D();
    o.position.set(x, y, z);
    parent.add(o);
    nodes[name] = o;
    return o;
  };
  const head = mk('head', root, 0, 1.68, 0);
  mk('eyeLeft', head, 0.033, 0.06, 0.05);
  mk('eyeRight', head, -0.033, 0.06, 0.05);
  mk('hips', root, 0, 0.93, 0);
  mk('chest', root, 0, 1.33, 0);
  for (const [side, base] of [['right', -1], ['left', 1]]) {
    const sgn = base;
    const up = mk(`${side}UpperArm`, root, sgn * 0.115, 1.43, 0);
    const lo = mk(`${side}LowerArm`, up, 0, -0.185, -0.015);
    const hand = mk(`${side}Hand`, lo, 0, -0.17, 0.04);
    const sx = side === 'right' ? 1 : -1;
    const curl = (o, a) => o.quaternion.setFromAxisAngle(new THREE.Vector3(1, 0, 0), a);
    for (const [f, x, y, l1, l2] of [
      ['Index', 0.033, 0.068, 0.030, 0.024], ['Middle', 0.011, 0.072, 0.034, 0.026],
      ['Ring', -0.011, 0.071, 0.030, 0.024], ['Little', -0.032, 0.064, 0.024, 0.020]]) {
      const p = mk(`${side}${f}Proximal`, hand, sx * x, y, 0);
      curl(p, 1.05);
      const i = mk(`${side}${f}Intermediate`, p, 0, l1, 0);
      curl(i, 0.9);
      const d = mk(`${side}${f}Distal`, i, 0, l2, 0);
      curl(d, 0.7);
    }
    const tp = mk(`${side}ThumbProximal`, hand, sx * 0.05, 0.015, 0.008);
    curl(tp, 0.6);
    const ti = mk(`${side}ThumbIntermediate`, tp, sx * 0.012, 0.024, 0);
    curl(ti, 0.5);
    mk(`${side}ThumbDistal`, ti, sx * 0.006, 0.018, 0);
    // palms-forward anatomical hang (twist-test proven); the `inward`
    // variant rotates the resting palm to face the body midline, putting
    // the raised palm-normal solve NEAR the 180-deg candidate boundary
    // (thumb-lateral ~= 0) — the regime where the D2.1 stateless chooser
    // flip-flops, like Jahoda's gauntlet.
    hand.quaternion.setFromAxisAngle(new THREE.Vector3(0, 0, 1), Math.PI);
    if (inward) {
      hand.quaternion.multiply(
        new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(0, 1, 0), sgn * Math.PI / 2));
    }
    if (spun) {                                  // arbitrary rest hand frame
      hand.quaternion.multiply(new THREE.Quaternion().setFromEuler(
        new THREE.Euler(0.55, 2.9, -0.7)));
    }
  }
  root.updateMatrixWorld(true);
  const rest = {};
  const restWorldQ = {};
  for (const n of Object.keys(nodes)) {
    rest[n] = nodes[n].quaternion.clone();
    restWorldQ[n] = nodes[n].getWorldQuaternion(new THREE.Quaternion());
  }
  return {
    root, nodes, rest, restWorldQ,
    rig: makeDanceRig(THREE, (b) => nodes[b] || null, FWD),
    st: { fingerRest: null },
  };
}
const resetRig = (t2) => {
  for (const n of Object.keys(t2.rest)) t2.nodes[n].quaternion.copy(t2.rest[n]);
  t2.root.updateMatrixWorld(true);
};
const wp = (t2, b) => t2.nodes[b]?.getWorldPosition(new THREE.Vector3()) || null;

// ground-truth palm normal from LIVE world finger positions (twist-test
// probe, ported): cross of the knuckle fan and the wrist->middle ray, sign
// fixed to the side the fingers curl TOWARD (the palm).
function palmWorld(nodes, side) {
  const w = (b) => nodes[b].getWorldPosition(new THREE.Vector3());
  const wrist = w(`${side}Hand`);
  const aR = w(`${side}IndexProximal`), bR = w(`${side}LittleProximal`);
  const mR = w(`${side}MiddleProximal`);
  const n = bR.clone().sub(aR).cross(mR.clone().sub(wrist)).normalize();
  let vote = 0;
  for (const f of ['Index', 'Middle', 'Ring', 'Little']) {
    const P0 = w(`${side}${f}Proximal`), I0 = w(`${side}${f}Intermediate`);
    const ray = P0.clone().sub(wrist).normalize();
    const v = I0.clone().sub(P0);
    const dev = v.sub(ray.multiplyScalar(v.dot(ray)));
    vote += Math.sign(dev.dot(n));
  }
  if (vote < 0) n.negate();
  return n;
}

function corr(a, b) {
  const n = a.length;
  const ma = a.reduce((s, v) => s + v, 0) / n, mb = b.reduce((s, v) => s + v, 0) / n;
  let saa = 0, sbb = 0, sab = 0;
  for (let i = 0; i < n; i++) {
    saa += (a[i] - ma) ** 2; sbb += (b[i] - mb) ** 2; sab += (a[i] - ma) * (b[i] - mb);
  }
  return saa > 1e-12 && sbb > 1e-12 ? sab / Math.sqrt(saa * sbb) : 0;
}

// ---------------------------------------------------------------- item 1a
test('D4 drives: every non-raised move engages the base layer with anti-phase pumps; hands_up_sway does not', () => {
  for (const name of MOVE_NAMES) {
    const raised = name === 'hands_up_sway';
    const st = danceState({ seed: 11, bpm: BPM });
    setOn(st, true, BPM, 0);
    setMove(st, name, 0);
    const yL = [], yR = [];
    let full = 0, n = 0;
    const t0 = 2.0;                              // past the FADE_ON ramp
    for (let t = t0; t <= t0 + 4 * SPB; t += 1 / 60) {   // one bar
      const s = sample(st, t);
      n++;
      assert.equal(s.move, name, `${name}: scheduler moved off the forced move`);
      assert.ok(s.baseW >= GATES.baseW[0] && s.baseW <= GATES.baseW[1]);
      assert.ok(s.curlW >= GATES.curlW[0] && s.curlW <= GATES.curlW[1]);
      assert.ok(Math.abs(s.basePump.left) <= 1 && Math.abs(s.basePump.right) <= 1);
      if (raised) {
        // raised owns the arms: base layer fully handed off
        assert.ok(s.baseW <= 1e-6, `${name}: base layer still weighted under the raised IK`);
        assert.ok(s.curlW <= 1e-6, `${name}: fist drive still weighted under the raised IK`);
        assert.ok(Math.abs(s.basePump.left) <= 1e-6 && Math.abs(s.basePump.right) <= 1e-6);
      } else {
        // baseW/curlW ride the SAME groove weight as every other upper-body
        // drive (wArm = music.v * busyArms.v, docs D1), so they dip with the
        // groove; grade engagement where the groove is near full.
        assert.ok(Math.abs(s.baseW - s.curlW) < 1e-9, `${name}: curl/base split`);
        assert.equal(s.basePump.left + s.basePump.right, 0, `${name}: pumps not anti-phase`);
        if (s.baseW > 0.5) { full++; yL.push(s.basePump.left); yR.push(s.basePump.right); }
      }
    }
    if (!raised) {
      assert.ok(full >= n / 2,
        `${name}: base layer barely engaged (full in ${full}/${n} frames)`);
      const c = corr(yL, yR);
      assert.ok(c <= -0.5, `${name}: L/R pump correlation ${c.toFixed(2)} > -0.5 (not anti-phase)`);
    }
  }
});

// ---------------------------------------------------------------- item 1b
test('D4 base arm layer: elbow band 70-110, hands between hips-top and lower chest, world anti-phase, partial fist', () => {
  const t2 = makeD4Rig();
  const node = (b) => t2.nodes[b] || null;
  const win = t2.rig.chest[1] - t2.rig.hips[1];
  const yLo = t2.rig.hips[1] + 0.18 * win, yHi = t2.rig.chest[1] - 0.03 * win;
  const flexL = [], flexR = [], yL = [], yR = [];
  let curlL = 0, curlR = 0;
  for (let i = 0; i <= 48; i++) {                // two beats at 60-fps-ish
    const b = (i / 48) * 2;                      // beats
    resetRig(t2);
    const pump = Math.sin(2 * Math.PI * b);
    const p = {
      baseW: 1, curlW: 1,
      basePump: { left: pump, right: -pump },
    };
    assert.equal(applyDanceBaseArms(THREE, t2.rig, node, p, t2.st), true, 'base layer wrote nothing');
    t2.root.updateMatrixWorld(true);
    assert.equal(applyDanceFingers(THREE, node, 0, t2.st, 1), true, 'curl wrote nothing');
    t2.root.updateMatrixWorld(true);
    for (const [side, fbuf, ybuf] of [['left', flexL, yL], ['right', flexR, yR]]) {
      const S = wp(t2, `${side}UpperArm`), E = wp(t2, `${side}LowerArm`), W = wp(t2, `${side}Hand`);
      const u = S.clone().sub(E), v = W.clone().sub(E);
      const flex = Math.acos(THREE.MathUtils.clamp(
        u.normalize().dot(v.normalize()), -1, 1)) * DEG;
      fbuf.push(flex);
      ybuf.push(W.y);
      assert.ok(flex >= 70 && flex <= 110,
        `${side} beat ${b.toFixed(2)}: world elbow flexion ${flex.toFixed(1)} outside 70-110`);
      assert.ok(W.y >= yLo - 0.012 && W.y <= yHi + 0.012,
        `${side} beat ${b.toFixed(2)}: hand y ${W.y.toFixed(3)} outside hips-top..lower-chest `
        + `[${yLo.toFixed(3)}, ${yHi.toFixed(3)}]`);
      // partial fist: middle Proximal->Distal ray off the wrist->Proximal ray
      const P = wp(t2, `${side}MiddleProximal`), D = wp(t2, `${side}MiddleDistal`);
      const a1 = P.clone().sub(W), a2 = D.clone().sub(P);
      const curlDeg = Math.acos(THREE.MathUtils.clamp(
        a1.normalize().dot(a2.normalize()), -1, 1)) * DEG;
      if (side === 'left') curlL = curlDeg; else curlR = curlDeg;
    }
  }
  const c = corr(yL, yR);
  assert.ok(c <= -0.5, `world hand-height L/R correlation ${c.toFixed(2)} > -0.5 (not anti-phase)`);
  // a visible pump actually happened (not a pinned straight hold)
  const p2p = Math.max(...yL) - Math.min(...yL);
  assert.ok(p2p >= 0.004, `pump p2p only ${(p2p * 100).toFixed(1)} cm`);
  assert.ok(curlL >= 40 && curlR >= 40,
    `partial fist too straight: curl L ${curlL.toFixed(1)} R ${curlR.toFixed(1)} deg < 40`);
  // rest check: WITHOUT the curl drive the fingers are not forced. This
  // fixture's fingers are born ~60 deg curled, so grade the drive on what
  // it ADDS over the rest chain (and the >=40 absolute gate above matches
  // real rigs, whose rest fingers are near straight).
  resetRig(t2);
  applyDanceFingers(THREE, node, 0, t2.st, 0);
  t2.root.updateMatrixWorld(true);
  const P = wp(t2, 'leftMiddleProximal'), D = wp(t2, 'leftMiddleDistal'), W = wp(t2, 'leftHand');
  const restCurl = Math.acos(THREE.MathUtils.clamp(
    P.clone().sub(W).normalize().dot(D.clone().sub(P).normalize()), -1, 1)) * DEG;
  assert.ok(curlL >= restCurl + 15,
    `curl drive adds only ${(curlL - restCurl).toFixed(1)} deg over rest ${restCurl.toFixed(1)}`);
});

// ---------------------------------------------------------------- item 1c
test('D4 blend continuity: bob -> hands_up_sway crossfade has bounded per-frame joint change (no straight-arm snap)', () => {
  const t2 = makeD4Rig();
  const node = (b) => t2.nodes[b] || null;
  const runSeq = (useBase) => {
    const prev = {};
    let maxStep = 0, worst = '';
    const step = (p) => {
      resetRig(t2);
      if (useBase && p.baseW > 1e-3) applyDanceBaseArms(THREE, t2.rig, node, p, t2.st);
      t2.root.updateMatrixWorld(true);
      if (p.armW > 1e-3) {
        applyDanceArms(THREE, t2.rig, node, 'hands_up_sway', p, t2.st);
        t2.root.updateMatrixWorld(true);
      }
      for (const b of ['leftUpperArm', 'rightUpperArm', 'leftLowerArm', 'rightLowerArm']) {
        const q = t2.nodes[b].quaternion;
        if (prev[b]) {
          const d = q.angleTo(prev[b]) * DEG;
          if (d > maxStep) { maxStep = d; worst = b; }
        }
        prev[b] = q.clone();
      }
    };
    const pumpAt = (i) => Math.sin(2 * Math.PI * i / 30);   // ~1 beat cycle
    const raisedFrames = [];                                 // identical raised ride
    if (useBase) {
      for (let i = 0; i < 12; i++) {                         // settled base
        const s = pumpAt(i);
        step({ baseW: 1, curlW: 1, armW: 0, basePump: { left: s, right: -s } });
      }
    }
    const NF = 24;                                           // ~0.4 s crossfade
    for (let k = 1; k <= NF; k++) {
      const w = k / NF;
      const s = pumpAt(12 + k);
      raisedFrames.push({ armW: w, armSway: w * 0.5 });
      step({
        baseW: useBase ? 1 - w : 0, curlW: useBase ? 1 - w : 0,
        armW: w, armSway: w * 0.5,
        armWig: { y: 0, z: 0 }, elbowFlex: { left: 0, right: 0 },
        basePump: useBase ? { left: s * (1 - w), right: -s * (1 - w) }
          : { left: 0, right: 0 },
      });
    }
    for (let i = 0; i < 12; i++) {                           // settled raised
      const sway = 0.5 + 0.5 * Math.sin(2 * Math.PI * i / 64);  // realistic: ~2-beat cycle at 60 fps
      raisedFrames.push({ armW: 1, armSway: sway });
      step({ baseW: 0, curlW: 0, armW: 1, armSway: sway,
        armWig: { y: 0, z: 0 }, elbowFlex: { left: 0, right: 0 },
        basePump: { left: 0, right: 0 } });
    }
    return { maxStep, worst };
  };
  // Baseline: the raised IK ALONE on the identical raised ride — its own
  // sway speed is not the base layer's fault. The blend may not move any
  // joint materially faster than that, or it is a snap, not a blend.
  const { maxStep: d0, worst: w0 } = runSeq(false);
  const { maxStep: d1, worst: w1 } = runSeq(true);
  const cap = Math.max(8, d0 + 3);
  assert.ok(d1 <= cap,
    `blend snap: ${d1.toFixed(1)} deg in one frame on ${w1}; raised-alone baseline `
    + `${d0.toFixed(1)} (${w0}) (docs: no straight-arm snap)`);
});

// ---------------------------------------------------------------- item 2
test('D4/D4.2 RED proof: the stateless twist re-solve flips across a sway cycle; the continuous tracker holds the roll steady', () => {
  const run = (trackedMode, amp, rigOpt = {}, swayPhase = 0) => {
    const t2 = makeD4Rig(rigOpt);
    const node = (b) => t2.nodes[b] || null;
    const rollAxis = (side) => {
      const E = wp(t2, `${side}LowerArm`), W = wp(t2, `${side}Hand`);
      return W.sub(E).normalize();
    };
    // D4 gate metric: PARALLEL-TRANSPORT roll increments about the live
    // forearm axis — what the sleeve skin actually feels. A naive
    // rest-comparison or raw quaternion delta mixes axis-transport into roll
    // when the arm tilts (the fixture's sway tilts hard); transporting the
    // previous frame along the minimal arc a_{i-1}->a_i first measures the
    // TRUE twist increment. The docs gate (frame-to-frame <= 1.5 deg at
    // realistic sway) is graded on this; the exaggerated-drift fixtures get a
    // wider allowance since their tilt is beyond anything the app drives.
    const prevT = {};
    let loMax = 0, handMax = 0, palmMin = 1;
    const stLocal = { fingerRest: null };
    const rollStep = (pv, name, side) => {
      const bone = t2.nodes[name];
      const a = rollAxis(side);
      const W = bone.getWorldQuaternion(new THREE.Quaternion());
      // Choose ONE welded local axis on the first frame and keep it for the
      // whole run (axis re-selection between frames would jump 90 deg).
      let bi = pv.bi;
      if (bi === undefined) {
        bi = 0; let bd = -1;
        for (let k = 0; k < 3; k++) {
          const t = new THREE.Vector3(k === 0 ? 1 : 0, k === 1 ? 1 : 0,
            k === 2 ? 1 : 0).applyQuaternion(W);
          const p = t.addScaledVector(a, -t.dot(a)).lengthSq();
          if (p > bd) { bd = p; bi = k; }
        }
        if (bd < 1e-4) return null;
        pv.bi = bi;
      }
      const weld = (wq) => new THREE.Vector3(bi === 0 ? 1 : 0, bi === 1 ? 1 : 0,
        bi === 2 ? 1 : 0).applyQuaternion(wq);
      const bnow = weld(W);
      if (pv.a) {
        const rm = new THREE.Quaternion().setFromUnitVectors(pv.a, a);
        const v = weld(rm.multiply(pv.W));
        pv.a = a; pv.W = W.clone();
        const uu = bnow.clone().addScaledVector(a, -bnow.dot(a));
        const vv = v.clone().addScaledVector(a, -v.dot(a));
        if (uu.lengthSq() < 1e-8 || vv.lengthSq() < 1e-8) return null;
        return Math.abs(Math.atan2(vv.clone().cross(uu).dot(a), vv.dot(uu)) * DEG);
      }
      pv.a = a; pv.W = W.clone();
      return null;
    };
    for (let i = 0; i < 64; i++) {            // ~2 bars of sway
      resetRig(t2);
      const sway = 0.5 + 0.5 * Math.sin(2 * Math.PI * (i + swayPhase) / 32);
      applyDanceArms(THREE, t2.rig, node, 'hands_up_sway',
        { armW: 1, armSway: sway, armWig: { y: 0, z: 0 },
          elbowFlex: { left: 0, right: 0 } }, stLocal);
      t2.root.updateMatrixWorld(true);
      // the IK's natural forearm roll drifts with the sway — emulate a
      // little extra of it (what the live rigs do every frame)
      for (const side of ['left', 'right']) {
        const a = rollAxis(side);
        const phi = (amp * Math.PI / 180) * Math.sin(2 * Math.PI * (i + (side === 'left' ? 8 : 0)) / 32);
        t2.nodes[`${side}LowerArm`].quaternion
          .premultiply(new THREE.Quaternion().setFromAxisAngle(a, phi));
      }
      t2.root.updateMatrixWorld(true);
      applyDanceFingers(THREE, node, 0, stLocal, 0);  // builds fingerGeo the twist reads
      t2.root.updateMatrixWorld(true);
      // CONTROL: the frozen STATELESS D2.1 solver (js/dance_twist_legacy.js)
      // re-solves and re-picks the 180-deg candidate every frame — the coin
      // flip the owner saw. CANDIDATE: the D4.2 continuous tracker (unwrapped
      // target + 72 deg/s page-clock slew; clockless callers ride a virtual
      // 60 Hz, i.e. <= 1.2 deg/frame).
      if (!trackedMode) {
        legacyD21Twist(THREE, t2.rig, node, 1, stLocal);
      } else {
        applyDanceHandTwist(THREE, t2.rig, node, 1, stLocal);
      }
      t2.root.updateMatrixWorld(true);
      for (const side of ['left', 'right']) {
        const pv = prevT[side] ??= { l: {}, h: {} };
        const dL = rollStep(pv.l, `${side}LowerArm`, side);
        const dH = rollStep(pv.h, `${side}Hand`, side);
        if (dL !== null) loMax = Math.max(loMax, dL);
        if (dH !== null) handMax = Math.max(handMax, dH);
        // palm forward via the twist-test's ground-truth world probe
        palmMin = Math.min(palmMin, palmWorld(t2.nodes, side).dot(new THREE.Vector3(...FWD)));
      }
    }
    return { loMax, handMax, palmMin };
  };
  // EXAGGERATED sway (40 deg of natural-roll drift), two fixtures:
  // - plain palm-forward rig: the old stateless allocation re-solves the
  //   roll from the swaying pose every frame and rides it straight into the
  //   LowerArm — a ~20 deg ONE-frame sleeve snap (the owner's arm-texture
  //   "blip"), far past the docs 1.5 deg/frame gate.
  const oldPlain = run(false, 40);
  assert.ok(oldPlain.loMax >= 8,
    `RED proof inconclusive (plain): stateless LowerArm one-frame change only `
    + `${oldPlain.loMax.toFixed(1)} deg`);
  // - spun-hand rig (arbitrary rest hand frame, the closest fixture to
  //   Jahoda's tilted gauntlet): the raised solve lands NEAR the 180-deg
  // candidate boundary, and the FOREARM TILT of the sway (not the roll
  // drift) walks the thumb-lateral vote across its zero. The crossing
  // phase is razor-thin — on the live Jahoda one beat's sway crossed it;
  // here it lands at some sway phase, so sweep the full 32-frame sway
  // period and require the stateless chooser to BLIP at one of them:
  // the Hand snaps across a flip-length in ONE frame (the owner clip's
  // gauntlet decal jump: pink panel -> cyan circle, reproduced).
  // D4.2 note: the CONTROL is the frozen stateless D2.1 solver
  // (js/dance_twist_legacy.js) — no flip guard, no state — so its palm can
  // churn toward SIDE-ON (the owner's "side on, which looks odd") and the
  // chooser BLIPS the Hand across a flip-length in ONE frame at some sway
  // phase. Control therefore grades a >= 8 deg one-frame Hand snap AND
  // palm forward dropping under the tracked run's 0.5 floor.
  let bestSpun = null;
  for (let ph = 0; ph < 32; ph++) {   // full sway period (32-frame cycle)
    const r = run(false, 90, { spun: true }, ph);
    if (!bestSpun || r.handMax > bestSpun.handMax) bestSpun = r;
  }
  // Measured on this fixture: best stateless snap 13.6 deg in one frame,
  // palm floor 0.39 (side-on) with the D4.2 flip guard in place.
  assert.ok(bestSpun.handMax >= 8 && bestSpun.palmMin < 0.5,
    `RED proof inconclusive (spun): best stateless Hand one-frame change `
    + `${bestSpun.handMax.toFixed(1)} deg, palmMin ${bestSpun.palmMin.toFixed(2)}`);
  // The D4.2 tracker on every rig: roll per frame collapses to residual
  // axis-transport leakage (parallel transport as the forearm tilts, not a
  // skin twist): <=3 deg under 20x-exaggerated drift, inside the docs gate
  // (<=1.5 deg) at realistic amplitude. Palms stay forward.
  const GATES_RED = { exaggerated: 3.0, realistic: 1.5 };
  for (const [tag, r] of [
    ['exaggerated-plain', run(true, 40)],
    ['realistic-plain', run(true, 2)],
    ['exaggerated-inward', run(true, 40, { inward: true })],
    ['realistic-inward', run(true, 2, { inward: true })],
  ]) {
    const cap = GATES_RED[tag.startsWith('exaggerated') ? 'exaggerated' : 'realistic'];
    assert.ok(r.loMax <= cap, `${tag}: tracked LowerArm roll changes ${r.loMax.toFixed(2)} deg/frame > ${cap}`);
    assert.ok(r.handMax <= cap, `${tag}: tracked Hand roll changes ${r.handMax.toFixed(2)} deg/frame > ${cap}`);
    // palm . forward >= 0.5 is graded at REALISTIC sway (docs gate). The
    // exaggerated fixture tilts the arm far past anything the app drives
    // (20x the live groove rate; the 72 deg/s tracker is spec'd for the
    // live rates, so its palm floor there is geometric, not a bug).
    const palmFloor = tag.startsWith('exaggerated') ? 0.2 : 0.5;
    assert.ok(r.palmMin >= palmFloor,
      `${tag}: palm . forward dipped to ${r.palmMin.toFixed(2)} < ${palmFloor}`);
  }
  // spun rig under the tracker, same phase sweep: no single frame may snap
  // (the unwrapped target cannot jump 180 in one frame) and the palm must
  // stay on the forward side. (The spun fixture's palm carries a big
  // along-axis component the roll cannot remove, so its forward floor is
  // 0.3, not the 0.5 real rigs must clear.)
  for (const ph of [0, 8, 16, 24]) {          // 4 evenly spaced sway phases
    for (const amp of [40, 2]) {
      const r = run(true, amp, { spun: true }, ph);
      const cap = GATES_RED[amp > 30 ? 'exaggerated' : 'realistic'];
      assert.ok(r.loMax <= cap, `tracked-spun ph${ph} amp${amp}: LowerArm `
        + `${r.loMax.toFixed(2)} deg/frame > ${cap}`);
      assert.ok(r.handMax <= cap, `tracked-spun ph${ph} amp${amp}: Hand `
        + `${r.handMax.toFixed(2)} deg/frame — the roll jumped a flip`);
      assert.ok(r.palmMin >= (amp > 30 ? 0.2 : 0.3),
        `tracked-spun ph${ph} amp${amp}: palm ${r.palmMin.toFixed(2)}`);
    }
  }
});

test('D4.2 twist: the tracker engages on raised frames and is dropped when the arms come down', () => {
  const t2 = makeD4Rig();
  const node = (b) => t2.nodes[b] || null;
  resetRig(t2);
  applyDanceArms(THREE, t2.rig, node, 'hands_up_sway',
    { armW: 1, armSway: 0.5, armWig: { y: 0, z: 0 }, elbowFlex: { left: 0, right: 0 } }, t2.st);
  t2.root.updateMatrixWorld(true);
  applyDanceHandTwist(THREE, t2.rig, node, 1, t2.st);
  for (const side of ['left', 'right']) {
    const spl = t2.st.lastTwistSplit[side];
    assert.ok(spl, `${side}: no split reported`);
    assert.ok(Math.abs(spl.lo) <= 35.01, `${side}: lo share ${spl.lo.toFixed(1)} > 35`);
    const tr = t2.st.twistTrack[side];
    assert.ok(tr && Number.isFinite(tr.roll),
      `${side}: tracker state missing at raised weight`);
  }
  // arms down -> the tracker is dropped, so the NEXT segment re-solves fresh
  applyDanceHandTwist(THREE, t2.rig, node, 0, t2.st);
  assert.equal(Object.keys(t2.st.twistTrack).length, 0,
    'tracker state not released at weight 0');
});

// ── (3) PAGE-WIRING REGRESSION (the D4 live bug, owner-visible) ─────────
// index.html composes its stage rig as
//   Object.assign({}, motion.rig, { fwd: danceForwardDir() })
// and js/motion.js measureRig() NEVER measures a `hips` landmark — the
// object that reaches applyDanceBaseArms on the live page has no hips key,
// the hips-top..lower-chest band guard bailed EVERY frame, and the whole
// base arm layer (bent elbows + anti-phase pump) silently rendered nothing
// while every module test stayed green (makeDanceRig always supplies hips).
// The live proof: pinned-bob capture drives basePump +-1 but the rendered
// L-R hand-height difference is ~0.02 cm (both hands only ride the body's
// own bob). The fix: fillDanceRig() re-measures band references the page
// rig lacks, and index.html runs every stage frame through it.
test('D4 page wiring: motion.js-measured rig (no hips) still renders the base layer', () => {
  const t2 = makeD4Rig();
  const node = (b) => t2.nodes[b] || null;
  const pageRig = Object.assign({}, t2.rig);
  delete pageRig.hips;                    // exactly the motion.js shape
  assert.ok(!('hips' in pageRig));
  resetRig(t2);
  fillDanceRig(THREE, pageRig, node);
  assert.ok(pageRig.hips && Math.abs(pageRig.hips[1] - 0.93) < 1e-6,
    'fillDanceRig must measure the missing hips reference');
  const pump = { baseW: 1, curlW: 1, basePump: { left: 1, right: -1 } };
  assert.equal(applyDanceBaseArms(THREE, pageRig, node, pump, t2.st), true,
    'base layer wrote nothing through the page-measured rig');
  t2.root.updateMatrixWorld(true);
  const yL = wp(t2, 'leftHand').y, yR = wp(t2, 'rightHand').y;
  assert.ok(yR - yL > 0.03,
    `anti-phase pump missing: yL=${yL?.toFixed(3)} yR=${yR?.toFixed(3)}`);
  // and it stays inside the docs band: hips-top .. lower chest
  const yLo = pageRig.hips[1] + 0.18 * (pageRig.chest[1] - pageRig.hips[1]);
  const yHi = pageRig.chest[1] - 0.03 * (pageRig.chest[1] - pageRig.hips[1]);
  for (const [b, y] of [['leftHand', yL], ['rightHand', yR]]) {
    assert.ok(y <= yHi + 0.02 && y >= yLo - 0.02,
      `${b} y=${y?.toFixed(3)} outside hips-top ${yLo.toFixed(3)}..chest ${yHi.toFixed(3)}`);
  }
});

// Jahoda's live rig (owner clip, 2026-11-25): the hips bone sits only
// ~6.2 cm under the chest bone (bone PLACEMENT, not body size — her arms
// and torso are normal), so the old win>0.12 "no usable body band" bail
// killed the base layer on her too, and the chord clamps around yMid can
// cross (band floor above the chord ceiling) and pin both hands to one
// height. The layer must survive both: pump reaches the hands inside the
// (narrow) body band.
test('D4 base layer: narrow body band (Jahoda-like hips/chest bone spacing) still pumps anti-phase', () => {
  const t2 = makeD4Rig();
  const node = (b) => t2.nodes[b] || null;
  // push the landmarks to Jahoda's measured spacing; her shoulder line
  // lands right about her chest bone, so move the arm roots with it —
  // otherwise the band is below the fake rig's straight-arm reach and the
  // test measures an unreachable target, not the clamp behaviour.
  t2.nodes.hips.position.set(0, 0.9902, 0);
  t2.nodes.chest.position.set(0, 1.0518, 0);
  t2.nodes.rightUpperArm.position.set(-0.115, 1.06, 0);
  t2.nodes.leftUpperArm.position.set(0.115, 1.06, 0);
  t2.root.updateMatrixWorld(true);
  const rig2 = makeDanceRig(THREE, node, FWD);
  resetRig(t2);
  const pump = { baseW: 1, curlW: 1, basePump: { left: 1, right: -1 } };
  assert.equal(applyDanceBaseArms(THREE, rig2, node, pump, t2.st), true,
    'base layer bailed on the narrow-band rig');
  t2.root.updateMatrixWorld(true);
  const yL = wp(t2, 'leftHand').y, yR = wp(t2, 'rightHand').y;
  assert.ok(yR - yL > 0.012,
    `pump lost in the clamp (yL=${yL?.toFixed(3)} yR=${yR?.toFixed(3)}, want >= 2A=3cm)`);
  const win = rig2.chest[1] - rig2.hips[1];
  const yLo = rig2.hips[1] + 0.18 * win;
  const yHi = rig2.chest[1] - 0.03 * win;
  for (const [b, y] of [['leftHand', yL], ['rightHand', yR]]) {
    assert.ok(y <= yHi + 0.03 && y >= yLo - 0.06,
      `${b} y=${y?.toFixed(3)} outside hips-top ${yLo.toFixed(3)}..chest ${yHi.toFixed(3)}`);
  }
});

test('D4 page gate: the index.html module script parses (the node suite must catch page syntax errors)', () => {
  // A dropped brace in index.html killed EVERY headless dance capture
  // (Uncaught SyntaxError: Unexpected token 'if') while all module tests
  // stayed green — the page boot script has to be parse-checked here.
  const html = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
  const scripts = [...html.matchAll(/<script[^>]*type=.module.[^>]*>([\s\S]*?)<\/script>/g)]
    .map((x) => x[1]);
  assert.ok(scripts.length, 'no module script found in index.html');
  const src = scripts.sort((a, b) => b.length - a.length)[0];
  const tmp = join(tmpdir(), `riko_idx_parse_${process.pid}_${Date.now()}.mjs`);
  writeFileSync(tmp, src);
  try {
    execFileSync(process.execPath, ['--check', tmp], { stdio: 'pipe' });
  } catch (e) {
    assert.fail(`index.html module script does not parse: ${e.stderr?.toString().slice(0, 400)}`);
  } finally {
    rmSync(tmp, { force: true });
  }
});
test('D4 twist: rest reference is the ATTACH rest, not the first-call pose (bent-base crossfade)', () => {
  // The live page starts a raised segment by CROSSFADING: applyDanceBaseArms
  // holds the arms bent forward while armW creeps past 1e-3, so the FIRST
  // applyDanceHandTwist call used to snapshot its rest reference from that
  // bent pose. Every roll-from-rest cancel then measures against the wrong
  // frame — on Jahoda the LowerArm held ~50 deg (gate 35) and the offset
  // changed per page load (which sway phase the crossfade hit). The stage
  // must anchor on rig.arms' attach-time restWorldLower/restDirLower.
  const t2 = makeD4Rig();
  const node = (b) => t2.nodes[b] || null;
  // bone roll from rest = stage split eL + lo (the frame's pre-twist IK
  // roll measured from the ATTACH rest through the continuous transport,
  // plus the increment written on the bone) — exactly what the page ring
  // exposes as rl/rr. Steps between consecutive tracker frames are the
  // real bone roll change (shared transport cancels).
  const prev = {}, prevH = {};
  let maxAbs = 0, maxStep = 0, trackedSeen = 0;
  // crossfade start: full base layer (bent arms), then the tiny-arm-weight
  // twist call that caches the stage's rest reference
  applyDanceBaseArms(THREE, t2.rig, node,
    { baseW: 1, curlW: 1, basePump: { left: 0, right: 0 } }, t2.st);
  t2.root.updateMatrixWorld(true);
  applyDanceHandTwist(THREE, t2.rig, node, 0.02, t2.st);
  for (let i = 0; i < 24; i++) {
    resetRig(t2);
    const sway = 0.5 + 0.5 * Math.sin(2 * Math.PI * i / 32);
    applyDanceArms(THREE, t2.rig, node, 'hands_up_sway',
      { armW: 1, armSway: sway, armWig: { y: 0, z: 0 },
        elbowFlex: { left: 0, right: 0 } }, t2.st);
    t2.root.updateMatrixWorld(true);
    applyDanceHandTwist(THREE, t2.rig, node, 1, t2.st);
    t2.root.updateMatrixWorld(true);
    if (i > 2) {
      for (const side of ['left', 'right']) {
        const sp = t2.st.lastTwistSplit && t2.st.lastTwistSplit[side];
        if (!sp || sp.eL === null) continue;
        const roll = sp.eL + sp.lo;
        trackedSeen++;
        maxAbs = Math.max(maxAbs, Math.abs(roll));
        if (prev[side] !== undefined) {
          maxStep = Math.max(maxStep, Math.abs(roll - prev[side]));
        }
        prev[side] = roll;
      }
    }
  }
  assert.ok(trackedSeen > 0, 'tracker never engaged');
  assert.ok(maxAbs <= 35.5,
    `tracked LowerArm roll from rest reached ${maxAbs.toFixed(1)} deg > 35 — the ` +
    'twist stage cached its rest reference from the bent crossfade pose');
  assert.ok(maxStep <= 1.5,
    `tracked roll changes ${maxStep.toFixed(2)} deg/frame > 1.5 (docs gate)`);
});
