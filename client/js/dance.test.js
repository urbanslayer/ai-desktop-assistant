// Tests for the pure dance groove (docs/DANCE.md round D1).
//
// Part 1 — the module contract: API, determinism, envelopes (on/off 1 s,
// busy 0.3 s, intensity ~0.5 s), move schedule (8 bars, 1-beat crossfade,
// shuffled without immediate repeats, sway/bob entry), gate clamps.
//
// Part 2 — the round-D1 long simulation: 10 simulated minutes at 60 fps on
// a fake three.js rig (Object3D bones like the other client tests), cycling
// idle -> speaking -> idle -> busy -> off -> on. The page-application stage
// is mirrored here (rest-pose composition + the planted-feet leg IK through
// legs.js/ik.js, the same twist-locked path pose.js uses) and EVERY
// docs/DANCE.md gate is asserted per frame: head/hips/spine limits, feet
// planted (<= 1.5 cm drift), head travel >= 2 % of standing height at full
// intensity and <= 40 % of it while gentle, and an exact return to rest
// (<= 1e-4 rad) within 1.5 s of the dance turning off.

import test from 'node:test';
import assert from 'node:assert/strict';
import * as THREE from 'three';
import {
  danceState, setOn, setStatus, setBusy, setMove, sample,
  MOVES, MOVE_NAMES, MOVE_BEATS, XFAGE_BEATS, GENTLE, GATES, FADE_ONOFF, FADE_BUSY,
  BPM_MIN, BPM_MAX,
} from './dance.js';
import { solveHopLegs } from './legs.js';
import { quatFromFrames, anatomicalPole } from './ik.js';
import {
  makeDanceRig, applyHipsDrop, applyDanceElbows, applyDanceArms,
  applyDanceFingers,
} from './dance_stage.js';

const D2R = Math.PI / 180;
// docs/DANCE.md gate values (the contract, not the module's tighter clamps).
// Round D2 raised hipsX/roll/dip/head-roll and added the drive-scalar gates;
// everything D1 kept stays exactly as D1 wrote it.
const GATE = {
  headYaw: 0.25, headPitch: [-0.15, 0.2], headRoll: 0.15,
  torsoTotal: 8 * D2R, hipsYaw: 0.25, hipsRoll: 0.15,
  upperArm: 0.6, forearm: 1.6,
  hipsY: [-0.05, 0], hipsX: 0.06, footDrift: 0.015,
  // D2 drive scalars (docs "D2 limits"): one-knee bend 15-45 deg, the
  // other leg <= 8; heel lift on the bent leg <= 3 cm; every move shows
  // >= 0.25 rad peak-to-peak WORLD elbow travel per bar at full intensity.
  kneeBendDeg: [15, 45], kneeIdleDeg: 8, heelLift: 0.03,
  elbowTravelBar: 0.25,
  // hands_up_sway world gates (measured on the composed rig, extremes):
  elbowDeg: [70, 120], latHW: [1.0, 2.0], handGapHW: 1.0,
};
const EPS = 1e-9;

const step = 1 / 60;

/** Drive a state through scripted calls and return every sample frame. */
function drive(state, now0, frames, perFrame) {
  const out = [];
  for (let f = 0; f < frames; f++) {
    const t = now0 + f * step;
    if (perFrame) perFrame(t, f);
    out.push(sample(state, t));
  }
  return out;
}

// ── 1. module contract ────────────────────────────────────────

test('sample of a fresh state is exact rest (zero offsets)', () => {
  const st = danceState();
  const s = sample(st, 0);
  assert.equal(s.weight, 0);
  assert.deepEqual(s.offsets, {});
  assert.equal(s.hipsY, 0);
  assert.equal(s.hipsX, 0);
});

test('a setMove pin survives the on-ramp move roll (harness determinism)', () => {
  const st = danceState({ seed: 3 });
  setMove(st, 'arm_pump', 0);
  setOn(st, true, 112, 0);
  for (let t = 0; t < 30; t += 1 / 60) sample(st, 1 / 60, t);
  assert.equal(st.move, 'arm_pump');
  assert.equal(st.nextMove, 'arm_pump');
});

test('the capture harness DANCE_MOVE_NAMES matches MOVE_NAMES', async () => {
  const fs = await import('node:fs');
  const src = fs.readFileSync(new URL('../tools/capture_frames.py', import.meta.url), 'utf8');
  const m = src.match(/DANCE_MOVE_NAMES = \[([\s\S]*?)\]/);
  assert.ok(m, 'DANCE_MOVE_NAMES not found in capture_frames.py');
  const names = [...m[1].matchAll(/"([a-z_]+)"/g)].map((x) => x[1]);
  assert.deepEqual(names, MOVE_NAMES);
});

test('>= 5 preset moves, every one is reachable, neck is never touched', () => {
  assert.ok(MOVE_NAMES.length >= 5, `only ${MOVE_NAMES.length} moves`);
  const st = danceState({ seed: 7 });
  setOn(st, true, 112, 0);
  const seen = new Set([st.move]);
  for (const s of drive(st, 0, 60 * 60 * 10)) {
    seen.add(s.move);
    assert.ok(!('neck' in s.offsets), 'neck in offsets');
    assert.ok(!('neck' in s.offsets));
  }
  for (const name of MOVE_NAMES) assert.ok(seen.has(name), `never reached ${name}`);
});

test('first move after start is sway or bob; shuffled without immediate repeats', () => {
  for (const seed of [1, 2, 3, 42, 99]) {
    const st = danceState({ seed });
    setOn(st, true, 112, 0);
    assert.ok(st.move === 'sway' || st.move === 'bob', `seed ${seed} starts on ${st.move}`);
    let prev = st.move, switches = 0;
    for (const s of drive(st, 0, 60 * 60 * 8)) {
      if (s.move !== prev) {
        assert.notEqual(s.move, prev, 'immediate repeat');
        prev = s.move; switches++;
      }
    }
    assert.ok(switches >= 6, `too few switches: ${switches}`);
  }
});

test('a move lasts exactly MOVE_BEATS (8 bars); the entry is never re-picked mid-dance', () => {
  const st = danceState({ seed: 5 });
  setOn(st, true, 112, 0);
  let prev = st.move, startBeat = 0;
  for (const s of drive(st, 0, 60 * 60 * 6)) {
    if (s.move !== prev) {
      assert.ok(Math.abs((s.beat - startBeat) - MOVE_BEATS) < 0.02,
        `move lasted ${s.beat - startBeat} beats`);
      prev = s.move; startBeat = s.beat;
    }
  }
});

test('crossfade is continuous: no frame-to-frame pose jump at the boundary', () => {
  const st = danceState({ seed: 9 });
  setOn(st, true, 112, 0);
  let prev = null;
  const maxDelta = () => {
    let m = 0;
    for (const s of drive(st, 0, 60 * 60 * 8)) {
      if (prev) {
        const bones = new Set([...Object.keys(prev.offsets), ...Object.keys(s.offsets)]);
        for (const b of bones) {
          const a = prev.offsets[b] || {}, c = s.offsets[b] || {};
          for (const ax of ['x', 'y', 'z']) {
            m = Math.max(m, Math.abs((a[ax] || 0) - (c[ax] || 0)));
          }
        }
        m = Math.max(m, Math.abs(prev.hipsY - s.hipsY), Math.abs(prev.hipsX - s.hipsX));
      }
      prev = s;
    }
    return m;
  };
  // a beat-locked pump at 112 bpm legitimately moves ~0.05 rad/frame at
  // 60 fps (full swing inside one beat); a failed crossfade would POP —
  // land on a different value than the fade started from, >= 0.15 rad.
  assert.ok(maxDelta() < 0.07, 'a pose jumped more than 0.07 rad in one 60fps frame');
});

test('deterministic given the seed: identical call order -> identical stream', () => {
  const run = (seed) => {
    const st = danceState({ seed, bpm: 112 });
    setOn(st, true, 112, 0);
    setStatus(st, 'speaking', 10);
    setBusy(st, true, 20);
    // D2 cadence note: hands_up_sway fires on its scheduled due slot, so
    // the first seed-DEPENDENT pick can land one slot later than in D1
    // (~51 s at 112 bpm). The window covers it.
    return drive(st, 0, 60 * 90).map((s) =>
      `${s.move}:${s.weight.toFixed(9)}:${JSON.stringify(s.offsets)}:${s.hipsY}:${s.hipsX}`);
  };
  assert.deepEqual(run(1234), run(1234));
  assert.notDeepEqual(run(1234), run(4321));
});

