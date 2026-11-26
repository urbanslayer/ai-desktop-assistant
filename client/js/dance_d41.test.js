// node --test js/dance_d41.test.js  (via: node --test client/js/)
//
// docs/DANCE.md "D4.1 follow-up" (owner live report after D4):
//
// 1. hands_up_sway head one-frame drop. The weight-transfer bounce between
//    the leans (hipsY -0.036 with 2-frame ramps) stepped the head up to
//    3.36 cm/frame at 60 Hz on Jahoda (median 0.24) — the owner watched her
//    head/hat DROP in one frame. Gate (the capture's head-jump gate, same
//    formula): the per-frame head-height step at 60 Hz stays
//    <= max(3x median, 0.6 cm) for the whole pinned move, while the D2 head
//    travel floor (head travels >= 2% of standing height per bar) holds
//    through the SWAY, not the dip, and the capture's one-knee pair gate
//    (quiet-side knee bend <= 9 deg while the other knee is driven >= 15)
//    keeps its headroom. Fake rig = the D1/D2 fixture chain, head height
//    read at the head bone after the planted-feet hop-leg IK, exactly like
//    js/dance_sim.test.js applies the page stage.
//
// 2. Twist-lock acquisition one-frame roll (Furina, ~50 deg). The Furina
//    capture ring showed the LowerArm roll-from-rest flipping +-35 <-> -16
//    (~50 deg/frame) across the crossfade raise at armW >= 0.9 — the
//    allocation clamp re-tracking the swinging IK roll — and the lock
//    then switching the target from live tracking to the held roll in one
//    frame. D4.1: the roll the ring reads (eL + lo) must BLEND — slewed
//    <= 1.2 deg/frame while unlocked and eased into the lock over
//    >= 0.25 s — so the <= 1.5 deg/frame gate holds on the ACQUISITION
//    frames too. Fast wide raise = the capture's entry: armW 0 -> 1 in
//    0.9 s while the move wiggles on the beat.

import test from 'node:test';
import assert from 'node:assert/strict';
import * as THREE from 'three';
import * as Dance from './dance.js';
import { solveHopLegs } from './legs.js';
import { makeDanceRig, applyDanceArms, applyDanceHandTwist } from './dance_stage.js';

const DEG = 180 / Math.PI;
const DT = 1 / 60;
const BPM = 112;                              // the capture harness bpm
const BEAT = 60 / BPM;

// ────────────────────────── item 1: head dip ──────────────────────────
// fake body rig — the dance_sim fixture chain, legs with planted feet.
function fakeBody() {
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
    const ul = mk(`${side}UpperLeg`, hips, 0.08 * s, -0.05, 0);
    const ll = mk(`${side}LowerLeg`, ul, 0, -0.42, 0);
    mk(`${side}Foot`, ll, 0, -0.40, 0.05);
  }
  scene.updateMatrixWorld(true);
  const rest = { quat: {}, hips: hips.position.clone() };
  for (const n of Object.keys(bones)) rest.quat[n] = bones[n].quaternion.clone();
  const gp = (b) => {
    const p = bones[b].getWorldPosition(new THREE.Vector3());
    return [p.x, p.y, p.z];
  };
  const legRest = {};
  for (const side of ['left', 'right']) {
    legRest[side] = { side, hip: gp(`${side}UpperLeg`), knee: gp(`${side}LowerLeg`),
      ankle: gp(`${side}Foot`) };
  }
  return { scene, bones, rest, legRest,
    standingM: bones.head.getWorldPosition(new THREE.Vector3()).y };
}

