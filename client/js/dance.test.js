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
  MOVES, MOVE_NAMES, MOVE_BEATS, GENTLE, GATES, FADE_ONOFF, FADE_BUSY,
  BPM_MIN, BPM_MAX,
} from './dance.js';
import { solveHopLegs } from './legs.js';
import { quatFromFrames, anatomicalPole } from './ik.js';

const D2R = Math.PI / 180;
// docs/DANCE.md gate values (the contract, not the module's tighter clamps)
const GATE = {
  headYaw: 0.25, headPitch: [-0.15, 0.2], headRoll: 0.12,
  torsoTotal: 8 * D2R, hipsYaw: 0.25, hipsRoll: 0.12,
  upperArm: 0.6, forearm: 1.6,
  hipsY: [-0.04, 0], hipsX: 0.03, footDrift: 0.015,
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
    return drive(st, 0, 60 * 45).map((s) =>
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
function makeRig() {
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
  const neck = mk('neck', chest, 0, 0.1, 0);
  mk('head', neck, 0, 0.1, 0);
  for (const [side, s] of [['left', -1], ['right', 1]]) {
    const up = mk(`${side}UpperLeg`, hips, s * 0.09, 0, 0);
    const lo = mk(`${side}LowerLeg`, up, 0, -0.45, 0);
    mk(`${side}Foot`, lo, 0, -0.44, 0);
    const ua = mk(`${side}UpperArm`, chest, s * 0.18, 0.16, 0);
    const la = mk(`${side}LowerArm`, ua, 0, -0.26, 0);
    mk(`${side}Hand`, la, 0, -0.24, 0);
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
  return { root, nodes, rest, restPos, footRest, headRest, standHeight, legs, fwd };
}
const norm = (v) => {
  const l = Math.hypot(...v);
  return l > 1e-9 ? [v[0] / l, v[1] / l, v[2] / l] : [0, 0, 0];
};

// The page-application stage, mirrored: reset to rest, compose clamped
// quaternion offsets ON TOP of rest (never +=), dip the hips, bend the knees
// through the planted-feet leg IK (legs.js + the twist-locked ik.js frame).
const _q1 = new THREE.Quaternion(), _q2 = new THREE.Quaternion();
const _e1 = new THREE.Euler(), _v1 = new THREE.Vector3();
function applyStage(rig, s) {
  for (const name of Object.keys(rig.nodes)) {
    rig.nodes[name].quaternion.copy(rig.rest[name]);
    rig.nodes[name].position.copy(rig.restPos[name]);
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
  const danced = Math.abs(s.hipsY) > 1e-4 || Math.abs(s.hipsX) > 1e-4 || !!s.offsets.hips;
  if (danced) {
    const legs = {};
    for (const side of ['left', 'right']) {
      const leg = rig.legs[side];
      legs[side] = { hip: leg.hip, knee: leg.knee, ankle: leg.ankle,
                     hipLive: rig.nodes[`${side}UpperLeg`].getWorldPosition(_v1).toArray() };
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
    }
    rig.root.updateMatrixWorld(true);
  }
}

const eulerFromRest = (rig, name) => {
  _q2.copy(rig.rest[name]).invert().multiply(rig.nodes[name].quaternion);
  return _e1.setFromQuaternion(_q2.clone(), 'XYZ');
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
    // gate: arms
    for (const side of ['left', 'right']) {
      const ua = eulerFromRest(rig, `${side}UpperArm`);
      assert.ok(Math.hypot(ua.x, ua.y, ua.z) <= GATE.upperArm + EPS, `${side} upper arm at t=${t}`);
      const la = eulerFromRest(rig, `${side}LowerArm`);
      assert.ok(Math.hypot(la.x, la.y, la.z) <= GATE.forearm + EPS, `${side} forearm at t=${t}`);
    }
    // gate: feet planted — world drift <= 1.5 cm from the pre-dance spot
    for (const side of ['left', 'right']) {
      const p = rig.nodes[`${side}Foot`].getWorldPosition(new THREE.Vector3());
      assert.ok(p.distanceTo(rig.footRest[side]) <= GATE.footDrift + EPS,
        `${side} foot drifted ${p.distanceTo(rig.footRest[side])} m at t=${t} (hipsY=${s.hipsY})`);
    }

    // collect head travel per move, full vs gentle intensity
    if (s.weight > 0.97) {
      (travel[s.move] ??= { full: [], gentle: [] }).full
        .push(rig.nodes.head.getWorldPosition(new THREE.Vector3()).toArray());
    } else if (st.status === 'speaking' && s.weight > 0.2 && s.weight < 0.45) {
      (travel[s.move] ??= { full: [], gentle: [] }).gentle
        .push(rig.nodes.head.getWorldPosition(new THREE.Vector3()).toArray());
    }
  }

  // every move appeared at full AND at gentle intensity during the run
  for (const name of MOVE_NAMES) {
    assert.ok(travel[name] && travel[name].full.length > 60, `${name}: no full-mode coverage`);
    assert.ok(travel[name].gentle.length > 60, `${name}: no gentle-mode coverage`);
  }
  const p2p = (pts) => {
    let m = 0;
    const B = { min: [1e9, 1e9, 1e9], max: [-1e9, -1e9, -1e9] };
    for (const [x, y, z] of pts) {
      B.min[0] = Math.min(B.min[0], x); B.max[0] = Math.max(B.max[0], x);
      B.min[1] = Math.min(B.min[1], y); B.max[1] = Math.max(B.max[1], y);
      B.min[2] = Math.min(B.min[2], z); B.max[2] = Math.max(B.max[2], z);
    }
    return Math.hypot(B.max[0] - B.min[0], B.max[1] - B.min[1], B.max[2] - B.min[2]);
  };
  for (const name of MOVE_NAMES) {
    const full = p2p(travel[name].full), gentle = p2p(travel[name].gentle);
    // visible but small: >= 2 % of standing height at intensity 1.0
    assert.ok(full >= 0.02 * rig.standHeight - 1e-6,
      `${name}: head travel ${(full / rig.standHeight * 100).toFixed(2)} % of standing height < 2 %`);
    // gentle <= 40 % of full
    assert.ok(gentle <= 0.4 * full + 1e-6,
      `${name}: gentle head travel ${(gentle / full * 100).toFixed(1)} % of full > 40 %`);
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