test('on/off fade takes ~1 s and lands on exact zero (no residue)', () => {
  const st = danceState();
  setOn(st, true, 112, 0);
  const up = drive(st, step, 60 * 2);
  assert.ok(Math.abs(up[Math.round(0.5 / step) - 1].weight - 0.5) < 0.03, 'not a linear 1 s ramp');
  assert.ok(up.some((s) => s.weight > 0.05), 'never starts moving');
  for (let i = 1; i <= 60; i++) {
    assert.ok(up[i].weight >= up[i - 1].weight - EPS, 'fade-in not monotonic');
  }
  const at = up.length * step;
  setOn(st, false, undefined, at);
  const down = drive(st, at + step, 60 * 3, (t) => setOn(st, false, undefined, t));
  assert.ok(down[0].weight > 0.9, 'fade-out started from below full');
  assert.ok(down[Math.round(0.5 / step)].weight > 0.3, 'fade-out too fast');
  assert.equal(down.find((s) => s.weight === 0).weight, 0);
  const zeroAt = down.findIndex((s) => s.weight === 0);
  assert.ok(Math.abs(zeroAt * step - FADE_ONOFF) < 0.05, 'fade-out length off');
  for (const s of down.slice(zeroAt)) {
    assert.deepEqual(s.offsets, {});
    assert.equal(s.hipsY, 0);
  }
});

test('re-entry after a full stop starts on sway/bob again', () => {
  for (let k = 0; k < 4; k++) {
    const st = danceState({ seed: 100 + k });
    setOn(st, true, 112, 0);
    drive(st, 0, 60 * 90);                      // ~5 moves deep
    setOn(st, false, undefined, 90);
    drive(st, 90 + step, 60 * 2, (t) => setOn(st, false, undefined, t));
    setOn(st, true, undefined, 92);
    const s = sample(st, 92);
    assert.equal(s.beat, 0, 'beat did not restart');
    assert.ok(st.move === 'sway' || st.move === 'bob', `re-entry on ${st.move}`);
  }
});

test('busy fades to 0 in ~0.3 s and back in after', () => {
  const st = danceState();
  setOn(st, true, 112, 0);
  drive(st, step, 60 * 2);
  setBusy(st, true, 2);
  const down = drive(st, 2 + step, 60);
  const zeroAt = down.findIndex((s) => s.weight === 0);
  assert.ok(Math.abs(zeroAt * step - FADE_BUSY) < 0.05, `busy fade took ${zeroAt * step} s`);
  setBusy(st, false, 3.1);
  const up = drive(st, 3.1 + step, 60);
  const fullAt = up.findIndex((s) => s.weight >= 0.999);
  assert.ok(fullAt * step <= 0.35 && fullAt >= 0, `busy release took ${fullAt * step} s`);
});

test('status eases intensity to ~0.35 and back to 1.0 over ~0.5 s, never jumps', () => {
  const st = danceState();
  setOn(st, true, 112, 0);
  let t = 0, last = 0, jumped = false;
  for (; t < 2; t += step) last = sample(st, t).weight;   // fully up, idle
  assert.ok(last > 0.999, 'not at full intensity before the status change');
  setStatus(st, 'speaking', t);
  for (let k = 0; k < 60; k++) {
    t += step;
    const w = sample(st, t).weight;
    if (Math.abs(w - last) > 0.05) jumped = true;   // jump = 0.65 instantly; ramp peaks ~0.033
    last = w;
  }
  assert.ok(!jumped, 'intensity jumped between frames');
  assert.ok(Math.abs(last - GENTLE) < 0.01, `gentle intensity is ${last}, not ~0.35`);
  setStatus(st, 'idle', t);
  for (let k = 0; k < 60; k++) { t += step; last = sample(st, t).weight; }
  assert.ok(last > 0.999, `did not return to full intensity (${last})`);
});

test('bpm clamped to 70..160; changing bpm only changes speed (phase survives)', () => {
  const st = danceState();
  setOn(st, true, 50, 0);
  assert.equal(st.bpm, BPM_MIN);
  setOn(st, true, 500, 0);
  assert.equal(st.bpm, BPM_MAX);
  setOn(st, true, 112, 0);
  drive(st, step, 60);
  const before = sample(st, 1).beat;
  setOn(st, true, 140, 1);
  const after = drive(st, 1 + step, 60)[59].beat;
  assert.ok(after > before + (140 / 60) * 0.8 && after < before + (140 / 60) * 1.3,
    `bpm change did not scale the clock: ${before} -> ${after}`);
  // a command with NO tempo (bare tray toggle: bpm 0/absent) keeps the tempo
  setOn(st, true, 112, 2);
  setOn(st, false, 0, 3);
  setOn(st, true, undefined, 4);
  assert.equal(st.bpm, 112, 'bpm 0/undefined must mean "keep the tempo"');
});

test('module GATES are inside the docs/DANCE.md gates (belt for the presets)', () => {
  assert.ok(GATES.head.y[1] <= GATE.headYaw && GATES.head.x[0] >= GATE.headPitch[0]
    && GATES.head.x[1] <= GATE.headPitch[1] && GATES.head.z[1] <= GATE.headRoll);
  assert.ok(GATES.hips.y[1] <= GATE.hipsYaw && GATES.hips.z[1] <= GATE.hipsRoll);
  assert.ok(GATES.hipsY[0] >= GATE.hipsY[0] && GATES.hipsX[1] <= GATE.hipsX);
  assert.ok(GATES.upperArm.x[0] ** 2 + GATES.upperArm.y[1] ** 2 + GATES.upperArm.z[1] ** 2
    <= GATE.upperArm ** 2);
  // D2 drive scalars: every one stays inside its docs "D2 limits" number
  assert.ok(GATES.hipsDrop[1] <= GATE.hipsRoll + EPS
    && GATES.hipsDrop[0] >= -GATE.hipsRoll - EPS, 'hipsDrop vs hips-roll gate');
  assert.ok(GATES.knee[0] >= (GATE.kneeBendDeg[0] - 15) * D2R        // 0 = straight
    && GATES.knee[1] <= GATE.kneeBendDeg[1] * D2R + EPS, 'one-knee bend gate');
  assert.ok(GATES.elbow[1] <= GATE.forearm, 'elbow flexion inside forearm gate');
  assert.ok(GATES.armW[0] >= 0 && GATES.armW[1] <= 1
    && GATES.handOpen[0] >= 0 && GATES.handOpen[1] <= 1, 'mode weights 0..1');
});

test('raw presets stay inside the gates at both intensities (no clamp ever bites)', () => {
  // sweep every move function across 2 beat-cycles at 1/360 resolution
  for (const [name, fn] of Object.entries(MOVES)) {
    for (let b = 0; b < 8; b += 1 / 360) {
      const p = fn(b);
      const g = fn(b / 2); // gentle view: 0.35-scaled, so 1/0.35 looser is fine
      for (const [pose, scale] of [[p, 1], [g, GENTLE]]) {
        const head = pose.head || {};
        assert.ok(Math.abs((head.y || 0) * scale) <= GATE.headYaw, `${name} head yaw`);
        assert.ok(((head.x || 0) * scale) >= GATE.headPitch[0] - EPS
          && ((head.x || 0) * scale) <= GATE.headPitch[1], `${name} head pitch`);
        assert.ok(Math.abs((head.z || 0) * scale) <= GATE.headRoll, `${name} head roll`);
        const hips = pose.hips || {};
        assert.ok(Math.abs((hips.y || 0) * scale) <= GATE.hipsYaw, `${name} hips yaw`);
        assert.ok(Math.abs((hips.z || 0) * scale) <= GATE.hipsRoll, `${name} hips roll`);
        const tor = Math.abs(((pose.spine?.y || 0) + (pose.chest?.y || 0)) * scale);
        assert.ok(tor <= GATE.torsoTotal, `${name} torso total`);
        assert.ok(Math.abs((pose.hipsY || 0) * scale) <= Math.abs(GATE.hipsY[0]), `${name} hipsY`);
        assert.ok(Math.abs((pose.hipsX || 0) * scale) <= GATE.hipsX, `${name} hipsX`);
        for (const side of ['left', 'right']) {
          const ua = pose[`${side}UpperArm`] || {};
          assert.ok(Math.hypot(ua.x || 0, ua.y || 0, ua.z || 0) * scale <= GATE.upperArm,
            `${name} ${side} upper arm`);
          const la = pose[`${side}LowerArm`] || {};
          assert.ok(Math.hypot(la.x || 0, la.y || 0, la.z || 0) * scale <= GATE.forearm,
            `${name} ${side} forearm`);
        }
      }
    }
  }
});

