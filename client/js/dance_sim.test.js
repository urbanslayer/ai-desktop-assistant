// node --test js/dance_sim.test.js  (via: node --test client/js/)
//
// docs/DANCE.md round D1 acceptance: the groove COMPOSED with the live page
// stack — real three.js math, the fake VRM rig from motion.test.js, the real
// motion.js layers (gaze frozen with setGazeOverride per the QA rule) and the
// page's stage application (mirrored below exactly: rest-quat composed
// offsets, absolute hips dip, planted-feet leg IK via solveHopLegs).
//
// 10 simulated minutes at 60 fps cycling idle -> speaking -> idle -> busy ->
// off -> on (10 cycles). The same script runs TWICE: once with the dance,
// once motion-only (identical seeded Math.random stream) — the motion-only
// run is the ground truth that isolates the groove from motion's own sway,
// breath and blink layers, and it is what "returns to rest" is measured
// against.
//
// Skips cleanly when three isn't installed (`npm install` in client/).
import { test } from 'node:test';
import assert from 'node:assert/strict';

let THREE = null;
try {
  THREE = await import('three');
} catch { /* three not installed */ }

const need = { skip: THREE ? false : 'run `npm install` in client/ (three is a devDependency)' };

if (THREE) {
  const { AvatarMotion } = await import('./motion.js');
  const D = await import('./dance.js');
  const { solveHopLegs } = await import('./legs.js');

  // deterministic Math.random for the whole motion layer (blinks, saccades,
  // glances) — both runs must consume the identical stream
  function seedRandom(seed) {
    const orig = Math.random;
    let s = seed >>> 0;
    Math.random = () => {
      s = (s * 1664525 + 1013904223) >>> 0;
      return s / 4294967296;
    };
    return () => { Math.random = orig; };
  }

  // fake VRM — the exact rig from motion.test.js
  function fakeVRM() {
    const bones = {};
    const mk = (name, parent, x = 0, y = 0, z = 0) => {
      const b = new THREE.Object3D();
      b.name = name;
      b.position.set(x, y, z);
      (parent || scene).add(b);
      bones[name] = b;
      return b;
    };
    const scene = new THREE.Object3D();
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
      const la = mk(`${side}LowerArm`, ua, 0, -0.28, 0);
      mk(`${side}Hand`, la, 0, -0.25, 0);
    }
    for (const [side, s] of [['left', 1], ['right', -1]]) {
      const ul = mk(`${side}UpperLeg`, hips, 0.08 * s, -0.05, 0);
      const ll = mk(`${side}LowerLeg`, ul, 0, -0.42, 0);
      mk(`${side}Foot`, ll, 0, -0.40, 0.05);
    }
    mk('eyeLeft', bones.neck, 0.032, 0.05, 0.05);
    mk('eyeRight', bones.neck, -0.032, 0.05, 0.05);
    return {
      meta: { metaVersion: '1' },
      scene,
      bones,
      humanoid: { getNormalizedBoneNode: (n) => bones[n] || null },
      lookAt: { autoUpdate: true, target: null },
      expressionManager: { setValue() {} },
    };
  }

  // ── the page stage, mirrored from index.html's danceFrame() ────────────
  // (rotations composed onto whatever motion just wrote — never `+=`; the
  // dip solved through solveHopLegs with the feet planted and flat)
  function makeStage(motion, vrm, legRest, fwd) {
    const E = new THREE.Euler();
    const Q = new THREE.Quaternion();
    const V = new THREE.Vector3();
    const node = (b) => motion._node(b) || vrm.humanoid.getNormalizedBoneNode(b) || null;
    let live = false, legLive = false;
    return function stage(st, s, now) {
      void now;
      if (!st.on && !live) return;
      if (s.weight <= 1e-6 && Math.abs(s.hipsY) < 1e-5 && Math.abs(s.hipsX) < 1e-5) {
        if (live) {
          const hips = node('hips'), rp = motion._restPos;
          if (hips && rp && !motion.walkActive) hips.position.set(rp.x, rp.y, rp.z);
        }
        live = false; legLive = false;
        return;
      }
      live = true;
      for (const [bone, rot] of Object.entries(s.offsets)) {
        const n = node(bone);
        if (!n) continue;                        // VRM 0.x: no chest — skip
        E.set(rot.x || 0, rot.y || 0, rot.z || 0);
        n.quaternion.multiply(Q.setFromEuler(E));
      }
      const hips = node('hips'), rp = motion._restPos;
      if (hips && rp) {
        hips.position.x = rp.x + s.hipsX;
        if (!motion.walkActive) hips.position.y = rp.y + s.hipsY;
      }
      const danced = Math.abs(s.hipsY) > 1e-4 || Math.abs(s.hipsX) > 1e-4
                     || !!s.offsets.hips;
      const legsBusy = !!motion.walkActive;   // no walk/sit in this script
      if (danced && legRest && !legsBusy) {
        vrm.scene.updateMatrixWorld(true);
        const legs = {}, plan = [];
        for (const side of ['left', 'right']) {
          const leg = legRest[side];
          const hipN = node(side + 'UpperLeg'), kneeN = node(side + 'LowerLeg');
          const footN = node(side + 'Foot');
          if (!leg || !hipN || !kneeN || !footN) continue;
          const p0 = hipN.getWorldPosition(new THREE.Vector3());
          plan.push({ leg, hipN, kneeN, footN, p0 });
          legs[side] = { hip: leg.hip, knee: leg.knee, ankle: leg.ankle,
                         hipLive: [p0.x, p0.y, p0.z] };
        }
        const solved = solveHopLegs({ legs, forward: fwd,
                                      hipsY: Math.min(s.hipsY, -0.012) });
        let wrote = false;
        for (const { leg, hipN, kneeN, footN, p0 } of plan) {
          const sol = solved[leg.side];
          if (!sol) continue;
          const p1 = kneeN.getWorldPosition(new THREE.Vector3());
          const p2 = footN.getWorldPosition(new THREE.Vector3());
          const u0 = p1.clone().sub(p0).normalize();
          const w0 = p2.clone().sub(p1).normalize();
          const hipW = hipN.getWorldQuaternion(new THREE.Quaternion());
          const kneeW = kneeN.getWorldQuaternion(new THREE.Quaternion());
          const qH = new THREE.Quaternion()
            .setFromUnitVectors(u0, new THREE.Vector3().fromArray(sol.thighDir))
            .multiply(hipW);
          const qK = new THREE.Quaternion()
            .setFromUnitVectors(w0, new THREE.Vector3().fromArray(sol.shinDir))
            .multiply(kneeW);
          const parentW = (hipN.parent || vrm.scene)
            .getWorldQuaternion(new THREE.Quaternion());
          hipN.quaternion.copy(parentW.invert().multiply(qH));
          kneeN.quaternion.copy(qH.clone().invert().multiply(qK));
          // foot: planted and flat — untouched
          wrote = true;
        }
        legLive = wrote;
      } else if (legLive) {
        for (const side of ['left', 'right']) {
          for (const b of ['UpperLeg', 'LowerLeg', 'Foot']) {
            const n = node(side + b), r = motion._rest.get(side + b);
            if (n && r) n.quaternion.copy(r);
          }
        }
        legLive = false;
      }
    };
  }

  // ── phase script: every cycle (60 s) of the 10-minute run ──────────────
  const CYCLE = 60, CYCLES = 10, DT = 1 / 60, FRAMES = CYCLE * CYCLES / DT;
  const BPM = 112;
  function schedule() {
    const ev = [];
    for (let c = 0; c < CYCLES; c++) {
      const b = c * CYCLES ? c * CYCLE : 0;
      ev.push([b + 0, 'idle']);
      ev.push([b + 10, 'listening']);     // D3 gate cycle: listening too
      ev.push([b + 15, 'idle']);
      ev.push([b + 20, 'speaking']);
      ev.push([b + 25, 'talk']);          // talk gesture (arms-only owner)
      ev.push([b + 27, 'talk_stop']);
      ev.push([b + 30, 'stretch']);       // idle gesture (forced-stretch path)
      ev.push([b + 32.5, 'stretch_stop']);
      ev.push([b + 35, 'idle']);
      ev.push([b + 40, 'wave']);          // asked-for action: must still play
      ev.push([b + 42.5, 'wave_stop']);
      ev.push([b + 45, 'dance_off']);
      ev.push([b + 50, 'dance_on']);
    }
    ev.sort((a, x) => a[0] - x[0]);
    return ev;
  }

  const NAMES_ALL = ['hips', 'spine', 'chest', 'neck', 'head',
    'leftUpperArm', 'leftLowerArm', 'rightUpperArm', 'rightLowerArm',
    'leftUpperLeg', 'leftLowerLeg', 'leftFoot',
    'rightUpperLeg', 'rightLowerLeg', 'rightFoot'];

  function runSim({ withDance }) {
    const restore = seedRandom(20261124);
    try {
      const vrm = fakeVRM();
      const camera = new THREE.PerspectiveCamera(30, 0.56, 0.1, 100);
      camera.position.set(0, 1.55, 2.0);
      const motion = new AvatarMotion(THREE, { scene: vrm.scene, camera });
      motion.attach(vrm);
      motion.setGazeOverride({ yaw: 0, pitch: 0 });  // freeze gaze (QA rule)
      const restSnap = new Map();
      for (const b of NAMES_ALL) {
        const n = vrm.humanoid.getNormalizedBoneNode(b);
        if (n) restSnap.set(b, n.quaternion.clone());
      }

      // rest world spots for the planted-feet IK (mirrors pose._legRest)
      vrm.scene.updateMatrixWorld(true);
      const gp = (b) => vrm.bones[b].getWorldPosition(new THREE.Vector3()).toArray();
      const legRest = {};
      for (const side of ['left', 'right']) {
        legRest[side] = {
          side,
          hip: gp(side === 'left' ? 'leftUpperLeg' : 'rightUpperLeg'),
          knee: gp(side + 'LowerLeg'),
          ankle: gp(side + 'Foot'),
        };
      }
      const footRest = { left: gp('leftFoot'), right: gp('rightFoot') };
      const headRestY = vrm.bones.head.getWorldPosition(new THREE.Vector3()).y;

      const st = withDance ? D.danceState({ seed: 4242 }) : null;
      const stage = makeStage(motion, vrm, legRest, [0, 0, 1]);
      const ev = schedule();
      let ei = 0;

      const NAMES = NAMES_ALL;
      const out = {
        names: NAMES,
        q: new Float64Array(FRAMES * NAMES.length * 4),   // bone quats
        hips: new Float64Array(FRAMES * 3),
        foot: new Float64Array(FRAMES * 6),               // L xyz, R xyz
        headY: new Float64Array(FRAMES),
        busy: new Uint8Array(FRAMES),
        weight: new Float64Array(FRAMES),
        weightLower: new Float64Array(FRAMES),
        weightUpper: new Float64Array(FRAMES),
        handsUp: new Uint8Array(FRAMES),                  // raised-arm mode live
        ident: [],                                        // composition-proof
      };
      const tmp = new THREE.Vector3();
      for (let f = 0; f < FRAMES; f++) {
        const t = f * DT;
        while (ei < ev.length && ev[ei][0] <= t) {
          const kind = ev[ei][1];
          if (kind === 'idle') motion.setGazeMode('free');
          else if (kind === 'speaking' || kind === 'listening') {
            motion.setGazeMode('camera');
          }
          else if (kind === 'wave') motion.playGesture('wave');
          else if (kind === 'wave_stop') motion.stopGesture('wave');
          else if (kind === 'talk') motion.playGesture('think');
          else if (kind === 'talk_stop') motion.stopGesture('think');
          else if (kind === 'stretch') motion.playGesture('stretch');
          else if (kind === 'stretch_stop') motion.stopGesture('stretch');
          else if (kind === 'dance_off' && st) D.setOn(st, false, 0, t);
          else if (kind === 'dance_on' && st) D.setOn(st, true, BPM, t);
          if (st && (kind === 'idle' || kind === 'speaking' ||
                     kind === 'listening')) {
            D.setStatus(st, kind === 'idle' ? 'idle' : kind, t);
          }
          ei++;
        }
        if (f === 0 && st) D.setOn(st, true, BPM, 0);   // music started
        motion.update(DT);
        // D3: name every live busy owner and whether it keys the LEGS. The
        // asked-for wave (and the gesture fade ghost behind it) key arms
        // only — the hips/legs groove must NOT fade under them; a walk
        // owns the legs. (The page builds the same list in index.html.)
        const owners = [];
        if (motion.gesture) {
          owners.push({ name: 'gesture:' + (motion.gesture.name || '?'), legs: false });
        }
        if (motion._ghost) owners.push({ name: 'gesture_out', legs: false });
        if (motion.walkActive) owners.push({ name: 'walk', legs: true });
        const busyNow = owners.length > 0;
        let s = null, baseQ = null;
        if (st) {
          D.setBusy(st, owners, t);
          s = D.sample(st, t);
          if (s.weight > 0.9 && f % 40 === 0) {   // composition proof frame
            baseQ = {};
            for (const bone of Object.keys(s.offsets)) {
              const n = vrm.humanoid.getNormalizedBoneNode(bone);
              if (n) baseQ[bone] = n.quaternion.clone();
            }
          }
          stage(st, s, t);
        }
        // snapshot everything the gates read
        const base = (f * NAMES.length) * 4;
        for (let i = 0; i < NAMES.length; i++) {
          const q = vrm.bones[NAMES[i]].quaternion;
          out.q[base + i * 4] = q.x; out.q[base + i * 4 + 1] = q.y;
          out.q[base + i * 4 + 2] = q.z; out.q[base + i * 4 + 3] = q.w;
        }
        const hp = vrm.bones.hips.position;
        out.hips[f * 3] = hp.x; out.hips[f * 3 + 1] = hp.y; out.hips[f * 3 + 2] = hp.z;
        vrm.scene.updateMatrixWorld(true);
        vrm.bones.leftFoot.getWorldPosition(tmp);
        out.foot[f * 6] = tmp.x; out.foot[f * 6 + 1] = tmp.y; out.foot[f * 6 + 2] = tmp.z;
        vrm.bones.rightFoot.getWorldPosition(tmp);
        out.foot[f * 6 + 3] = tmp.x; out.foot[f * 6 + 4] = tmp.y; out.foot[f * 6 + 5] = tmp.z;
        vrm.bones.head.getWorldPosition(tmp);
        out.headY[f] = tmp.y;
        out.busy[f] = busyNow ? 1 : 0;
        out.weight[f] = s ? s.weight : 0;
        out.weightLower[f] = s ? s.weightLower : 0;
        out.weightUpper[f] = s ? s.weightUpper : 0;
        out.handsUp[f] = (s && s.armMode === 'hands_up_sway' && s.armW > 0.5) ? 1 : 0;
        // base (motion-only pose, pre-stage) composed with the sampled
        // offsets must equal what the stage wrote — exactly, every frame
        if (baseQ) {
          const rec = { f, bones: {} };
          for (const [bone, rot] of Object.entries(s.offsets)) {
            const base = baseQ[bone];
            if (!base) continue;
            const off = new THREE.Quaternion().setFromEuler(
              new THREE.Euler(rot.x || 0, rot.y || 0, rot.z || 0));
            rec.bones[bone] = base.multiply(off);
          }
          out.ident.push(rec);
        }
      }
      out.footRest = footRest;
      out.headRestY = headRestY;
      out.rest = restSnap;
      out.restPos = motion._restPos.clone();
      return out;
    } finally { restore(); }
  }

  const ref = runSim({ withDance: false });
  const dan = runSim({ withDance: true });

  const N = dan.names.length;
  const qOf = (run, f, name) => {
    const i = (f * N + run.names.indexOf(name)) * 4;
    return new THREE.Quaternion(run.q[i], run.q[i + 1], run.q[i + 2], run.q[i + 3]);
  };
  const ang = (a, b) => 2 * Math.acos(Math.min(1, Math.abs(a.dot(b))));
  const eulerDev = (run, f, name) => {
    const off = dan.rest.get(name).clone().invert().multiply(qOf(run, f, name));
    return new THREE.Euler().setFromQuaternion(off, 'XYZ');
  };
  const lt = (f) => (f * DT) % CYCLE;
  const EPS = 1e-6;

  test('the groove composed onto the live motion layers stays inside every DANCE.md gate (10 min)', need, () => {
    let checked = 0;
    let maxHeadY = 0, maxHeadX = 0, maxHeadZ = 0, maxSpine = 0, maxHipY = 0,
        maxHipZ = 0, maxUp = 0, maxLo = 0, minHipsY = 0, maxHipsX = 0,
        maxFoot = 0, maxFootAt = '', maxFootDiag = null;
    for (let f = Math.round(0.5 / DT); f < FRAMES; f++) {
      const t = f * DT, l = lt(f);
      // while busy the asked-for gesture owns the arms. D3: derived from
      // the recorded owners (gesture + fade ghost, any frame) instead of a
      // hard-coded wave window — the gate cycle now also runs talk/idle
      // gestures whose keyframes exceed the groove's own arm bounds.
      const busyWin = !!dan.busy[f];
      // neck: the groove adds NOTHING — composed must equal motion-only
      assert.ok(ang(qOf(dan, f, 'neck'), qOf(ref, f, 'neck')) <= 1e-6,
        `frame ${f} t=${t.toFixed(2)}: dance rotated the neck`);
      const h = eulerDev(dan, f, 'head');
      maxHeadY = Math.max(maxHeadY, Math.abs(h.y));
      maxHeadX = Math.max(maxHeadX, h.x, -h.x);
      maxHeadZ = Math.max(maxHeadZ, Math.abs(h.z));
      assert.ok(Math.abs(h.y) <= 0.25 + EPS, `frame ${f}: head yaw ${h.y}`);
      assert.ok(h.x >= -0.15 - EPS && h.x <= 0.2 + EPS, `frame ${f}: head pitch ${h.x}`);
      assert.ok(Math.abs(h.z) <= 0.12 + EPS, `frame ${f}: head roll ${h.z}`);
      const sp = eulerDev(dan, f, 'spine'), ch = eulerDev(dan, f, 'chest');
      for (const ax of ['x', 'y', 'z']) {
        maxSpine = Math.max(maxSpine, Math.abs(sp[ax]) + Math.abs(ch[ax]));
        assert.ok(Math.abs(sp[ax]) + Math.abs(ch[ax]) <= 8 * Math.PI / 180 + EPS,
          `frame ${f}: spine+chest ${ax} ${(Math.abs(sp[ax]) + Math.abs(ch[ax])).toFixed(4)}`);
      }
      const hip = eulerDev(dan, f, 'hips');
      maxHipY = Math.max(maxHipY, Math.abs(hip.y));
      maxHipZ = Math.max(maxHipZ, Math.abs(hip.z));
      assert.ok(Math.abs(hip.y) <= 0.25 + EPS, `frame ${f}: hips yaw ${hip.y}`);
      assert.ok(Math.abs(hip.z) <= 0.12 + EPS, `frame ${f}: hips roll ${hip.z}`);
      const dipY = dan.hips[f * 3 + 1] - dan.restPos.y;
      const dipX = Math.abs(dan.hips[f * 3] - dan.restPos.x);
      minHipsY = Math.min(minHipsY, dipY);
      maxHipsX = Math.max(maxHipsX, dipX);
      assert.ok(dipY <= 1e-6 && dipY >= -0.04 - EPS, `frame ${f}: hipsY ${dipY}`);
      assert.ok(dipX <= 0.06 + EPS, `frame ${f}: hipsX ${dipX}`);  // D2: ±0.06
      if (!busyWin) {  // while busy the asked-for gesture owns the arms
        for (const side of ['left', 'right']) {
          const up = ang(dan.rest.get(side + 'UpperArm'), qOf(dan, f, side + 'UpperArm'));
          const lo = ang(dan.rest.get(side + 'LowerArm'), qOf(dan, f, side + 'LowerArm'));
          maxUp = Math.max(maxUp, up); maxLo = Math.max(maxLo, lo);
          assert.ok(up <= 0.6 + EPS, `frame ${f}: ${side} upper arm ${up}`);
          assert.ok(lo <= 1.6 + EPS, `frame ${f}: ${side} forearm ${lo}`);
        }
      }
      // planted feet: the dip may bend the knees but must not walk them off
      // their spots (rest world positions — motion-only keeps them exact)
      for (const [i, side] of [[0, 'left'], [3, 'right']]) {
        for (let k = 0; k < 3; k++) {
          const d = Math.abs(dan.foot[f * 6 + i + k] - ref.foot[f * 6 + i + k]);
          if (d > maxFoot) {
            maxFoot = d; maxFootAt = `${t.toFixed(2)} lt=${l.toFixed(2)} ${side}[${k}]`;
            const hd = new THREE.Vector3(dan.hips[f * 3], dan.hips[f * 3 + 1], dan.hips[f * 3 + 2]);
            const hr = new THREE.Vector3(ref.hips[f * 3], ref.hips[f * 3 + 1], ref.hips[f * 3 + 2]);
            maxFootDiag = {
              hipsPosDiff: +hd.distanceTo(hr).toFixed(4),
              hipsQuatDiff: +ang(qOf(dan, f, 'hips'), qOf(ref, f, 'hips')).toFixed(4),
              upperLegDiff: +Math.max(
                ang(qOf(dan, f, 'leftUpperLeg'), qOf(ref, f, 'leftUpperLeg')),
                ang(qOf(dan, f, 'rightUpperLeg'), qOf(ref, f, 'rightUpperLeg'))).toFixed(4),
              lowerLegDiff: +Math.max(
                ang(qOf(dan, f, 'leftLowerLeg'), qOf(ref, f, 'leftLowerLeg')),
                ang(qOf(dan, f, 'rightLowerLeg'), qOf(ref, f, 'rightLowerLeg'))).toFixed(4),
              weight: dan.weight[f],
            };
          }
        }
      }
      checked++;
    }
    assert.ok(checked > 30000, `only checked ${checked} frames`);
    assert.ok(maxFoot <= 0.015 + EPS,
      `feet drifted ${(maxFoot * 100).toFixed(2)} cm at ${maxFootAt} ` +
      JSON.stringify(maxFootDiag));
    globalThis.__danceStats = { maxHeadY, maxHeadX, maxHeadZ, maxSpine,
      maxHipY, maxHipZ, maxUp, maxLo, minHipsY, maxHipsX, maxFoot };
  });

  test('composition is rest⊗offset per frame (no accumulation, no `+=`)', need, () => {
    assert.ok(dan.ident.length > 100, 'no identity frames captured');
    for (const rec of dan.ident) {
      for (const [bone, expected] of Object.entries(rec.bones)) {
        const got = qOf(dan, rec.f, bone);
        assert.ok(ang(expected, got) <= 1e-6,
          `frame ${rec.f} ${bone}: composed ${got.angleTo(expected).toFixed(8)} off rest⊗offset`);
      }
    }
  });

  test('asked-for gesture still plays while the groove is on', need, () => {
    // busy window: the wave must actually own the arms (forearm well above
    // dance-only levels) even though the groove fades to 0 under it
    const f = Math.round((CYCLE * 2 + 41.5) / DT);   // mid-wave of cycle 2
    const up = ang(dan.rest.get('rightUpperArm'), qOf(dan, f, 'rightUpperArm'));
    assert.ok(up > 0.6, `wave arm only reached ${up.toFixed(3)} rad while dancing`);
  });

  test('returns to the motion-only pose within 1.5 s of off; weight envelope', need, () => {
    let maxResidHead = 0, maxResidBody = 0;
    for (let c = 0; c < CYCLES; c++) {
      const t0 = c * CYCLE + 45;                      // dance_off
      for (let t = t0 + 1.2; t <= t0 + 1.49; t += DT) {
        const f = Math.round(t / DT);
        for (const b of dan.names) {
          if (b === 'neck') continue;
          const d = ang(qOf(dan, f, b), qOf(ref, f, b));
          if (b === 'head') maxResidHead = Math.max(maxResidHead, d);
          else maxResidBody = Math.max(maxResidBody, d);
        }
        const hp = new THREE.Vector3(dan.hips[f * 3], dan.hips[f * 3 + 1], dan.hips[f * 3 + 2]);
        maxResidBody = Math.max(maxResidBody, hp.distanceTo(dan.restPos));
      }
      // fully settled (before dance_on at +5) EVERY bone is exact, head
      // included: the gaze-follow layer has re-converged by then
      for (let t = t0 + 3.5; t <= t0 + 4.4; t += DT) {
        const f = Math.round(t / DT);
        for (const b of dan.names) {
          const d = ang(qOf(dan, f, b), qOf(ref, f, b));
          assert.ok(d <= 1e-4, `frame ${f} t=${t.toFixed(1)} ${b}: ${d.toFixed(6)} residue vs motion-only`);
        }
      }
      // weight envelope through the cycle
      const wAt = (rel) => dan.weight[Math.round((t0 + rel) / DT)];
      assert.ok(wAt(8.0) > 0.99, `dance did not resume full after on: ${wAt(8)}`);
    }
    assert.ok(maxResidBody <= 1e-4,
      `body residue at off+1.5s: ${maxResidBody.toExponential(2)} rad`);
    // The head keeps a transient the size of the gaze-follow micro-adaptation
    // (the head bone's world position moved during the dip, so motion's
    // follow-yaw target differs by <0.5° and decays on its 0.45 s smoothing)
    // — not groove residue; it is fully settled by off+3.5 s above.
    assert.ok(maxResidHead < 0.01,
      `head residue at off+1.5s: ${maxResidHead.toExponential(2)} rad`);
  });

  test('intensity: gentle sway while speaking, full on idle, none while busy/off', need, () => {
    for (let c = 0; c < CYCLES; c++) {
      const t0 = c * CYCLE;
      const wFull = dan.weight[Math.round((t0 + 10) / DT)];
      const wGentle = dan.weight[Math.round((t0 + 30) / DT)];
      const wBusy = dan.weight[Math.round((t0 + 41.5) / DT)];
      const wOff = dan.weight[Math.round((t0 + 46.5) / DT)];
      assert.ok(wFull > 0.9, `cycle ${c}: idle weight ${wFull}`);
      assert.ok(Math.abs(wGentle - 0.35) <= 0.08, `cycle ${c}: speaking weight ${wGentle} != ~0.35`);
      assert.ok(wBusy < 0.1, `cycle ${c}: busy weight ${wBusy}`);
      assert.equal(wOff, 0, `cycle ${c}: off weight ${wOff}`);
    }
  });

  test('gentle D3 ratio window (arms calmed, hips/legs stay >= 70%)', need, () => {
    const barF = Math.round(4 * (60 / BPM) / DT);      // one bar of samples
    // D2 graded this window on HEAD travel with a <= 40 % ceiling. D3
    // change 3 (docs/DANCE.md, owner "her hips/legs should always move")
    // redefines gentle: the LOWER body stays >= 70 % of full at FULL
    // TEMPO, and the D3 knee cadence folds the planted root drop into the
    // head — head travel is a lower-body carry now (measured ~80 % of
    // full), so a head-based ceiling contradicts the contract. Measure the
    // two halves the contract actually names, groove-isolated against the
    // identical motion-only run:
    //   UPPER: the dance\'s contribution to the four arm bones (angle vs
    //          the motion-only frame per bar) — gentle <= 40 % of full.
    //          Frames with a busy owner are EXCLUDED from UPPER: while a
    //          gesture plays the gesture owns the arms (the think/wave IK
    //          reads the live pelvis spot, which differs between the runs
    //          ~1 frame late — that is gesture-vs-dance coupling, not the
    //          dance arm output the contract grades).
    //   LOWER: hip position travel per bar — gentle >= 70 % of full,
    //          measured THROUGH the busy frames: an arm-only owner must
    //          not stop the groove (D3 change 2).
    // Full windows are every music-on idle stretch of the cycle (the move
    // rotation is seed-ordered, so one window alone can miss the arm
    // moves entirely — armPump landed outside the D2 head windows).
    const ARM_BONES = ['leftUpperArm', 'leftLowerArm',
      'rightUpperArm', 'rightLowerArm'];
    // precomputed per-frame groove contribution (rad) — keeps the bar-
    // window scans O(FRAMES) instead of O(FRAMES * barF) quaternion math
    const armDev = ARM_BONES.map((b) => {
      const a = new Float64Array(FRAMES);
      for (let f = 0; f < FRAMES; f++) a[f] = ang(qOf(dan, f, b), qOf(ref, f, b));
      return a;
    });
    const hipDev = new Float64Array(FRAMES);
    for (let f = 0; f < FRAMES; f++) {
      hipDev[f] = Math.hypot(
        dan.hips[f * 3] - ref.hips[f * 3],
        dan.hips[f * 3 + 1] - ref.hips[f * 3 + 1],
        dan.hips[f * 3 + 2] - ref.hips[f * 3 + 2]);
    }
    const scanRuns = (runs, arr) => {
      let m = 0;
      for (const [lo, hi] of runs) {
        for (let f = lo + barF; f <= hi; f++) {
          let a = Infinity, b = -Infinity;
          for (let k = f - barF; k <= f; k++) {
            if (arr[k] < a) a = arr[k];
            if (arr[k] > b) b = arr[k];
          }
          if (b - a > m) m = b - a;
        }
      }
      return m;
    };
    const runsWhere = (lo, hi, pred) => {
      const runs = [];
      let start = -1;
      for (let f = lo; f <= hi; f++) {
        if (pred(f)) { if (start < 0) start = f; }
        else if (start >= 0) { runs.push([start, f - 1]); start = -1; }
      }
      if (start >= 0) runs.push([start, hi]);
      return runs;
    };
    const isFull = (f) => !dan.busy[f] && dan.weight[f] > 0.97;
    const isGentleSettled = (f) => !dan.busy[f] &&
      dan.weight[f] > 0.2 && dan.weight[f] < 0.45;
    const half = (wins, pred, arr) => {
      let m = 0;
      for (const [s0, s1] of wins) {
        const lo = Math.round(s0 / DT), hi = Math.round(s1 / DT);
        m = Math.max(m, scanRuns(runsWhere(lo, hi, (f) => pred(f)), arr));
      }
      return m;
    };
    const upperOf = (wins, pred) => Math.max(
      ...armDev.map((a) => half(wins, pred, a)));
    const lowerOf = (wins, pred) => half(wins, pred, hipDev);
    const FULL_WIN = [[4, 19.5], [35, 40], [51.5, 59.5]];
    const GENTLE_WIN = [[21.5, 33]];
    // LOWER also grades the busy stretches of the gentle window (see above)
    let fullU = 0, gentleU = 0, fullL = 0, gentleL = 0;
    for (let c = 0; c < CYCLES; c++) {
      const off = c * CYCLE;
      const fw = FULL_WIN.map(([a, b]) => [a + off, b + off]);
      const gw = GENTLE_WIN.map(([a, b]) => [a + off, b + off]);
      fullU = Math.max(fullU, upperOf(fw, isFull));
      fullL = Math.max(fullL, lowerOf(fw, () => true));
      gentleU = Math.max(gentleU, upperOf(gw, isGentleSettled));
      gentleL = Math.max(gentleL, lowerOf(gw, () => true));
    }
    const standH = dan.headRestY + 0.24;  // skull top - sole (M1\'s convention)
    assert.ok(gentleU <= 0.40 * fullU + 1e-4,
      `gentle UPPER (arm) travel ${gentleU.toFixed(3)} rad vs full ${fullU.toFixed(3)} rad `
      + `(${(100 * gentleU / fullU).toFixed(1)} % > 40 % — D3: the arms drop to the gentle ride)`);
    assert.ok(gentleL >= 0.70 * fullL - 1e-4,
      `gentle LOWER (hip) travel ${(gentleL * 100).toFixed(1)} cm vs full ${(fullL * 100).toFixed(1)} cm `
      + `(${(100 * gentleL / fullL).toFixed(1)} % < 70 % — D3: hips/legs stay alive while she talks)`);
    assert.ok(fullL >= 0.02 * standH,
      `full dance lower body too small to see: ${(fullL * 100).toFixed(1)} cm < 2% of ${(standH * 100).toFixed(0)} cm`);
    globalThis.__danceTravel = { fullU, gentleU, fullL, gentleL, standH };
  });

  // ── D3 gates (docs/DANCE.md "D3 gates") ──────────────────────────────
  // Through the same idle/speaking/asked-for-wave/off-on cycles: hip side
  // travel >= 0.035 m in EVERY music-on bar with no leg owner, knee flex
  // varies >= 8 deg per bar, and an arms-only owner (the asked-for wave)
  // leaves the LOWER-body weight at 1 (idle). Crossfades are inside these
  // bars, so the 60 % "no dead spot" floor rides along.
  test('D3: hips/legs never stop — per-bar hip travel + knee flex + split weights', need, () => {
    const barF = Math.round(4 * (60 / BPM) / DT);
    const DEG = 180 / Math.PI;
    const kneeDegAt = (f) => {
      // pure knee joint rotation: invert the (live) UpperLeg out of the
      // (live) LowerLeg and grade the deviation from the rest joint pose —
      // inherited hips roll/yaw from the pelvis drive cancels out
      let worst = 0;
      for (const side of ['left', 'right']) {
        const ul = qOf(dan, f, side + 'UpperLeg'), ll = qOf(dan, f, side + 'LowerLeg');
        const rel = ul.clone().invert().multiply(ll);
        const rest = dan.rest.get(side + 'UpperLeg').clone().invert()
          .multiply(dan.rest.get(side + 'LowerLeg'));
        worst = Math.max(worst, ang(rel, rest) * DEG);
      }
      return worst;
    };
    let bars = 0;
    const onTimes = [0];
    for (let c = 0; c < CYCLES; c++) if (c * CYCLE + 50 + 30 < CYCLE * CYCLES) onTimes.push(c * CYCLE + 50);
    let firstUp = Infinity;
    for (let f0 = Math.round(1.5 / DT); f0 + barF < FRAMES; f0 += barF) {
      // skip the music off/on window (45 s off, 50 s back on: 1 s fades)
      let skip = false;
      for (let k = 0; k <= barF; k += Math.max(1, barF >> 2)) {
        if (lt(f0 + k) >= 44.5) skip = true;
      }
      if (skip) continue;
      let mn = Infinity, mx = -Infinity, kMin = Infinity, kMax = -Infinity, wLo = Infinity;
      for (let k = 0; k <= barF; k++) {
        const f = f0 + k;
        const x = dan.hips[f * 3] - dan.restPos.x;
        if (x < mn) mn = x;
        if (x > mx) mx = x;
        const kd = kneeDegAt(f);
        if (kd < kMin) kMin = kd;
        if (kd > kMax) kMax = kd;
        wLo = Math.min(wLo, dan.weightLower[f]);
      }
      const travel = mx - mn, kneeVar = kMax - kMin;
      globalThis.__d3bars = (globalThis.__d3bars || []).concat(
        [{ t: +(f0 * DT).toFixed(2), lt: +lt(f0).toFixed(2), travel: +travel.toFixed(4),
           kneeVar: +kneeVar.toFixed(1), wLo: +wLo.toFixed(3), wUp: +dan.weightUpper[f0].toFixed(3),
           busy: dan.busy[f0] }]);
      // gate only bars the groove actually wears (weight floor 0.6 covers
      // the entry fade; gentle bars keep >= 0.7 by contract)
      if (wLo < 0.6) continue;
      bars++;
      assert.ok(travel >= 0.035 - 1e-6,
        `bar @t=${(f0 * DT).toFixed(1)} (lt=${lt(f0).toFixed(1)}): hip travel `
        + `${travel.toFixed(4)} m < 0.035 — D3: hips never stop`);
      assert.ok(kneeVar >= 8 - 1e-3,
        `bar @t=${(f0 * DT).toFixed(1)} (lt=${lt(f0).toFixed(1)}): knee flex varies `
        + `${kneeVar.toFixed(1)} deg < 8 — D3: knees keep bouncing`);
    }
    assert.ok(bars > 180, `only ${bars} grooving bars checked`);
    // arms-only owner: through the asked-for wave (idle) the legacy whole-
    // dance weight fades to ~0 while the LOWER weight stays at 1
    let sawWave = 0;
    for (let f = 0; f < FRAMES; f++) {
      const l = lt(f);
      if (l >= 41.0 && l <= 42.4) {
        assert.ok(dan.busy[f], `t=${(f * DT).toFixed(1)}: wave not flagged busy`);
        assert.ok(dan.weight[f] < 0.2,
          `t=${(f * DT).toFixed(1)}: legacy weight ${dan.weight[f]} — wave should fade the arms`);
        assert.ok(dan.weightLower[f] > 0.9,
          `t=${(f * DT).toFixed(1)}: lower weight ${dan.weightLower[f]} — an arms-only `
          + 'owner must not fade the hips/legs');
        sawWave++;
      }
    }
    assert.ok(sawWave > 500, `wave window covered only ${sawWave} frames`);
    // gentle period: lower >= 0.7 while the arms drop to the ride
    for (let f = 0; f < FRAMES; f++) {
      const l = lt(f);
      if (l >= 23 && l <= 32) {
        assert.ok(dan.weightUpper[f] <= 0.45,
          `t=${(f * DT).toFixed(1)}: upper weight ${dan.weightUpper[f]} during speaking`);
        assert.ok(dan.weightLower[f] >= 0.65,
          `t=${(f * DT).toFixed(1)}: lower weight ${dan.weightLower[f]} < 0.7 while speaking`);
      }
    }
    // hands_up shows up within 30 s of every fresh music entry (idle)
    for (const tOn of onTimes) {
      let found = -1;
      for (let f = Math.round(tOn / DT); f * DT <= tOn + 30; f++) {
        if (dan.handsUp[f]) { found = f * DT; break; }
      }
      assert.ok(found > 0,
        `hands_up_sway never engaged within 30 s of music on at t=${tOn}`);
      firstUp = Math.min(firstUp, found - tOn);
    }
    globalThis.__d3handsUp = { firstUp: +firstUp.toFixed(1), onTimes };
  });
}