test('D4.1-1: hands_up_sway head step <= max(3x median, 0.6 cm)/frame at 60 Hz, floor through sway', () => {
  const rig = fakeBody();
  const st = Dance.danceState({ seed: 7 });
  Dance.setOn(st, true, BPM, 0);
  Dance.setMove(st, 'hands_up_sway', 0);
  Dance.setStatus(st, 'idle', 0);
  const E = new THREE.Euler(), Q = new THREE.Quaternion(), V = new THREE.Vector3();
  void V;
  const fwd = [0, 0, 1];
  rig.scene.updateMatrixWorld(true);
  const kneeRestBend = {};
  for (const side of ['left', 'right']) {
    const p0 = rig.bones[`${side}UpperLeg`].getWorldPosition(new THREE.Vector3());
    const p1 = rig.bones[`${side}LowerLeg`].getWorldPosition(new THREE.Vector3());
    const p2 = rig.bones[`${side}Foot`].getWorldPosition(new THREE.Vector3());
    const u = p0.sub(p1).normalize(), w = p2.sub(p1).normalize();
    kneeRestBend[side] = 180 - Math.acos(THREE.MathUtils.clamp(u.dot(w), -1, 1)) * DEG;
  }
  const headY = [], headPos = [], kneeBend = [], kneeDrive = [], hipsY = [];
  const T_END = 14;
  for (let f = 0; f * DT < T_END; f++) {
    const t = f * DT;
    Dance.setBusy(st, [], t);
    const s = Dance.sample(st, t);
    // --- page stage (mirrors dance_sim.test.js): rest + offsets + dip + IK
    const b = rig.bones;
    for (const n of Object.keys(rig.rest.quat)) b[n].quaternion.copy(rig.rest.quat[n]);
    b.hips.position.copy(rig.rest.hips);
    for (const [bone, rot] of Object.entries(s.offsets)) {
      const n = b[bone];
      if (!n) continue;
      E.set(rot.x || 0, rot.y || 0, rot.z || 0);
      n.quaternion.multiply(Q.setFromEuler(E));
    }
    b.hips.position.x = rig.rest.hips.x + s.hipsX;
    b.hips.position.y = rig.rest.hips.y + s.hipsY;
    // mirror index.html applyHipsDrop: pelvis roll toward the free hip
    b.hips.quaternion.multiply(Q.setFromEuler(E.set(0, 0, s.hipsDrop)));
    rig.scene.updateMatrixWorld(true);
    const legs = {};
    const plan = [];
    for (const side of ['left', 'right']) {
      const leg = rig.legRest[side];
      const hipN = b[`${side}UpperLeg`], kneeN = b[`${side}LowerLeg`];
      const p0 = hipN.getWorldPosition(new THREE.Vector3());
      plan.push({ side, hipN, kneeN });
      legs[side] = { hip: leg.hip, knee: leg.knee, ankle: leg.ankle,
        hipLive: [p0.x, p0.y, p0.z] };
    }
    const solved = solveHopLegs({ legs, forward: fwd,
      hipsY: Math.min(s.hipsY, -0.012) });
    for (const { side, hipN, kneeN } of plan) {
      const sol = solved[side];
      if (!sol) continue;
      const p0 = hipN.getWorldPosition(new THREE.Vector3());
      const p1 = kneeN.getWorldPosition(new THREE.Vector3());
      const u0 = p1.clone().sub(p0).normalize();
      const w0 = b[`${side}Foot`].getWorldPosition(new THREE.Vector3()).sub(p1).normalize();
      const hipW = hipN.getWorldQuaternion(new THREE.Quaternion());
      const kneeW = kneeN.getWorldQuaternion(new THREE.Quaternion());
      const qH = new THREE.Quaternion()
        .setFromUnitVectors(u0, new THREE.Vector3().fromArray(sol.thighDir)).multiply(hipW);
      const qK = new THREE.Quaternion()
        .setFromUnitVectors(w0, new THREE.Vector3().fromArray(sol.shinDir)).multiply(kneeW);
      const parentW = (hipN.parent || rig.scene).getWorldQuaternion(new THREE.Quaternion());
      hipN.quaternion.copy(parentW.invert().multiply(qH));
      kneeN.quaternion.copy(qH.clone().invert().multiply(qK));
    }
    rig.scene.updateMatrixWorld(true);
    const hp = b.head.getWorldPosition(new THREE.Vector3());
    headY.push(hp.y);
    headPos.push([hp.x, hp.y, hp.z]);
    hipsY.push(s.hipsY);
    kneeDrive.push([s.kneeFlex.left * DEG, s.kneeFlex.right * DEG]);
    const kb = [];
    for (const [side] of [['left'], ['right']]) {
      const p0 = b[`${side}UpperLeg`].getWorldPosition(new THREE.Vector3());
      const p1 = b[`${side}LowerLeg`].getWorldPosition(new THREE.Vector3());
      const p2 = b[`${side}Foot`].getWorldPosition(new THREE.Vector3());
      // capture's kneeBendDeg = 180 - INCLUSION angle at the knee (rays
      // knee->hip and knee->ankle), rest-subtracted here (rigs carry their
      // own rest knee bend; this measures flexion from rest)
      const u = p0.sub(p1).normalize(), w = p2.sub(p1).normalize();
      kb.push((180 - Math.acos(THREE.MathUtils.clamp(u.dot(w), -1, 1)) * DEG)
        - kneeRestBend[side]);
    }
    kneeBend.push(kb);
    if (s.weightLower < 0.99) { headY.pop(); headPos.pop(); kneeBend.pop(); kneeDrive.pop(); hipsY.pop(); }
  }
  assert.ok(headY.length > 60 * 6, `only ${headY.length} full-weight frames sampled`);

  // 1) head-jump gate (capture formula, 60 Hz grid = our sample grid)
  const steps = [];
  for (let i = 1; i < headY.length; i++) steps.push(Math.abs(headY[i] - headY[i - 1]));
  const med = steps.slice().sort((a, b) => a - b)[steps.length >> 1];
  const mx = Math.max(...steps);
  const lim = Math.max(3 * med, 0.006);
  assert.ok(mx <= lim + 1e-9,
    `head-jump ${(mx * 100).toFixed(2)}cm/frame > max(3x-med ${(3 * med * 100).toFixed(2)}cm, 0.6cm)`);

  // 2) head travel floor through the SWAY: kill the dip and each 4-beat bar
  //    must still move the head >= 2 % of standing height (3-D travel, the
  //    capture's headTravel gate).
  const bar = Math.round(4 * BEAT / DT);
  let worst = Infinity;
  for (let f0 = 0; f0 + bar <= headPos.length; f0 += bar) {
    let mx3 = 0;
    for (let i = f0; i < f0 + bar; i++) {
      for (let j = i + 1; j < f0 + bar; j++) {
        const a = headPos[i], c = headPos[j];
        const d = Math.hypot(a[0] - c[0], a[1] - c[1], a[2] - c[2]);
        if (d > mx3) mx3 = d;
      }
    }
    worst = Math.min(worst, mx3 / rig.standingM);
  }
  assert.ok(worst >= 0.02 - 1e-9,
    `sway-only head travel ${(worst * 100).toFixed(2)}% < 2% per bar`);

  // 3) one-knee pair gate headroom: quiet-side knee (drive < 2 deg) while
  //    the other knee is driven >= 15 must stay <= 9 deg bent (capture
  //    Knee-quiet-side gate).
  for (let i = 0; i < kneeBend.length; i++) {
    for (const [q, o] of [[0, 1], [1, 0]]) {
      if (kneeDrive[i][q] < 2.0 && kneeDrive[i][o] >= 15.0) {
        assert.ok(kneeBend[i][q] <= 9.0,
          `frame ${i}: quiet-side knee ${kneeBend[i][q].toFixed(1)}deg > 9 `
          + `(hipsY ${hipsY[i].toFixed(4)})`);
      }
    }
  }
});