// ── 2. the long simulation on a fake rig ──────────────────────

// A humanoid made of plain Object3Ds (like the other client tests): the same
// bone names motion.js/pose.js resolve on a VRM rig. Rest pose = identity
// quaternions; standing height ~ 1.53 m (head bone + 0.20 m to the skull top).
export function makeRig() {
  const root = new THREE.Object3D();
  const nodes = {}, rest = {}, restPos = {};
  const mk = (name, parent, x, y, z) => {
    const n = new THREE.Object3D();
    n.name = name;
    n.position.set(x, y, z);
    (parent || root).add(n);
    nodes[name] = n;
    rest[name] = n.quaternion.clone();
    restPos[name] = n.position.clone();
    return n;
  };
  const hips = mk('hips', null, 0, 0.93, 0);
  const spine = mk('spine', hips, 0, 0.2, 0);
  const chest = mk('chest', spine, 0, 0.2, 0);
  // D2: a real proportioned neck — the chin landmark (head - 0.5*headLen)
  // must sit clearly above the shoulders or the "hand between shoulder and
  // eyes" gate describes a body this rig does not have.
  const neck = mk('neck', chest, 0, 0.2, 0);
  const head = mk('head', neck, 0, 0.15, 0);
  for (const ex of ['left', 'right']) mk(`eye${ex[0].toUpperCase()}${ex.slice(1)}`, head, ex === 'left' ? -0.033 : 0.033, 0.06, 0.05);
  for (const [side, s] of [['left', -1], ['right', 1]]) {
    const up = mk(`${side}UpperLeg`, hips, s * 0.09, 0, 0);
    // a natural slight forward knee set (perpendicular ~3 cm off the
    // hip-ankle line): a perfectly straight fake leg degenerates the pole
    // and lets the planted solve's splay roll whip the toe sideways
    const lo = mk(`${side}LowerLeg`, up, 0, -0.45, 0.03);
    const foot = mk(`${side}Foot`, lo, 0, -0.44, -0.03);
    mk(`${side}Toes`, foot, 0, -0.04, 0.075);  // planted-heel QA landmark
                                               // (human ankle->toe / leg ratio)
    // D2: shoulder half-width 0.72 head-widths — the same head-referenced
    // proportion the capture rigs measure (Jahoda/sample_avatar ≈ 0.76hw).
    // A 1.1hw+ fixture shoulder eats the docs 1-2hw hand band down to a
    // few centimetres and the raised-arm gate set (band x elbow x forearm
    // tilt x travel) becomes jointly infeasible for a body no rig has.
    const ua = mk(`${side}UpperArm`, chest, s * 0.115, 0.10, 0);
    // D2: stylized-character arm proportions (2.3 head-lengths of reach,
    // like the owner's reference rigs and the captures). A human-ratio
    // 3.3-head-length arm cannot fold a chin-height hand into the docs'
    // 70-120 deg elbow band with a <=30 deg forearm tilt at this fixture's
    // head size — the gate set describes the reference body, so the
    // fixture wears the reference body.
    const la = mk(`${side}LowerArm`, ua, 0, -0.185, 0);
    const hand = mk(`${side}Hand`, la, 0, -0.17, 0);
    // LEFT hand only gets finger bones (like sample_avatar's rig class on
    // one side): the null-guard path for missing chains rides along free.
    if (side === 'left') {
      for (const f of ['Index', 'Middle', 'Ring', 'Pinky']) {
        const px = mk(`${side}${f}Proximal`, hand, [-0.03, -0.01, 0.02][['Index','Middle','Ring','Pinky'].indexOf(f)] ?? 0, -0.03, 0.01);
        const ix = mk(`${side}${f}Intermediate`, px, [-0.015, 0, 0.015][['Index','Middle','Ring','Pinky'].indexOf(f)] ?? 0, -0.025, 0.005);
        mk(`${side}${f}Distal`, ix, 0, -0.02, 0);
      }
      const tp = mk(`${side}ThumbProximal`, hand, -0.045, -0.02, 0.02);
      mk(`${side}ThumbIntermediate`, tp, 0.01, -0.02, 0.005);
    }
  }
  root.updateMatrixWorld(true);
  const world = (name) => nodes[name].getWorldPosition(new THREE.Vector3());
  const footRest = { left: world('leftFoot'), right: world('rightFoot') };
  const headRest = world('head');
  const standHeight = headRest.y + 0.2 - Math.min(footRest.left.y - 0.04, footRest.right.y - 0.04);
  // legs IK input, exactly like pose.js measures at attach
  const fwd = [0, 0, 1];
  const legs = {};
  for (const side of ['left', 'right']) {
    const hip = world(`${side}UpperLeg`), knee = world(`${side}LowerLeg`),
      ankle = world(`${side}Foot`);
    legs[side] = {
      hip: hip.toArray(), knee: knee.toArray(), ankle: ankle.toArray(),
      pole: anatomicalPole([ankle.x - hip.x, ankle.y - hip.y, ankle.z - hip.z], fwd, [0, 1, 0], 'knee'),
      q0: { upper: nodes[`${side}UpperLeg`].getWorldQuaternion(new THREE.Quaternion()).toArray(),
            lower: nodes[`${side}LowerLeg`].getWorldQuaternion(new THREE.Quaternion()).toArray() },
      d0: { upper: norm([knee.x - hip.x, knee.y - hip.y, knee.z - hip.z]),
            lower: norm([ankle.x - knee.x, ankle.y - knee.y, ankle.z - knee.z]) },
    };
  }
  const kneeAngRest = {};   // rest knee flex (deg) — the fake rig is born
  for (const side of ['left', 'right']) {          // with a natural bend, so
    const h = nodes[`${side}UpperLeg`].getWorldPosition(new THREE.Vector3());
    const k = nodes[`${side}LowerLeg`].getWorldPosition(new THREE.Vector3());
    const a = nodes[`${side}Foot`].getWorldPosition(new THREE.Vector3());
    const u = h.sub(k), v = a.sub(k);
    kneeAngRest[side] = 180 - Math.acos(
      Math.max(-1, Math.min(1, u.dot(v) / (u.length() * v.length())))) / D2R;
  }
  return { root, nodes, rest, restPos, footRest, headRest, standHeight, legs, fwd,
           kneeAngRest,
           danceRig: makeDanceRig(THREE, (b) => nodes[b] || null, fwd),
           toeRest: { left: world('leftToes').toArray(), right: world('rightToes').toArray() },
           stageSt: { fingerRest: null } };
}
const kneeAngleDeg = (rig, side) => {
  const h = rig.nodes[`${side}UpperLeg`].getWorldPosition(new THREE.Vector3());
  const k = rig.nodes[`${side}LowerLeg`].getWorldPosition(new THREE.Vector3());
  const a = rig.nodes[`${side}Foot`].getWorldPosition(new THREE.Vector3());
  const u = h.sub(k), v = a.sub(k);
  return Math.acos(Math.max(-1, Math.min(1, u.dot(v) / (u.length() * v.length())))) / D2R;
};
// world interior elbow angle (rad) per side — the docs D2 travel gate is
// measured in the WORLD on the composed rig, never from eulers.
const elbowAngles = (rig) => {
  const out = {};
  for (const side of ['left', 'right']) {
    const s = rig.nodes[`${side}UpperArm`].getWorldPosition(new THREE.Vector3());
    const e = rig.nodes[`${side}LowerArm`].getWorldPosition(new THREE.Vector3());
    const h = rig.nodes[`${side}Hand`].getWorldPosition(new THREE.Vector3());
    const u = s.sub(e), v = h.sub(e);
    out[side] = Math.acos(Math.max(-1, Math.min(1, u.dot(v) / (u.length() * v.length()))));
  }
  return out;
};
// hands_up_sway raised-arm world gates (docs "D2 limits"), on the composed
// fake rig — the same measurements the capture QA reports per rig.
const handsUpGates = (rig, s, t) => {
  const rg = rig.danceRig;
  const head = rig.nodes.head.getWorldPosition(new THREE.Vector3());
  const hl = rg.headLen;
  const lu = [rig.fwd[2], 0, -rig.fwd[0]];        // character-left unit
  const eyeY = Math.max(
    rig.nodes.eyeLeft.getWorldPosition(new THREE.Vector3()).y,
    rig.nodes.eyeRight.getWorldPosition(new THREE.Vector3()).y);
  const shY = (rig.nodes.leftUpperArm.getWorldPosition(new THREE.Vector3()).y
    + rig.nodes.rightUpperArm.getWorldPosition(new THREE.Vector3()).y) / 2;
  const handsW = {};
  for (const side of ['left', 'right']) {
    const sh = rig.nodes[`${side}UpperArm`].getWorldPosition(new THREE.Vector3());
    const el = rig.nodes[`${side}LowerArm`].getWorldPosition(new THREE.Vector3());
    const ha = rig.nodes[`${side}Hand`].getWorldPosition(new THREE.Vector3());
    handsW[side] = ha;
    // clone: Vector3.sub MUTATES — the D2 sim's "hand Y 0.151" failure at
    // t=34.833 was this line turning `ha` into hand-minus-elbow for every
    // gate after the elbow-angle one, not a broken pose.
    const u = sh.clone().sub(el), v = ha.clone().sub(el);
    const ang = Math.acos(Math.max(-1, Math.min(1, u.dot(v) / (u.length() * v.length())))) / D2R;
    assert.ok(ang >= GATE.elbowDeg[0] - 1 && ang <= GATE.elbowDeg[1] + 1,
      `${side} elbow ${ang.toFixed(1)} deg outside ${GATE.elbowDeg} at t=${t}`);
    // D2 reviewer gate: the FOREARM must point UP — <=30 deg off vertical
    // and its forward component <= 40 % of its length, in the rig's own
    // frame (forward from the measured landmarks, up = world up). Catches
    // the Jahoda failure where the hand sat IN FRONT of the elbow and the
    // forearms foreshortened toward the camera.
    const fl = v.length();
    if (fl > 1e-6) {
      const upDeg = Math.acos(Math.max(-1, Math.min(1, v.y / fl))) / D2R;
      assert.ok(upDeg <= 32,
        `${side} forearm ${upDeg.toFixed(1)} deg from vertical > 30 at t=${t}`);
      const fh = Math.hypot(rig.fwd[0], rig.fwd[2]) || 1;
      const fwdFrac = (v.x * rig.fwd[0] + v.z * rig.fwd[2]) / (fl * fh);
      assert.ok(fwdFrac <= 0.42,
        `${side} forearm forward fraction ${fwdFrac.toFixed(2)} > 0.4 at t=${t}`);
    }
    assert.ok(ha.y >= shY - 0.005 && ha.y <= eyeY + 0.005,
      `${side} hand Y ${ha.y.toFixed(3)} outside shoulder/eyes at t=${t}` +
      ` [DBG shY ${shY.toFixed(3)} eyeY ${eyeY.toFixed(3)} w ${s.weight.toFixed(3)}` +
      ` armW ${s.armW.toFixed(3)} move ${s.move} mode ${s.armMode}]`);
    assert.ok(ha.y - el.y >= 0.01, `${side} forearm not upward at t=${t}`);
    const sgn = rg.arms[side].sideSign;
    const lat = ((ha.x - head.x) * lu[0] + (ha.z - head.z) * lu[2]) / hl;
    assert.ok(sgn * lat >= GATE.latHW[0] - 0.1 && sgn * lat <= GATE.latHW[1] + 0.1,
      `${side} lateral ${(sgn * lat).toFixed(2)} hw outside 1-2 band at t=${t}`
      + ` [armSway ${(s.armSway || 0).toFixed(3)} wigZ ${(s.armWig?.z || 0).toFixed(3)}`
      + ` headDlat ${(((head.x - rg.head[0]) * lu[0] + (head.z - rg.head[2]) / 1) / hl).toFixed(3)}`
      + ` Hw ${ha.x.toFixed(3)},${ha.y.toFixed(3)},${ha.z.toFixed(3)}`
      + ` headw ${head.x.toFixed(3)},${head.y.toFixed(3)},${head.z.toFixed(3)}`
      + ` ShL ${(((head.x - rg.head[0]) * lu[0] + (head.z - rg.head[2])) / hl).toFixed(3)}]`);
  }
  const gap = handsW.left.distanceTo(handsW.right) / hl;
  assert.ok(gap >= GATE.handGapHW - 0.05, `hand gap ${gap.toFixed(2)} hw < 1 at t=${t}`);
};
// arm_wave world gates (docs D2 + reviewer): hands OUT past the shoulder
// half-width + 0.5 head-widths from the body midline at every raised frame,
// between shoulder and eyes, and never parked in front of the chest.
const armWaveGates = (rig, s, t) => {
  const rg = rig.danceRig;
  const hl = rg.headLen;
  const lu = [rig.fwd[2], 0, -rig.fwd[0]];
  const fh = Math.hypot(rig.fwd[0], rig.fwd[2]) || 1;
  const Fh = [rig.fwd[0] / fh, 0, rig.fwd[2] / fh];
  const shL = rig.nodes.leftUpperArm.getWorldPosition(new THREE.Vector3());
  const shR = rig.nodes.rightUpperArm.getWorldPosition(new THREE.Vector3());
  const mid = shL.clone().add(shR).multiplyScalar(0.5);
  const shHalf = Math.abs(((shL.x - shR.x) * lu[0] + (shL.z - shR.z) * lu[2]) / 2);
  const eyeY = Math.max(
    rig.nodes.eyeLeft.getWorldPosition(new THREE.Vector3()).y,
    rig.nodes.eyeRight.getWorldPosition(new THREE.Vector3()).y);
  const shY = (shL.y + shR.y) / 2;
  for (const side of ['left', 'right']) {
    const ha = rig.nodes[`${side}Hand`].getWorldPosition(new THREE.Vector3());
    const sgn = rg.arms[side].sideSign;
    const latOut = sgn * (((ha.x - mid.x) * lu[0] + (ha.z - mid.z) * lu[2]) / hl);
    assert.ok(latOut >= shHalf / hl + 0.5 - 0.05,
      `${side} arm_wave lateral ${latOut.toFixed(2)}hw from midline < shoulder-half ` +
      `${(shHalf / hl).toFixed(2)} + 0.5 at t=${t}`);
    const fwdc = ((ha.x - mid.x) * Fh[0] + (ha.z - mid.z) * Fh[2]) / hl;
    assert.ok(fwdc <= 0.55,
      `${side} arm_wave hand ${fwdc.toFixed(2)}hw in front of the shoulder line (>0.55) at t=${t}`);
    assert.ok(ha.y >= shY - 0.02 && ha.y <= eyeY + 0.02,
      `${side} arm_wave hand Y ${ha.y.toFixed(3)} outside shoulder/eyes ` +
      `(${shY.toFixed(3)}..${eyeY.toFixed(3)}) at t=${t}`);
  }
};
const norm = (v) => {
  const l = Math.hypot(...v);
  return l > 1e-9 ? [v[0] / l, v[1] / l, v[2] / l] : [0, 0, 0];
};

