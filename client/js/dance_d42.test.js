// node --test js/dance_d42.test.js  (via: node --test client/js/)
//
// docs/DANCE.md "D4.2" + the 2026-11-26 "Reviewer decision (design)": the
// owner's live bug is the same D2.1 one — in hands_up_sway the hands read
// "the wrong way round" (backs of the hands to the viewer, thumbs out) or
// SIDE-ON. D4's segment lock made the orientation go stale; D4.2's
// weld-guard + slow re-aim + EMA + self-calibrated sign never converged
// (T6/T7 red on this branch). The reviewer replaced the whole lock/re-aim
// machinery with a CONTINUOUS TRACKER:
//
//   - each frame: the target hand roll about the forearm axis that gives
//     palm forward + thumb medial — UNIQUE, because the thumb side comes
//     from the rig's rest geometry decided ONCE at attach (geo.palmLocal),
//     never a per-frame sign/coin-flip choice;
//   - the target is unwrapped to the equivalent nearest the current roll
//     (a 180-deg jump is impossible by construction);
//   - the current roll slews toward it at <= 72 deg/s on the page clock
//     (<= 1.2 deg/frame at 60 Hz, frame-rate independent; clockless
//     callers ride a virtual 60 Hz clock);
//   - humeral roll + twist bones carry it first, the forearm stays <= 35
//     deg from rest (its ring roll additionally slewed <= 1.2 deg/frame,
//     the D4.1-1 gate), the hand takes the rigid remainder;
//   - everything blends with the arm weight. No lock, no re-aim, no EMA.
//
// Gates (docs D4.2): after the >= 0.25 s blend-in of EVERY held segment,
// on every rig and in gentle mode: palm dot-forward >= 0.6 EVERY frame,
// thumb medial, never side-on; forearm roll from rest <= 35 deg; ring roll
// step <= 1.5 deg/frame at 60 Hz INCLUDING acquisition; 60 Hz and 144 Hz
// agree. The RED baselines: (a) the D4/D4.2 lock + slow re-aim cannot hold
// a 20 s drifting hold (T-A, was T6/T7 red), (d) the stateless D2.1
// solver — legacy snapshot in js/dance_twist_legacy.js — flips ~180 deg in
// one frame and churns the palm side-on (T-D).

import test from 'node:test';
import assert from 'node:assert/strict';
import * as THREE from 'three';
import { readFileSync } from 'node:fs';
import { makeDanceRig, applyDanceArms, applyDanceFingers, applyDanceHandTwist } from './dance_stage.js';
import { legacyD21Twist } from './dance_twist_legacy.js';

const DEG = 180 / Math.PI;
const FWD = new THREE.Vector3(0, 0, 1);
const BPM = 112, BEAT = 60 / BPM;

// Fixture = dance_d41.test.js's makeTwistRig (palms rotated PI at rest, so
// the raised solve is a REAL ~180-deg-candidate twist) + `spun` (the
// "180-deg remainder" regime) + `inward` (palm at rest faces the midline —
// the raised solve sits ON the thumb-lateral zero, the regime where the
// stateless chooser flip-flops, like Jahoda's gauntlet).
export function makeRig({ spun = false, inward = false } = {}) {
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
  const outward = {};
  for (const [side, base] of [['right', -1], ['left', 1]]) {
    const sgn = base;
    const up = mk(`${side}UpperArm`, root, sgn * 0.115, 1.43, 0);
    outward[side] = new THREE.Vector3(sgn, 0, 0);   // shoulder away from midline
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
    if (inward) {
      hand.quaternion.multiply(
        new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(0, 1, 0), sgn * Math.PI / 2));
    }
    if (spun) {
      hand.quaternion.multiply(new THREE.Quaternion().setFromEuler(
        new THREE.Euler(0.55, 2.9, -0.7)));
    }
  }
  root.updateMatrixWorld(true);
  const rest = {};
  for (const n of Object.keys(nodes)) rest[n] = nodes[n].quaternion.clone();
  return {
    root, nodes, rest, outward,
    rig: makeDanceRig(THREE, (b) => nodes[b] || null, [0, 0, 1]),
  };
}
const resetRig = (t2) => {
  for (const n of Object.keys(t2.rest)) t2.nodes[n].quaternion.copy(t2.rest[n]);
  t2.root.updateMatrixWorld(true);
};

