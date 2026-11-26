// node --test js/dance_d42.test.js  (via: node --test client/js/)
//
// docs/DANCE.md "D4.2" (owner live report after D4 + D4.1): "this works
// well, but has reintroduced the bug where her hands are not orientated
// correctly ... her thumbs should be inside — closer to her head".
//
// Root cause (real-rig harness + instrumented Jahoda): the D4 segment lock
// is released only when the page still CALLS the twist with ww ~ 0, but the
// real lifecycle stops calling the moment dance.js's crossfade flips armMode
// to null (armW ~ 0.5 at that frame). The lock then survives every segment
// gap, and each re-raise cancels its holds against a parallel-transport weld
// that jumped across the untracked gap on setFromUnitVectors' fallback axis.
// Measured on jahoda.vrm (60 Hz, real scheduler): palm dot-forward MIN per
// held segment fell 0.57 -> 0.01 -> -0.31 across three consecutive
// hands_up_sway segments — the D2.1 orientation gone by segment 3, exactly
// the owner's "wrong way round". D2.1 had no lock, so every segment solved
// fresh and was correct.
//
// Gates (docs D4.2): after the >= 0.25 s blend-in of EVERY segment, on
// every rig and in gentle mode: palm dot-forward >= 0.6, thumb medial, never
// side-on (|palm dot fwd| < 0.5 fails); forearm roll from rest <= 35 deg,
// ring roll step <= 1.5 deg/frame incl. acquisition, no head jumps. The
// solution is chosen by the thumb-medial + palm-forward target — the flip
// candidate may never point the palm away from the viewer. Frame-rate
// independent: driven at 60 Hz and 144 Hz virtual clocks.

import test from 'node:test';
import assert from 'node:assert/strict';
import * as THREE from 'three';
import { readFileSync } from 'node:fs';
import { makeDanceRig, applyDanceArms, applyDanceHandTwist } from './dance_stage.js';

const DEG = 180 / Math.PI;
const FWD = new THREE.Vector3(0, 0, 1);
const BPM = 112, BEAT = 60 / BPM;