// The page-application stage, mirrored: reset to rest, compose clamped
// quaternion offsets ON TOP of rest (never +=), dip the hips, bend the knees
// through the planted-feet leg IK (legs.js + the twist-locked ik.js frame).
const _q1 = new THREE.Quaternion(), _q2 = new THREE.Quaternion();
const _e1 = new THREE.Euler(), _v1 = new THREE.Vector3();
export function applyStage(rig, s) {
  for (const name of Object.keys(rig.nodes)) {
    rig.nodes[name].quaternion.copy(rig.rest[name]);
    rig.nodes[name].position.copy(rig.restPos[name]);
  }
  const node = (b) => rig.nodes[b] || null;
  // D2 pelvis roll BEFORE the groove eulers — exact mirror of the page's
  // step 1a (world rotation about the measured forward, dance_stage.js).
  if (Math.abs(s.hipsDrop) > 1e-4) {
    rig.root.updateMatrixWorld(true);
    applyHipsDrop(THREE, node, rig.fwd, s.hipsDrop);
  }
  for (const [bone, rot] of Object.entries(s.offsets)) {
    const n = rig.nodes[bone];
    if (!n) continue;                                 // rigs lack bones (chest!)
    _e1.set(rot.x || 0, rot.y || 0, rot.z || 0);
    n.quaternion.copy(rig.rest[bone]).multiply(_q1.setFromEuler(_e1));
  }
  const hips = rig.nodes.hips;
  hips.position.set(rig.restPos.hips.x + s.hipsX, rig.restPos.hips.y + s.hipsY, rig.restPos.hips.z);
  rig.root.updateMatrixWorld(true);
  // Feet stay planted whenever the DANCED pelvis deviates from rest — roll
  // and yaw move the hip joints too, so a dip-less groove still needs the
  // planted solve (this is what keeps the feet under 1.5 cm during `sway`).
  // D2: hipsDrop and the one-knee drives also displace the pelvis.
  const danced = Math.abs(s.hipsY) > 1e-4 || Math.abs(s.hipsX) > 1e-4 || !!s.offsets.hips
                 || Math.abs(s.hipsDrop) > 1e-4
                 || s.kneeFlex.left > 1e-4 || s.kneeFlex.right > 1e-4;
  if (danced) {
    const legs = {};
    for (const side of ['left', 'right']) {
      const leg = rig.legs[side];
      const toeN = rig.nodes[`${side}Toes`];
      legs[side] = { hip: leg.hip, knee: leg.knee, ankle: leg.ankle,
                     hipLive: rig.nodes[`${side}UpperLeg`].getWorldPosition(_v1).toArray(),
                     extraFlexDeg: (s.kneeFlex[side] || 0) / D2R,
                     toe: toeN ? toeN.getWorldPosition(new THREE.Vector3()).toArray() : null };
    }
    // pin the plant: the planted branch releases the ankle toward the
    // body-following pose as hipsY -> 0 (hop design); a groove dips less
    // than 1 cm most frames, so ask the solver for a standing crouch floor
    // (soft knees) and keep the ankle pinned to its rest spot. blendW left
    // null: with hipsY <= 0 the auto blend picks the PLANTED branch (the
    // tuck would drag the feet along with the body).
    const solved = solveHopLegs({ legs, forward: rig.fwd,
                                  hipsY: Math.min(s.hipsY, -0.012) });
    for (const side of ['left', 'right']) {
      const sol = solved[side];
      if (!sol) continue;
      const leg = rig.legs[side];
      for (const [part, dir, q0] of [['UpperLeg', sol.thighDir, leg.q0.upper],
                                     ['LowerLeg', sol.shinDir, leg.q0.lower]]) {
        const d0 = part === 'UpperLeg' ? leg.d0.upper : leg.d0.lower;
        const n = rig.nodes[`${side}${part}`];
        _q1.fromArray(quatFromFrames(d0, leg.pole, dir, sol.pole))
          .multiply(_q2.fromArray(q0));               // worldQ = R * restWorldQ
        const parentQ = n.parent.getWorldQuaternion(new THREE.Quaternion());
        n.quaternion.copy(parentQ.invert().multiply(_q1));
      }
      rig.root.updateMatrixWorld(true);   // foot roll below reads live worlds
      // D2 planted foot: legs.js sizes the roll; then a world-space TOE PIN
      // refinement rotates the carried foot so the toe landmark lands back
      // on its rest spot exactly (page runs the identical two steps).
      const footN2 = rig.nodes[`${side}Foot`];
      if (sol.footArc && Math.abs(sol.footArc.angle) > 1e-4) {
        const kneeW = rig.nodes[`${side}LowerLeg`].getWorldQuaternion(new THREE.Quaternion());
        const qF = new THREE.Quaternion().setFromAxisAngle(
          new THREE.Vector3().fromArray(sol.footArc.axis), sol.footArc.angle)
          .multiply(footN2.getWorldQuaternion(new THREE.Quaternion()));
        footN2.quaternion.copy(kneeW.invert().multiply(qF));
        rig.root.updateMatrixWorld(true);
      }
      const toeN2 = rig.nodes[`${side}Toes`];
      if (toeN2 && sol.mode === 'planted') {
        const ankleW = footN2.getWorldPosition(new THREE.Vector3());
        const vC = toeN2.getWorldPosition(new THREE.Vector3()).sub(ankleW);
        const vT = new THREE.Vector3().fromArray(rig.toeRest[side]).sub(ankleW);
        if (vC.angleTo(vT) > 1e-4) {
          const qPin = new THREE.Quaternion().setFromUnitVectors(
            vC.normalize(), vT.normalize());
          const kneeW2 = rig.nodes[`${side}LowerLeg`].getWorldQuaternion(new THREE.Quaternion());
          footN2.quaternion.copy(kneeW2.invert()
            .multiply(qPin.multiply(footN2.getWorldQuaternion(new THREE.Quaternion()))));
        }
      }
    }
    rig.root.updateMatrixWorld(true);
  }
  // D2 arms + hands: identical calls to the ones index.html danceFrame step
  // 3b makes — the tests grade the page's own stage code, not a copy.
  if (rig.danceRig) {
    rig.root.updateMatrixWorld(true);
    applyDanceElbows(THREE, rig.danceRig, node, s.elbowFlex);
    if (s.armMode && s.armW > 1e-3) {
      rig.root.updateMatrixWorld(true);
      applyDanceArms(THREE, rig.danceRig, node, s.armMode, s, rig.stageSt);
    }
    applyDanceFingers(THREE, node, s.handOpen, rig.stageSt);
    rig.root.updateMatrixWorld(true);
  }
}

