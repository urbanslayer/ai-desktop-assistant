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
      ev.push([b + 20, 'speaking']);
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
        ident: [],                                        // composition-proof
      };
      const tmp = new THREE.Vector3();
      for (let f = 0; f < FRAMES; f++) {
        const t = f * DT;
        while (ei < ev.length && ev[ei][0] <= t) {
          const kind = ev[ei][1];
          if (kind === 'idle') motion.setGazeMode('free');
          else if (kind === 'speaking') motion.setGazeMode('camera');
          else if (kind === 'wave') motion.playGesture('wave');
          else if (kind === 'wave_stop') motion.stopGesture('wave');
          else if (kind === 'dance_off' && st) D.setOn(st, false, 0, t);
          else if (kind === 'dance_on' && st) D.setOn(st, true, BPM, t);
          if (st && (kind === 'idle' || kind === 'speaking')) {
            D.setStatus(st, kind === 'idle' ? 'idle' : 'speaking', t);
          }
          ei++;
        }
        if (f === 0 && st) D.setOn(st, true, BPM, 0);   // music started
        motion.update(DT);
        const busyNow = !!(motion.gesture || motion._ghost || motion.walkActive);
        let s = null, baseQ = null;
        if (st) {
          D.setBusy(st, busyNow, t);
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
      const busyWin = l >= 40 && l < 44.2;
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

  test('gentle head travel stays under 40% of full (per-bar p2p, dip isolated from breath)', need, () => {
    const barF = Math.round(4 * (60 / BPM) / DT);      // one bar of samples
    const diff = new Float64Array(FRAMES);
    for (let f = 0; f < FRAMES; f++) diff[f] = dan.headY[f] - ref.headY[f];
    function maxP2P(lo, hi) {
      let m = 0;
      for (let f = lo; f <= hi; f++) {
        let a = Infinity, b = -Infinity;
        for (let k = Math.max(lo, f - barF); k <= f; k++) {
          if (diff[k] < a) a = diff[k];
          if (diff[k] > b) b = diff[k];
        }
        if (b - a > m) m = b - a;
      }
      return m;
    }
    let full = 0, gentle = 0;
    for (let c = 0; c < CYCLES; c++) {
      const b = c * CYCLE / DT;
      full = Math.max(full, maxP2P(b + Math.round(4 / DT), b + Math.round(19.5 / DT)),
        maxP2P(b + Math.round(51.5 / DT), b + Math.round(59.5 / DT)));
      gentle = Math.max(gentle, maxP2P(b + Math.round(21.5 / DT), b + Math.round(33 / DT)));
    }
    const standH = dan.headRestY + 0.24;  // skull top - sole (M1's convention)
    assert.ok(gentle <= 0.4 * full + 1e-5,
      `gentle head travel ${(gentle * 100).toFixed(1)} cm vs full ${(full * 100).toFixed(1)} cm`);
    assert.ok(full >= 0.02 * standH,
      `full dance too small to see: ${(full * 100).toFixed(1)} cm < 2% of ${(standH * 100).toFixed(0)} cm`);
    globalThis.__danceTravel = { full, gentle, standH };
  });
}