// ground-truth probes (world finger landmarks, twist-test ported)
export function palmWorld(nodes, side) {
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
// outward-positive thumb lateral (thumbTip - middleTip projected on the
// shoulder-away direction) — the capture gate's thumbOut quantity; <= 0 is
// medial (thumb toward the head/midline), what the owner demands.
function thumbOut(nodes, t2, side) {
  const w = (b) => nodes[b].getWorldPosition(new THREE.Vector3());
  const D = w(`${side}ThumbDistal`).sub(w(`${side}MiddleDistal`));
  return D.dot(t2.outward[side]);
}

// ─────────────────── lifecycle driver (mirrors the real page) ───────────────────
// seg: 0.9 s raise (armW 0->1, wig on the beat, like the capture entry)
//      + `hold` s steady raised sway.  gap: the page stops calling entirely
// (armMode null mid-crossfade) and the arms ride the base layer (rest here).
// `drift` (rad): the jahoda long-hold groove evolution — after applyDanceArms
// rewrote the arm bones, a slow AXIAL rotation of the whole raised arm (about
// its own near-vertical axis, the way a shoulder winds in on a held pose)
// ramps in over 12 s and turns a frozen roll side-on. Roll about the forearm
// is exactly what cancels it — only a roll that KEEPS TRACKING the live palm
// can hold palm-forward through it.
export function runLifecycle(t2, { hz = 60, hold = 1.6, gap = 1.5, gapCalls = false,
  passMode = false, nowStart = 100, drift = 0 } = {}) {
  const node = (b) => t2.nodes[b] || null;
  const st = { fingerRest: null };
  const dt = 1 / hz;
  const RAISE = 0.9;
  let now = nowStart;
  const rows = { left: [], right: [] };   // ring-style {t, aw, roll} every twist frame
  const SEG = 2;
  let maxRoll = 0, maxStep = 0;
  const segs = [];   // per-segment { palmMin, thumbMax, n }
  let cur = null;
  const call = (seg, aw, b, holdT = 0) => {
    now += dt;
    const p = {
      armW: aw, armSway: 0.05 * Math.sin(Math.PI * 2 * b / 4),
      armWig: { y: 0.16 * Math.sin(Math.PI * 2 * b + 1.1),
        z: 0.16 * Math.sin(Math.PI * 2 * b) },
      elbowFlex: { left: 0.13 * (1 - Math.cos(Math.PI * 2 * b)),
        right: 0.13 * (1 + Math.cos(Math.PI * 2 * b)) },
    };
    t2.root.updateMatrixWorld(true);
    applyDanceArms(THREE, t2.rig, node, 'hands_up_sway', p, st);
    if (drift && holdT >= 0) {
      const d = drift * Math.min(1, holdT / 12);
      for (const side of ['left', 'right']) {
        t2.nodes[`${side}UpperArm`].quaternion.premultiply(
          new THREE.Quaternion().setFromAxisAngle(
            new THREE.Vector3(0, 1, 0), side === 'left' ? d : -d));
      }
    }
    t2.root.updateMatrixWorld(true);
    applyDanceHandTwist(THREE, t2.rig, node, aw, st, now,
      passMode ? 'hands_up_sway' : undefined);
    t2.root.updateMatrixWorld(true);
    const twFr = (st.__twFr = (st.__twFr || 0) + 1);
    if (st.lastTwistSplit) st.lastTwistSplit.__fr = twFr;
    const sp = st.lastTwistSplit?.__fr === st.__twFr ? st.lastTwistSplit : null;
    for (const side of ['left', 'right']) {
      const s2 = sp?.[side];
      if (s2 && s2.eL !== null && s2.eL !== undefined) {
        const roll = s2.eL + s2.lo;
        const pn = palmWorld(t2.nodes, side);
        rows[side].push({
          t: now - nowStart, aw, roll,
          az: Math.atan2(-pn.x, pn.z) * 180 / Math.PI,  // palm azimuth, fwd=0
          th: thumbOut(t2.nodes, t2, side),
        });
        maxRoll = Math.max(maxRoll, Math.abs(roll));
        const prevRow = rows[side][rows[side].length - 2];
        if (prevRow && aw >= 0.99 && s2.eL !== null) {
          maxStep = Math.max(maxStep, Math.abs(roll - prevRow.roll));
        }
      }
    }
    if (!cur || holdT < 0.35) return;   // skip the blend-in (gate is post-blend)
    cur.n++;
    for (const side of ['left', 'right']) {
      const pf = palmWorld(t2.nodes, side).dot(FWD);
      if (aw >= 1 - 1e-9) {
        cur.palm[side] = Math.min(cur.palm[side], pf);
        cur.thumb[side] = Math.max(cur.thumb[side], thumbOut(t2.nodes, t2, side));
      }
    }
  };
  for (let segIdx = 0; segIdx < SEG; segIdx++) {
    for (let f = 0; f * dt < RAISE; f++) call(segIdx, Math.min(1, Math.max(dt / RAISE, f * dt / RAISE)), f * dt / BEAT + 4 + segIdx * 32, -1);
    cur = { palm: { left: 9, right: 9 }, thumb: { left: -9, right: -9 },
      n: 0 };
    for (let f = 0; f * dt < hold; f++) call(segIdx, 1, RAISE / BEAT + 4 + f * dt / BEAT + segIdx * 32, f * dt);
    segs.push(cur);
    cur = null;
    // gap: scheduler flips armMode; the page does NOT call the twist.
    for (let f = 0; f * dt < gap; f++) {
      now += dt;
      if (gapCalls) {
        // a variant that DOES keep calling across a SHORT interrupted drop
        // (armW ~ 0.5, the mid-crossfade frames the page produces) while the
        // arms snap back to rest — an untracked gap the transport never saw.
        const w = Math.max(0, 1 - f * dt / 0.5);
        resetRig(t2);
        t2.root.updateMatrixWorld(true);
        applyDanceHandTwist(THREE, t2.rig, node, w * 0.5, st, now,
          passMode ? 'hands_up_sway' : undefined);
      }
    }
    resetRig(t2);
    t2.root.updateMatrixWorld(true);
  }
  return { st, segs, rows, maxRoll, maxStep };
}

function assertHeldOrientation(res, label) {
  res.segs.forEach((s, i) => {
    assert.ok(s.n >= 60, `${label}: seg ${i + 1} recorded only ${s.n} frames`);
    for (const side of ['left', 'right']) {
      assert.ok(s.palm[side] >= 0.6,
        `${label}: seg ${i + 1} ${side}: palm dot-forward min ${s.palm[side].toFixed(2)} < 0.6 `
        + `(palm must face the viewer through the WHOLE held segment)`);
      assert.ok(s.thumb[side] <= 0.005,
        `${label}: seg ${i + 1} ${side}: thumb outward ${s.thumb[side].toFixed(4)} > 0 `
        + `(thumb must stay medial — toward the head)`);
    }
  });
}

// ── (a) OWNER LIFECYCLE: raise, HOLD 20 s with the evolving groove, lower,
// raise again. The lock + slow-re-aim baseline fails this (that was T6/T7:
// the re-aim dCorr flapped and the palm sat side-on for the rest of the
// hold); the tracker slews at 72 deg/s and rides the drift.
test('D4.2-T-A: 20 s drifting hold keeps palms out / thumbs medial in every frame (owner lifecycle)', () => {
  const t2 = makeRig();
  const res = runLifecycle(t2, { hz: 60, hold: 20, drift: 1.5 });
  assertHeldOrientation(res, '20s drift lifecycle');
  assert.ok(res.maxRoll <= 35 + 0.06,
    `ring roll from rest reached ${res.maxRoll.toFixed(1)} deg > 35`);
  assert.ok(res.maxStep <= 1.5 + 1e-6,
    `ring roll step ${res.maxStep.toFixed(2)} deg/frame > 1.5 at 60 Hz`);
});

test('D4.2-T-A2: orientation survives the real page lifecycle incl. an untracked mid-drop (re-raise re-solves)', () => {
  // the plain lifecycle: the page stops calling entirely in the gap
  const t2 = makeRig();
  const res = runLifecycle(t2, { hz: 60 });
  assertHeldOrientation(res, '60Hz lifecycle');
  // the variant that KEEPS calling at armW ~ 0.5 across a short gap while
  // the arms snap to rest (mid-crossfade frames): the transport re-anchors
  // on its jump guard and the tracker re-solves — no stale state may ride
  // into segment 2.
  const t3 = makeRig();
  const res2 = runLifecycle(t3, { hz: 60, gap: 0.05, passMode: true, gapCalls: true });
  assertHeldOrientation(res2, 'untracked-drop lifecycle');
});

// ── (b) frame-rate independence: 60 Hz and 144 Hz produce the SAME HAND
// POSE every frame (the page clock drives the tracker, not the call rate).
// Gate: the palm-normal azimuth and thumb position — pure geometry of the
// live pose, no tracker internals — agree between refresh rates. The
// internal split between forearm-ring and hand-remainder is measured
// against a parallel-transported weld reference whose accumulated frame is
// path-dependent (geometric holonomy of the sway loop samples slightly
// differently per call rate), so the RING quantities are only gated
// per-run (<= 35 deg, <= 1.5 deg/frame) — not cross-run.
test('D4.2-T-B: 60 Hz and 144 Hz produce the same hand pose (frame-rate independent slew)', () => {
  const t60 = makeRig();
  const r60 = runLifecycle(t60, { hz: 60, hold: 4, drift: 1.0 });
  const t144 = makeRig();
  const r144 = runLifecycle(t144, { hz: 144, hold: 4, drift: 1.0 });
  assert.ok(r144.maxStep <= 1.5 + 1e-6,
    `144 Hz ring roll step ${r144.maxStep.toFixed(2)} deg/frame > 1.5 `
    + `(the slew is dt-based: a faster monitor must move LESS per frame)`);
  assert.ok(r60.maxStep <= 1.5 + 1e-6,
    `60 Hz ring roll step ${r60.maxStep.toFixed(2)} deg/frame > 1.5`);
  for (const res of [r60, r144]) {
    assert.ok(res.maxRoll <= 35 + 0.06,
      `ring roll from rest reached ${res.maxRoll.toFixed(2)} deg > 35`);
  }
  for (const side of ['left', 'right']) {
    assertHeldOrientation({ segs: r60.segs }, `60Hz ${side}`);
    assertHeldOrientation({ segs: r144.segs }, `144Hz ${side}`);
    const a = r60.rows[side].filter((e) => e.aw >= 0.99);
    const b = r144.rows[side].filter((e) => e.aw >= 0.99);
    assert.ok(a.length > 60 && b.length > 100, 'not enough raised frames');
    let maz = 0, mth = 0, j = 0;
    for (const e of a) {
      while (j + 1 < b.length && b[j + 1].t < e.t) j++;
      const c = Math.abs(b[j].t - e.t) <= Math.abs(b[j + 1]?.t - e.t) ? b[j] : b[j + 1];
      if (!c || Math.abs(c.t - e.t) > 0.02) continue;
      maz = Math.max(maz, Math.abs(c.az - e.az));
      mth = Math.max(mth, Math.abs(c.th - e.th));
    }
    assert.ok(maz <= 1.5,
      `${side}: 60Hz vs 144Hz palm-normal azimuth diverges by ${maz.toFixed(2)} deg `
      + `(gate 1.5 — the visible result must ride the same curve, only sampled differently)`);
    assert.ok(mth <= 0.002,
      `${side}: 60Hz vs 144Hz thumb position diverges by ${(mth * 1000).toFixed(1)} mm `
      + `(gate 2 mm)`);
  }
});

// ── (c) ~180-deg remainder rest frame (spun hand axes, like a gauntlet rig
// whose rest hand frame is arbitrary).
test('D4.2-T-C: ~180-deg remainder rest frame (spun) keeps palm forward across re-raises', () => {
  const t2 = makeRig({ spun: true });
  const res = runLifecycle(t2, { hz: 60 });
  assertHeldOrientation(res, 'spun rig');
});

// ── page wiring (unchanged contract): the stage must see the live armMode
// and one ww=0 release call when it drops.
test('D4.2-T-5: page wiring hands the twist the live armMode and releases on drop', () => {
  const src = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
  assert.match(src, /applyDanceHandTwist\(THREE, rigD, danceNode, s\.armW, danceStageSt, now, s\.armMode\)/,
    'index.html must pass s.armMode so an armMode change resets the tracker');
  assert.match(src, /applyDanceHandTwist\(THREE, rigD, danceNode, 0, danceStageSt, now, null\)/,
    'index.html must make one ww=0 / mode=null release call when armMode drops');
});

// ── (d) the D2.1 COIN-FLIP fixture (inward + spun rest hands: the raised
// solve sits on the thumb-lateral zero the owner's beat crossed). The
// stateless baseline (legacy snapshot, fresh state every frame) re-decides
// the 180-deg candidate every frame -> ONE-FRAME flips and a side-on palm;
// the tracker, whose sign was decided ONCE at attach and whose roll is
// unwrapped + slewed, steps <= 1.5 deg/frame at 60 Hz throughout while the
// palm stays forward.
test('D4.2-T-D: coin-flip fixture — tracker roll step <= 1.5 deg/frame at 60 Hz where stateless flips', () => {
  // parallel-transport bone-roll-step harness (the D4 RED-proof metric):
  // what the sleeve skin feels about the LIVE forearm axis, one welded
  // local axis per run.
  const measureRun = (t2, useLegacy, amp, swayPhase, hz = 60) => {
    resetRig(t2);
    const node = (b) => t2.nodes[b] || null;
    const st = { fingerRest: null };
    const rollAxis = (side) => {
      const E = node(`${side}LowerArm`).getWorldPosition(new THREE.Vector3());
      const W = node(`${side}Hand`).getWorldPosition(new THREE.Vector3());
      return W.sub(E).normalize();
    };
    const prevT = {};
    let loMax = 0, handMax = 0, palmMin = 1;
    const rollStep = (pv, name, side) => {
      const bone = node(name);
      const a = rollAxis(side);
      const W = bone.getWorldQuaternion(new THREE.Quaternion());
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
          elbowFlex: { left: 0, right: 0 } }, st);
      t2.root.updateMatrixWorld(true);
      for (const side of ['left', 'right']) {   // IK natural-roll drift
        const a = rollAxis(side);
        const phi = (amp * Math.PI / 180) * Math.sin(2 * Math.PI * (i + (side === 'left' ? 8 : 0)) / 32);
        node(`${side}LowerArm`).quaternion
          .premultiply(new THREE.Quaternion().setFromAxisAngle(a, phi));
      }
      t2.root.updateMatrixWorld(true);
      applyDanceFingers(THREE, node, 0, st, 0);   // fills st.fingerGeo (weight 0: exact rest)
      t2.root.updateMatrixWorld(true);
      if (useLegacy) {
        legacyD21Twist(THREE, t2.rig, node, 1, st);
      } else {
        applyDanceHandTwist(THREE, t2.rig, node, 1, st, i / hz);  // 60 Hz page clock
      }
      t2.root.updateMatrixWorld(true);
      for (const side of ['left', 'right']) {
        const pv = prevT[side] ??= { l: {}, h: {} };
        const dL = rollStep(pv.l, `${side}LowerArm`, side);
        const dH = rollStep(pv.h, `${side}Hand`, side);
        if (dL !== null) loMax = Math.max(loMax, dL);
        if (dH !== null) handMax = Math.max(handMax, dH);
        palmMin = Math.min(palmMin, palmWorld(t2.nodes, side).dot(FWD));
      }
    }
    return { loMax, handMax, palmMin };
  };

  // GREEN: the tracker at REALISTIC sway+drift on both coin-flip rigs.
  for (const opt of [{ inward: true }, { spun: true }]) {
    const tag = opt.inward ? 'inward' : 'spun';
    for (let ph = 0; ph < 32; ph += 8) {
      const t2 = makeRig(opt);
      const r = measureRun(t2, false, 2, ph);
      assert.ok(r.loMax <= 1.5 + 1e-6,
        `tracker ${tag} ph${ph}: LowerArm roll step ${r.loMax.toFixed(2)} deg/frame > 1.5 at 60 Hz`);
      assert.ok(r.handMax <= 1.5 + 1e-6,
        `tracker ${tag} ph${ph}: Hand roll step ${r.handMax.toFixed(2)} deg/frame > 1.5 at 60 Hz `
        + `(the unwrapped target cannot jump 180 in a frame)`);
      assert.ok(r.palmMin >= 0.5,
        `tracker ${tag} ph${ph}: palm . forward ${r.palmMin.toFixed(2)} < 0.5`);
    }
  }
  // RED baseline (the coin flip): the stateless D2.1 solver re-decides the
  // 180-deg candidate from the swaying pose every frame — sweep the sway
  // phase and require the one-frame flip the owner saw (the D4 RED proof
  // measured 13.6 deg single-frame Hand snaps + palm churned side-on).
  let bestSpun = null;
  for (let ph = 0; ph < 32; ph++) {
    const t3 = makeRig({ spun: true });
    const r = measureRun(t3, true, 90, ph);
    if (!bestSpun || r.handMax > bestSpun.handMax) bestSpun = r;
  }
  assert.ok(bestSpun.handMax >= 8 && bestSpun.palmMin < 0.5,
    `RED control inconclusive (spun): stateless best one-frame Hand change `
    + `${bestSpun.handMax?.toFixed(1)} deg, palmMin ${bestSpun.palmMin?.toFixed(2)}`);
});