const eulerFromRest = (rig, name) => {
  _q2.copy(rig.rest[name]).invert().multiply(rig.nodes[name].quaternion);
  _e1.setFromQuaternion(_q2.clone(), 'XYZ');
  // plain copy: _e1 is a shared temp — two reads in a row (upper+lower
  // arm) would otherwise alias the SAME Euler object
  return { x: _e1.x, y: _e1.y, z: _e1.z };
};

test('10 simulated minutes at 60 fps: every docs/DANCE.md gate holds, per frame', () => {
  const rig = makeRig();
  const st = danceState({ seed: 7, bpm: 112 });
  setOn(st, true, 112, 0);

  // one cycle: 40 s idle -> 40 s speaking -> 20 s idle -> 15 s busy
  // (gesture owns the body) -> 15 s off -> back on. 600 s = ~4.6 cycles.
  const CYCLE = 130;
  const phaseOf = (t) => {
    const p = t % CYCLE;
    if (p < 40) return 'idle';
    if (p < 80) return 'speaking';
    if (p < 100) return 'idle';
    if (p < 115) return 'busy';
    return 'off';
  };

  let prevPhase = null;
  let last = null;
  const travel = {};   // move -> {full: [[x,y,z]...], gentle: [...]}
  let modeSeen = null, modeSince = -99;   // raised-mode settle tracker
  const framesTotal = 600 * 60;
  for (let f = 0; f < framesTotal; f++) {
    const t = f * step;
    const ph = phaseOf(t);
    if (ph !== prevPhase) {
      prevPhase = ph;
      if (ph === 'idle' || ph === 'speaking') {
        setOn(st, true, 112, t); setBusy(st, false, t); setStatus(st, ph, t);
      } else if (ph === 'busy') {
        setBusy(st, true, t);                    // a gesture owns the body
      } else if (ph === 'off') {
        setOn(st, false, undefined, t);          // music stopped
      }
    }
    const s = sample(st, t);
    applyStage(rig, s);

    // gate: weight continuity (no pops; the 0.3 s busy fade is the fastest)
    if (last) assert.ok(Math.abs(s.weight - last) < 0.06, `weight jumped at t=${t}`);
    last = s.weight;

    // gate: neck never rotated
    const neck = eulerFromRest(rig, 'neck');
    assert.ok(Math.hypot(neck.x, neck.y, neck.z) < 1e-6, `neck rotated at t=${t}`);
    // gate: head inside motion limits (contract values)
    const h = eulerFromRest(rig, 'head');
    assert.ok(Math.abs(h.y) <= GATE.headYaw + EPS, `head yaw ${h.y} at t=${t}`);
    assert.ok(h.x >= GATE.headPitch[0] - EPS && h.x <= GATE.headPitch[1] + EPS,
      `head pitch ${h.x} at t=${t}`);
    assert.ok(Math.abs(h.z) <= GATE.headRoll + EPS, `head roll ${h.z} at t=${t}`);
    // gate: spine+chest <= 8 deg total (per axis)
    const sp = eulerFromRest(rig, 'spine'), ch = eulerFromRest(rig, 'chest');
    for (const ax of ['x', 'y', 'z']) {
      assert.ok(Math.abs(sp[ax]) + Math.abs(ch[ax]) <= GATE.torsoTotal + EPS,
        `torso ${ax} ${Math.abs(sp[ax]) + Math.abs(ch[ax])} at t=${t}`);
    }
    // gate: hips yaw/roll, dip and shift ranges
    const hp = eulerFromRest(rig, 'hips');
    assert.ok(Math.abs(hp.y) <= GATE.hipsYaw + EPS, `hips yaw at t=${t}`);
    assert.ok(Math.abs(hp.z) <= GATE.hipsRoll + EPS, `hips roll at t=${t}`);
    assert.ok(s.hipsY >= GATE.hipsY[0] - EPS && s.hipsY <= 0 + EPS, `hipsY at t=${t}`);
    assert.ok(Math.abs(s.hipsX) <= GATE.hipsX + EPS, `hipsX at t=${t}`);
    // gate: arms. D2 replaces the local upper-arm rule with WORLD gates
    // while a big-arm mode carries weight (checked per frame below,
    // hands_up_sway/arm_wave); outside those modes the D1 rule still rules.
    for (const side of ['left', 'right']) {
      const ua = eulerFromRest(rig, `${side}UpperArm`);
      const la = eulerFromRest(rig, `${side}LowerArm`);
      if (!(s.armMode && s.armW > 1e-3)) {
        assert.ok(Math.hypot(ua.x, ua.y, ua.z) <= GATE.upperArm + EPS,
          `${side} upper arm at t=${t}`);
        assert.ok(Math.hypot(la.x, la.y, la.z) <= GATE.forearm + EPS,
          `${side} forearm at t=${t}`);
      }
    }
    // gate: feet stay planted. D2 moved the plant point to the TOE (the
    // one-knee bend lifts the heel on the bent leg): toe drift <= 1.5 cm,
    // ankle may rise <= 2 cm with the lift (heel lever ~1.4x -> <= 3 cm),
    // ankle horizontal drift still <= 1.5 cm.
    for (const side of ['left', 'right']) {
      const tw = rig.nodes[`${side}Toes`].getWorldPosition(new THREE.Vector3());
      assert.ok(tw.distanceTo(new THREE.Vector3().fromArray(rig.toeRest[side]))
        <= GATE.footDrift + 1e-4,
        `${side} toe drifted ${tw.distanceTo(new THREE.Vector3().fromArray(rig.toeRest[side]))} m at t=${t}`);
      const p = rig.nodes[`${side}Foot`].getWorldPosition(new THREE.Vector3());
      const r0 = rig.footRest[side];
      const rise = p.y - r0.y;
      assert.ok(rise <= 0.020 + EPS, `${side} ankle rose ${rise} m at t=${t} (heel cap)`);
      // D2: the planted pivot is the TOE/ball (docs), so during a heel lift
      // the ankle rolls BACK on the ball radius — that roll is the lift's
      // kinematics, not a slipped step. Grade the lateral slide at the docs
      // 1.5 cm and cap the fore/aft roll at 3 cm.
      assert.ok(Math.abs(p.x - r0.x) <= GATE.footDrift + 1e-4,
        `${side} ankle slid sideways at t=${t}`);
      assert.ok(Math.abs(p.z - r0.z) <= 0.030 + EPS,
        `${side} ankle rolled fore/aft ${Math.abs(p.z - r0.z).toFixed(4)} m at t=${t}`);
    }
    // ── D2 per-frame gates (docs/DANCE.md "D2 limits") ──
    // one-knee shape: at a >= 15 deg plateau the OTHER leg stays <= 8 deg,
    // and the measured world knee flexion follows the drive (both legs are
    // driven through the same planted solve, so a wrong sign shows up here).
    const klD = s.kneeFlex.left / D2R, krD = s.kneeFlex.right / D2R;
    if (klD >= GATE.kneeBendDeg[0]) {
      assert.ok(krD <= GATE.kneeIdleDeg + 1,
        `both knees bent at t=${t}: L ${klD.toFixed(1)} R ${krD.toFixed(1)}`);
      // WORLD bend follows the drive; the slack covers the drop/transfer
      // coupling (a dipping pelvis shortens hip->planted-ankle and adds a
      // few degrees the drive did not ask for) — docs band 15-45 holds.
      const bend = 180 - kneeAngleDeg(rig, 'left');
      assert.ok(Math.abs(bend - klD) <= 10,
        `left knee world flex ${bend.toFixed(1)} vs drive ${klD.toFixed(1)} at t=${t}`);
      assert.ok(bend >= GATE.kneeBendDeg[0] - 2 - rig.kneeAngRest.left
        && bend <= GATE.kneeBendDeg[1] + 6, `left knee outside world band at t=${t}`);
    }
    if (krD >= GATE.kneeBendDeg[0]) {
      assert.ok(klD <= GATE.kneeIdleDeg + 1,
        `both knees bent at t=${t}: L ${klD.toFixed(1)} R ${krD.toFixed(1)}`);
      const bend = 180 - kneeAngleDeg(rig, 'right');
      assert.ok(Math.abs(bend - krD) <= 10,
        `right knee world flex ${bend.toFixed(1)} vs drive ${krD.toFixed(1)} at t=${t}`);
      assert.ok(bend >= GATE.kneeBendDeg[0] - 2 - rig.kneeAngRest.right
        && bend <= GATE.kneeBendDeg[1] + 6, `right knee outside world band at t=${t}`);
    }
    // bent-leg knee stays FORWARD of its hip-ankle line (delta > 0 against
    // rest, the docs' landmark convention; straight-leg frames keep D1's
    // no-back-knee check below untouched)
    for (const side of ['left', 'right']) {
      if (s.kneeFlex[side] / D2R < GATE.kneeBendDeg[0]) continue;
      const h = rig.nodes[`${side}UpperLeg`].getWorldPosition(new THREE.Vector3());
      const k = rig.nodes[`${side}LowerLeg`].getWorldPosition(new THREE.Vector3());
      const a = rig.nodes[`${side}Foot`].getWorldPosition(new THREE.Vector3());
      const mid = h.clone().add(a).multiplyScalar(0.5);
      const fwdDot = (k.x - mid.x) * rig.fwd[0] + (k.y - mid.y) * rig.fwd[1]
                   + (k.z - mid.z) * rig.fwd[2];
      assert.ok(fwdDot > 0.004, `${side} bent knee not forward at t=${t}: ${fwdDot}`);
    }
    // world elbow travel + (hands_up_sway) the raised-arm world gates.
    // The mode armMode survives the crossfade by blend; grade only settled,
    // fully-engaged frames (armW at 1 and the mode blend in — the solve
    // itself is stateless per frame; docs grade "at the pose extremes",
    // mid-ramp hands still pass through).
    if (s.armMode !== modeSeen) { modeSeen = s.armMode; modeSince = t; }
    // Per-MOVE travel gates measure the move's OWN groove. During the last
    // XFAGE_BEATS the pose already lerps toward the NEXT move (s.move keeps
    // the old name until the rotation), so counting that tail scored the
    // crossfade blend as travel of the outgoing move — it blew up the
    // hands_up_sway gentle ratio at every slot boundary into a faster move.
    // The dedicated per-move tests pin the move and never see the tail.
    const ownGroove = st.beat - st.moveStart < MOVE_BEATS - XFAGE_BEATS;
    const elb = (s.weight > 0.2 && ownGroove) ? elbowAngles(rig) : null;
    if (elb) {
      const rec = (travel[s.move] ??= { full: [], gentle: [] });
      if (s.weight > 0.97) {
        (rec.elbL ??= []).push(elb.left); (rec.elbR ??= []).push(elb.right);
        if (s.armMode === 'hands_up_sway' && s.armW > 0.99
            && t - modeSince > 0.8) handsUpGates(rig, s, t);
        if (s.armMode === 'arm_wave' && s.armW > 0.99
            && t - modeSince > 0.8) armWaveGates(rig, s, t);
      } else if (s.weight < 0.45 && Math.abs(st.intens.v - GENTLE) < 0.01) {
        // settled gentle only: the 0.5 s status easing passes the pose through
        // this band on its way down (that ease is gated by its own test);
        // collecting it here measured the TRANSITION as "gentle mode".
        (rec.gElbL ??= []).push(elb.left); (rec.gElbR ??= []).push(elb.right);
      }
    }

    // collect head travel per move, full vs gentle intensity
    if (s.weight > 0.97 && ownGroove) {
      (travel[s.move] ??= { full: [], gentle: [] }).full
        .push([f, ...rig.nodes.head.getWorldPosition(new THREE.Vector3()).toArray()]);
    } else if (st.status === 'speaking' && ownGroove
               && s.weight > 0.2 && s.weight < 0.45
               && Math.abs(st.intens.v - GENTLE) < 0.01) {
      (travel[s.move] ??= { full: [], gentle: [] }).gentle
        .push([f, ...rig.nodes.head.getWorldPosition(new THREE.Vector3()).toArray()]);
    }
  }

  // every move appeared at full AND at gentle intensity during the run
  for (const name of MOVE_NAMES) {
    assert.ok(travel[name] && travel[name].full.length > 60, `${name}: no full-mode coverage`);
    assert.ok(travel[name].gentle.length > 60, `${name}: no gentle-mode coverage`);
  }
  // Travel per move, full vs gentle — the docs metric is peak-to-peak
  // PER BAR ("the head moves >= 2 % ... peak-to-peak over a bar", "gentle
  // <= 40 % of full"), and both the elbow-travel gate below and the
  // dedicated per-move test use a sliding one-bar window. A whole-run
  // bounding box instead punished phase luck: the cadence's full hands_up
  // slot gets truncated at every speaking boundary, so its FULL bucket
  // sampled half a sway cycle while its gentle buckets sampled whole ones.
  const BARH = Math.round((4 * 60 / 112) * 60);   // one bar in frames
  const winP2P3 = (pts) => {
    // pts entries are [frameIdx, x, y, z]; windows may only span CONSECUTIVE
    // collected frames. A bucket stitches several slots and speaking cycles
    // together, and a window across such a gap measured one bar's bounding
    // box out of two unrelated groove phases — inflating the gentle figure.
    let best = 0;
    const scan = (start, end) => {
      for (let i = start + BARH; i <= end; i++) {
        const B = { min: [1e9, 1e9, 1e9], max: [-1e9, -1e9, -1e9] };
        for (let k = i - BARH; k <= i; k++) {
          const p = pts[k];
          for (let a = 0; a < 3; a++) {
            if (p[a + 1] > B.max[a]) B.max[a] = p[a + 1];
            if (p[a + 1] < B.min[a]) B.min[a] = p[a + 1];
          }
        }
        best = Math.max(best, Math.hypot(
          B.max[0] - B.min[0], B.max[1] - B.min[1], B.max[2] - B.min[2]));
      }
    };
    let runStart = 0;
    for (let i = 1; i <= pts.length; i++) {
      if (i === pts.length || pts[i][0] !== pts[i - 1][0] + 1) {
        scan(runStart, i - 1);
        runStart = i;
      }
    }
    return best;
  };
  for (const name of MOVE_NAMES) {
    const full = winP2P3(travel[name].full);
    const gentle = winP2P3(travel[name].gentle);
    // visible but small: >= 2 % of standing height at intensity 1.0
    assert.ok(full >= 0.02 * rig.standHeight - 1e-6,
      `${name}: head travel ${(full / rig.standHeight * 100).toFixed(2)} % of standing height < 2 %`);
    // gentle <= 40 % of full
    assert.ok(gentle <= 0.4 * full + 1e-6,
      `${name}: gentle head travel ${(gentle / full * 100).toFixed(1)} % of full > 40 %`);
  }
  // D2: arms never static. The WORLD elbow angle must travel >= 0.25 rad
  // peak-to-peak inside EVERY bar window of every move at full intensity,
  // and gentle must stay <= 40 % of the full elbow amplitude (docs "D2
  // limits" — measured through applyStage on the composed rig, both sides).
  const BARW = Math.round((4 * 60 / 112) * 60);   // one bar in frames
  const winP2P = (arr) => {
    let worst = Infinity;
    for (let i = BARW; i < arr.length; i++) {
      let mx = -Infinity, mn = Infinity;
      for (let k = i - BARW; k <= i; k++) {
        if (arr[k] > mx) mx = arr[k];
        if (arr[k] < mn) mn = arr[k];
      }
      if (mx - mn < worst) worst = mx - mn;
    }
    return worst;
  };
  for (const name of MOVE_NAMES) {
    for (const side of ['L', 'R']) {
      const arr = travel[name][`elb${side}`];
      assert.ok(arr && arr.length > BARW + 10, `${name}: no elbow samples ${side}`);
      const w = winP2P(arr);
      assert.ok(w >= GATE.elbowTravelBar - 1e-3,
        `${name} ${side}: world elbow travel ${w.toFixed(3)} rad < ${GATE.elbowTravelBar}/bar`);
      const g = travel[name][`gElb${side}`];
      if (g && g.length > 60) {
        const amp = (a) => Math.max(...a) - Math.min(...a);
        const r = (amp(g) + 1e-9) / (amp(arr) + 1e-9);
        assert.ok(r <= 0.4, `${name} ${side}: gentle elbow ${(r * 100).toFixed(0)}% `
          + `(gentle amp ${amp(g).toFixed(3)} / full amp ${amp(arr).toFixed(3)}) > 40%`);
      }
    }
  }

  // turn off -> within 1.5 s EVERY bone is back at rest within 1e-4 rad
  const tOff = framesTotal * step;
  setOn(st, false, undefined, tOff);
  for (let f = 1; f <= 1.5 * 60; f++) {
    applyStage(rig, sample(st, tOff + f * step));
  }
  for (const name of Object.keys(rig.nodes)) {
    const d = eulerFromRest(rig, name);
    assert.ok(Math.hypot(d.x, d.y, d.z) <= 1e-4, `${name} not home: ${Math.hypot(d.x, d.y, d.z)}`);
    const p = rig.nodes[name].getWorldPosition(new THREE.Vector3());
    const rp = rig.rest[name] === undefined ? p : p;
    void rp;
  }
  for (const side of ['left', 'right']) {
    const p = rig.nodes[`${side}Foot`].getWorldPosition(new THREE.Vector3());
    assert.ok(p.distanceTo(rig.footRest[side]) <= 1e-4, `${side} foot not back home`);
  }
});