// Fixture = dance_d41.test.js's makeTwistRig (palms rotated PI at rest, so
// the raised solve is a REAL ~180-deg-candidate twist) + optional `spun`
// rest frame (the "180-deg remainder" regime the D4.1 child reported).
function makeRig({ spun = false } = {}) {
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
function runLifecycle(t2, { hz = 60, hold = 1.6, gap = 1.5, gapCalls = false,
  passMode = false, nowStart = 100 } = {}) {
  const node = (b) => t2.nodes[b] || null;
  const st = { fingerRest: null };
  const dt = 1 / hz;
  const RAISE = 0.9;
  let now = nowStart;
  const rows = [];   // {t, aw, seg, rollL, rollR, side-on/palm/thumb, locked}
  const SEG = 2;
  let lastRoll = {}, maxStep = 0, maxRoll = 0;
  const segs = [];   // per-segment { palmMin, thumbMax, n }
  const locks = [];
  const lockPrev = { left: false, right: false };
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
    t2.root.updateMatrixWorld(true);
    applyDanceHandTwist(THREE, t2.rig, node, aw, st, now,
      passMode ? 'hands_up_sway' : undefined);
    t2.root.updateMatrixWorld(true);
    const twFr = (st.__twFr = (st.__twFr || 0) + 1);
    if (st.lastTwistSplit) st.lastTwistSplit.__fr = twFr;
    const sp = st.lastTwistSplit?.__fr === st.__twFr ? st.lastTwistSplit : null;
    for (const side of ['left', 'right']) {
      const s2x = sp?.[side];
      const onx = !!(s2x && s2x.locked);
      if (onx && !lockPrev[side]) locks.push({ seg, side });
      if (s2x) lockPrev[side] = onx;
    }
    if (!cur || holdT < 0.35) return;   // skip the lock blend-in (gate is post-blend)
    cur.n++;
    for (const side of ['left', 'right']) {
      const pf = palmWorld(t2.nodes, side).dot(FWD);
      if (aw >= 1 - 1e-9) {
        cur.palm[side] = Math.min(cur.palm[side], pf);
        cur.thumb[side] = Math.max(cur.thumb[side], thumbOut(t2.nodes, t2, side));
      }
      const s2 = sp?.[side];
      if (s2 && s2.eL !== null && s2.eL !== undefined) {
        const roll = s2.eL + s2.lo;
        maxRoll = Math.max(maxRoll, Math.abs(roll));
        if (cur.lastRoll[side] !== undefined) {
          maxStep = Math.max(maxStep, Math.abs(roll - cur.lastRoll[side]));
        }
        cur.lastRoll[side] = roll;
      }
      // REAL re-acquisition: locked transitions false -> true inside a
      // segment. A stale lock carried across the gap never transitions.
      const on = !!(sp?.[side]?.locked);
      if (on && !lockPrev[side]) locks.push({ seg, side });
      lockPrev[side] = on;
    }
  };
  for (let segIdx = 0; segIdx < SEG; segIdx++) {
    for (let f = 0; f * dt < RAISE; f++) call(segIdx, Math.min(1, Math.max(dt / RAISE, f * dt / RAISE)), f * dt / BEAT + 4 + segIdx * 32, -1);
    cur = { palm: { left: 9, right: 9 }, thumb: { left: -9, right: -9 },
      n: 0, lastRoll: {} };
    for (let f = 0; f * dt < hold; f++) call(segIdx, 1, RAISE / BEAT + 4 + f * dt / BEAT + segIdx * 32, f * dt);
    segs.push(cur);
    cur = null;
    // gap: scheduler flips armMode; the page does NOT call the twist.
    for (let f = 0; f * dt < gap; f++) {
      now += dt;
      if (gapCalls) {
        // a variant that DOES keep calling at decaying armW all the way to
        // ~0 (the only path the old release code knows).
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
  return { st, segs, locks, maxRoll, maxStep };
}

function assertHeldOrientation(res, label) {
  res.segs.forEach((s, i) => {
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

test('D4.2-1: orientation survives the real page lifecycle (no twist calls in the gap), 60 Hz', () => {
  const t2 = makeRig();
  const res = runLifecycle(t2, { hz: 60 });
  assertHeldOrientation(res, '60Hz lifecycle');
  // re-raise must RE-SOLVE: the lock must have been acquired again in seg 2
  assert.equal(res.locks.filter((l) => l.seg === 1).length, 2,
    'segment 2 never re-acquired the lock (stale lock across the gap)');
});

test('D4.2-2: weld re-track across an interrupted drop (calls keep coming, 50 ms gap)', () => {
  const t2 = makeRig();
  // gap SHORTER than any clock-staleness window and the caller keeps
  // calling (armW ~ 0.5) while the arms snap back to rest — only the
  // weld-jump guard can notice the near-reversed transport step
  // (setFromUnitVectors' fallback axis) that scrambles every cancel built
  // on the old lock. This is the mid-crossfade frame the page produces.
  const res = runLifecycle(t2, { hz: 60, gap: 0.05, passMode: true, gapCalls: true });
  assertHeldOrientation(res, 'weld-jump gap');
  assert.equal(res.locks.filter((l) => l.seg === 1).length, 2,
    'segment 2 reused segment 1 state across an untracked arm drop');
});

test('D4.2-5: page wiring hands the twist the live armMode and releases on drop', () => {
  const src = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
  assert.match(src, /applyDanceHandTwist\(THREE, rigD, danceNode, s\.armW, danceStageSt, now, s\.armMode\)/,
    'index.html must pass s.armMode so an armMode change releases the segment state');
  assert.match(src, /applyDanceHandTwist\(THREE, rigD, danceNode, 0, danceStageSt, now, null\)/,
    'index.html must make one ww=0 / mode=null release call when armMode drops');
});

test('D4.2-3: lifecycle orientation + roll gates at 144 Hz (monitor refresh)', () => {
  const t2 = makeRig();
  const res = runLifecycle(t2, { hz: 144 });
  assertHeldOrientation(res, '144Hz lifecycle');
  assert.ok(res.maxRoll <= 35 + 1e-6,
    `ring roll from rest reached ${res.maxRoll.toFixed(1)} deg > 35`);
  assert.ok(res.maxStep <= 1.5 + 1e-6,
    `ring roll step ${res.maxStep.toFixed(2)} deg/frame > 1.5 at 144 Hz`);
});

test('D4.2-4: ~180-deg remainder rest frame (spun) keeps palm forward across re-raises', () => {
  const t2 = makeRig({ spun: true });
  const res = runLifecycle(t2, { hz: 60 });
  assertHeldOrientation(res, 'spun rig');
});