// ────────────────────── item 2: twist-lock blend ──────────────────────
// compact anatomical fake rig (js/dance_twist.test.js fixture, plain
// variant): hanging arms, born-curved hands, knuckles-down rest.
const FWD2 = [0, 0, 1];
function makeTwistRig() {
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
    hand.quaternion.copy(new THREE.Quaternion()
      .setFromAxisAngle(new THREE.Vector3(0, 0, 1), Math.PI));
  }
  root.updateMatrixWorld(true);
  return { root, nodes, danceRig: makeDanceRig(THREE, (b) => nodes[b] || null, FWD2) };
}

test('D4.1-2: forearm roll slew-limited through a fast wide raise; lock blends in over >= 0.25 s', () => {
  const rig = makeTwistRig();
  const node = (b) => rig.nodes[b] || null;
  const st = { fingerRest: null };
  const RAISE = 0.9;                          // s, like the capture entry
  const T0W = 100;                            // fake wall clock (s)
  // A FAST WIDE raise: the arm swings up while the wrist rolls about the
  // live forearm axis (5.2 rad/s) — the Furina capture geometry where the
  // thumb/middle lateral crossed zero mid-gate and the 180-deg candidate
  // flip stepped the ring roll ~50 deg/frame at armW >= 0.9 (the scripted
  // sweep reproduces that on this rig: ~34 deg/frame at the ww -> 1
  // acquisition frame, t = RAISE).
  const ROLL_K = 5.2;
  const rolls = { left: [], right: [] };      // ring-style {t, aw, roll}
  const lockedAt = { left: null, right: null };
  const N = Math.ceil(3.0 / DT);
  for (let f = 0; f < N; f++) {
    const t = f * DT;
    const aw = Math.min(1, t / RAISE);
    const b = t / BEAT + 4.0;                 // wiggle live on the beat
    const p = {
      armW: aw, armSway: 0.05 * Math.sin(Math.PI * 2 * b / 4),
      armWig: { y: 0.16 * Math.sin(Math.PI * 2 * b + 1.1),
        z: 0.16 * Math.sin(Math.PI * 2 * b) },
      elbowFlex: { left: 0.13 * (1 - Math.cos(Math.PI * 2 * b)),
        right: 0.13 * (1 + Math.cos(Math.PI * 2 * b)) },
    };
    rig.root.updateMatrixWorld(true);
    applyDanceArms(THREE, rig.danceRig, node, 'hands_up_sway', p, st);
    rig.root.updateMatrixWorld(true);
    {                                          // scripted wrist roll sweep
      const roll = ROLL_K * Math.min(t, 1.2);  // fast wide raise, then hold
      for (const side of ['left', 'right']) {
        const loN = rig.nodes[`${side}LowerArm`], handN = rig.nodes[`${side}Hand`];
        const a = handN.getWorldPosition(new THREE.Vector3())
          .sub(loN.getWorldPosition(new THREE.Vector3())).normalize();
        const parentW = loN.parent.getWorldQuaternion(new THREE.Quaternion());
        const Rl = parentW.clone().invert()
          .multiply(new THREE.Quaternion().setFromAxisAngle(a, roll))
          .multiply(parentW);
        loN.quaternion.multiply(Rl);
      }
      rig.root.updateMatrixWorld(true);
    }
    applyDanceHandTwist(THREE, rig.danceRig, node, aw, st, T0W + t);
    rig.root.updateMatrixWorld(true);
    // ring freshness guard, mirroring index.html (__fr marks the frame the
    // split was written on; a stale split must NOT feed the ring)
    const twFr = (st.__twFr = (st.__twFr || 0) + 1);
    if (st.lastTwistSplit) st.lastTwistSplit.__fr = twFr;
    const sp = (st.lastTwistSplit && st.lastTwistSplit.__fr === st.__twFr)
      ? st.lastTwistSplit : null;
    if (!sp) continue;
    for (const side of ['left', 'right']) {
      const s2 = sp[side];
      if (!s2 || s2.eL === null || s2.eL === undefined) continue;
      rolls[side].push({ t, aw, roll: s2.eL + s2.lo });   // what index.html ringRoll reads
      if (s2.locked && lockedAt[side] === null) lockedAt[side] = t;
    }
  }
  for (const side of ['left', 'right']) {
    const vals = rolls[side].filter((e) => e.aw >= 0.9);
    assert.ok(vals.length > 30,
      `${side}: only ${vals.length} raised frames — the raise never engaged the twist`);
    let mx = 0, at = 0;
    for (let i = 1; i < vals.length; i++) {
      const d = Math.abs(vals[i].roll - vals[i - 1].roll);
      if (d > mx) { mx = d; at = vals[i].t; }
    }
    assert.ok(mx <= 1.5 + 1e-9,
      `${side}: forearm roll step ${mx.toFixed(1)}deg/frame at t=${at.toFixed(3)} `
      + `(gate 1.5 incl. acquisition)`);
    // blend-in duration: from lock acquisition until the roll HOLDS still
    // (all later steps <= 0.2 deg) must be >= 0.25 s whenever the roll had
    // to travel (>1 deg) to reach the held value.
    if (lockedAt[side] !== null) {
      const i0 = vals.findIndex((e) => e.t >= lockedAt[side] - 1e-9);
      const target = vals[vals.length - 1].roll;
      const need = Math.abs(vals[Math.max(i0, 0)].roll - target);
      if (need > 1.0) {
        let iSet = vals.length - 1;
        for (let i = i0 + 1; i < vals.length; i++) {
          if (vals.slice(i, i + 10).every((e) => Math.abs(e.roll - target) <= 0.2)
              && i + 10 <= vals.length) { iSet = i; break; }
        }
        const dur = vals[iSet].t - vals[Math.max(i0, 0)].t;
        assert.ok(dur >= 0.25 - 1e-9,
          `${side}: lock blend settled in ${dur.toFixed(2)}s < 0.25s `
          + `(travel ${need.toFixed(1)}deg)`);
      }
    }
  }
});