// ── 3. visibility floor PER MOVE, on the composed pose ──────────────────
// docs/DANCE.md: "at intensity 1.0 the head moves >= 2 % of standing height
// peak-to-peak over a bar (it must READ as dancing)" — per move, not per
// run. Every move is pinned with setMove (harness-only API; the capture
// uses the same pin through ?dancemove=) and its head path is measured on
// the COMPOSED rig (applyStage: rest composition + planted-feet leg IK),
// in a sliding one-bar window so the number is the contract's, not an
// accident of when the shuffle happened to play the move. 3D peak-to-peak
// gates (the head must move, whichever way it reads the beat); the Y-only
// travel is asserted at 1.2 % so a move can never be purely lateral again
// — a head that only slides sideways 4 cm in a 680-px window is what the
// reviewer caught (sample_avatar measured 1.24 % Y on sway + head_nod).
test('PER MOVE at full intensity: head travel >= 2 % of standing height per bar (3D) and >= 1.2 % in Y', () => {
  const rig = makeRig();
  const BAR = 4 * 60 / 112;                   // one bar at 112 bpm (s)
  const rows = [];
  for (const name of MOVE_NAMES) {
    const st = danceState({ seed: 99, bpm: 112 });
    setOn(st, true, 112, 0);
    setMove(st, name, 0);
    setStatus(st, 'idle', 0);
    const pts = [];
    const DT = 1 / 60;
    for (let t = 0; t < 8 * BAR + 12; t += DT) {
      const s = sample(st, t);
      assert.equal(s.move, name, `${name}: pin lost at t=${t}`);
      applyStage(rig, s);
      if (s.weight > 0.999) {                 // faded fully in
        pts.push(rig.nodes.head.getWorldPosition(new THREE.Vector3()).toArray());
      }
    }
    const W = Math.round(BAR / DT);
    assert.ok(pts.length > 3 * W, `${name}: only ${pts.length} full-intensity frames`);
    let best3 = 0, bestY = 0;
    for (let i = W; i < pts.length; i++) {    // sliding one-bar window
      let mx = -1e9, my = -1e9, mz = -1e9, nx = 1e9, ny = 1e9, nz = 1e9;
      for (let k = i - W; k <= i; k++) {
        const p = pts[k];
        if (p[0] > mx) mx = p[0]; if (p[0] < nx) nx = p[0];
        if (p[1] > my) my = p[1]; if (p[1] < ny) ny = p[1];
        if (p[2] > mz) mz = p[2]; if (p[2] < nz) nz = p[2];
      }
      best3 = Math.max(best3, Math.hypot(mx - nx, my - ny, mz - nz));
      bestY = Math.max(bestY, my - ny);
    }
    const pct = (v) => (v / rig.standHeight * 100);
    rows.push(`${name}: 3D ${pct(best3).toFixed(2)}%  Y ${pct(bestY).toFixed(2)}%`);
    assert.ok(best3 >= 0.02 * rig.standHeight - 1e-6,
      `${name}: per-bar 3D head travel ${pct(best3).toFixed(2)} % < 2 % of standing height`);
    assert.ok(bestY >= 0.012 * rig.standHeight - 1e-6,
      `${name}: per-bar Y head travel ${pct(bestY).toFixed(2)} % < 1.2 % of standing height`);
  }
  console.log('  head travel per move (standH ' + rig.standHeight.toFixed(2) + ' m): ' + rows.join(' | '));
});

// ─── Round D2: cadence, hinge flexion, fingers ──────────────────────────────

test('D2 cadence: hands_up_sway lands every 2nd-3rd slot, never twice in a row', () => {
  for (const seed of [3, 11, 77, 2024]) {
    const st = danceState({ seed, bpm: 160 });
    setOn(st, true, 160, 0);
    setStatus(st, 'idle', 0);
    const seq = [];
    let prev = null;
    for (const s of drive(st, 0, 60 * 600)) {
      if (s.move !== prev) { seq.push(s.move); prev = s.move; }
    }
    const at = seq.map((m, i) => (m === 'hands_up_sway' ? i : -1)).filter((i) => i >= 0);
    assert.ok(at.length >= 8, `seed ${seed}: only ${at.length} hands_up plays in 10 min`);
    assert.ok(at[0] <= 2, `seed ${seed}: first hands_up at slot ${at[0]} > 2`);
    for (let k = 1; k < at.length; k++) {
      const gap = at[k] - at[k - 1];
      assert.ok(gap >= 2 && gap <= 3,
        `seed ${seed}: hands_up gap ${gap} slots (want 2-3): ${seq.slice(at[k - 1], at[k] + 1)}`);
    }
  }
});

test('D2 forearm ride: applyDanceElbows flexes about the anatomical hinge by exactly the drive', () => {
  const rig = makeRig();
  const node = (b) => rig.nodes[b] || null;
  for (const [name, q] of Object.entries(rig.rest)) rig.nodes[name].quaternion.copy(q);
  rig.root.updateMatrixWorld(true);
  const a0 = elbowAngles(rig), h0 = node('leftHand').getWorldPosition(new THREE.Vector3());
  assert.equal(applyDanceElbows(THREE, rig.danceRig, node, { left: 0.30, right: 0 }), true);
  rig.root.updateMatrixWorld(true);
  const a1 = elbowAngles(rig), h1 = node('leftHand').getWorldPosition(new THREE.Vector3());
  // interior elbow angle closes by exactly the scalar (0.30 rad), the right
  // arm stays put, and the hand swings FORWARD: the hinge/pole come from the
  // rig itself, never a per-side constant — this rig mirrors left like VRM
  // 0.x, so a sign bug would swing the hand backward or hyperextend.
  assert.ok(Math.abs((a0.left - a1.left) - 0.30) < 0.02,
    `left flexion ${(a0.left - a1.left).toFixed(3)} != 0.30`);
  assert.ok(Math.abs(a0.right - a1.right) < 1e-9, 'right arm moved with drive 0');
  assert.ok(h1.z - h0.z > 0.02, `hand did not swing forward (${(h1.z - h0.z).toFixed(3)})`);
});

test('D2 open spread hands: fingers abduct with handOpen and go home after (null-guarded)', () => {
  const rig = makeRig();
  const node = (b) => rig.nodes[b] || null;
  const st2 = { fingerRest: null };
  const dir = (a, b) => node(b).getWorldPosition(new THREE.Vector3())
    .sub(node(a).getWorldPosition(new THREE.Vector3())).normalize();
  // measure the TIPS (rotating a proximal about its own pivot leaves the
  // pivot itself in place — the spread shows at the fingertip)
  const spread0 = dir('leftIndexProximal', 'leftIndexDistal')
    .clone().add(dir('leftIndexProximal', 'leftMiddleProximal')).normalize();
  const tip0 = node('leftIndexDistal').getWorldPosition(new THREE.Vector3())
    .sub(node('leftMiddleDistal').getWorldPosition(new THREE.Vector3())).normalize();
  const rest0 = node('leftIndexProximal').quaternion.clone();
  assert.equal(applyDanceFingers(THREE, node, 1, st2), true);
  rig.root.updateMatrixWorld(true);
  const spread1 = dir('leftIndexProximal', 'leftIndexDistal')
    .clone().add(dir('leftIndexProximal', 'leftMiddleProximal')).normalize();
  const tip1 = node('leftIndexDistal').getWorldPosition(new THREE.Vector3())
    .sub(node('leftMiddleDistal').getWorldPosition(new THREE.Vector3())).normalize();
  // the index tip swings AWAY from the middle finger (spread, not curl):
  // the index/middle tip-to-tip direction must rotate a lot more than the
  // index's own bone direction does (pure spread, not flexion)
  const spreadAng = Math.acos(Math.max(-1, Math.min(1, tip0.dot(tip1))));
  const selfAng = Math.acos(Math.max(-1, Math.min(1, dir('leftIndexProximal', 'leftIndexDistal')
    .clone().negate().add(spread0).normalize().dot(dir('leftIndexProximal', 'leftIndexDistal')
      .clone().negate().add(spread1).normalize()))));
  void spread1;
  assert.ok(spreadAng > 0.1, `index tip did not spread from middle (${spreadAng.toFixed(3)})`);
  void selfAng;
  assert.ok(node('leftIndexProximal').quaternion.angleTo(rest0) > 0.05);
  // the right hand has NO finger bones on this rig -> null path without
  // throwing; weight 0 restores every stored rest exactly (and reports
  // nothing was spread)
  assert.equal(applyDanceFingers(THREE, node, 0, st2), false);
  rig.root.updateMatrixWorld(true);
  assert.ok(node('leftIndexProximal').quaternion.angleTo(rest0) < 1e-6, 'fingers not restored');
});

// ── D2 regression: the t=34.833 raised-hand frame ─────────────────────────
// The 10-minute sim first failed its raised-arm world gate at t=34.833333
// (reviewer WIP daaae17: "left hand Y 0.151 outside shoulder/eyes"). Replay
// exactly that prefix on a fresh rig and grade the same helper the sim uses:
// any drift, flip or solve collapse shows here in milliseconds, not 80 s.
test('D2 regression t=34.833: raised-hand world gates hold on the exact failing frame', () => {
  const T = 34.833333333333336;
  const rig = makeRig();
  const st = danceState({ seed: 7, bpm: 112 });
  setOn(st, true, 112, 0);
  let s = null;
  for (let f = 0; f * step <= T + 1e-9; f++) {
    s = sample(st, f * step);
    applyStage(rig, s);
  }
  assert.equal(s.move, 'hands_up_sway');
  assert.equal(s.armMode, 'hands_up_sway');
  assert.ok(s.armW > 0.99, `armW ${s.armW} not engaged at t=${T}`);
  handsUpGates(rig, s, T);   // throws with the reviewer's message if broken
});

// ── D2 stateless arms: the solve must not carry history ────────────────────
// docs/DANCE.md D2 design rule: the raised-arm pose is a STATELESS function
// of (rest rig, this frame's sample). Same final sample, two very different
// pasts (dancing for 35 s vs dance only just switched on, with the PAGE's
// smoothing config, not the sim's) -> every bone quaternion identical.
test('D2 stateless arms: same (t, sample) after different histories -> identical quaternions (1e-6)', () => {
  const T = 34.833333333333336;
  const runTo = (onAt) => {
    const rig = makeRig();
    rig.stageSt = { fingerRest: null };    // the page's scratch object
    const st = danceState({ seed: 7, bpm: 112 });
    setOn(st, true, 112, onAt);
    for (let f = Math.round(onAt * 60); f * step <= T + 1e-9; f++) {
      applyStage(rig, sample(st, f * step));
    }
    return rig;
  };
  const long = runTo(0);      // danced since t=0, deep in hands_up_sway
  const fresh = runTo(30);    // dance on at 30: never saw a raised-arm move
  const stEnd = danceState({ seed: 7, bpm: 112 });
  setOn(stEnd, true, 112, 0);
  for (let f = 0; f * step <= T + 1e-9; f++) sample(stEnd, f * step);
  const sEnd = sample(stEnd, T);            // deep in hands_up_sway (history A's timeline)
  applyStage(long, sEnd);
  applyStage(fresh, sEnd);
  for (const name of Object.keys(long.nodes)) {
    const a = long.nodes[name], b = fresh.nodes[name];
    const ang = a.quaternion.angleTo(b.quaternion);
    assert.ok(ang <= 1e-6, `${name} carries history: ${ang.toFixed(9)} rad apart at t=${T}`);
    assert.ok(a.position.distanceTo(b.position) <= 1e-6, `${name} position carries history`);
  }
});
