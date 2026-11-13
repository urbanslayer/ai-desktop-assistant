// node --test client/js/pose_grab_twist.test.js — LIVE-config limb-grab fix
// (docs/TOUCH.md limb-grab). The headless acceptance passed while the owner's
// LIVE app still failed, with two root causes:
//   1. the anatomical forward came from the SCENE QUATERNION only (assumed
//      "+z after rotateVRM0"); the owner rig's scene quaternion said -z while
//      her face/toes faced the +z camera, so knee poles, hip caps AND the
//      harness gate were all mirrored together (self-grading circularity).
//      Fix: measureFrontWorld() — toes/eyes landmarks, scene frame only as
//      fallback.
//   2. _grabLeg pre-multiplied minimal arcs onto the CURRENT world quats:
//      parallel transport rolled the thigh/shin about their own axes with
//      the mouse path ("the leg did also twist, depending on mouse
//      movement"). Fix: quatFromFrames() twist-locked absolute frames.
// Also covers the owner's two live drags as pure geometry:
//   (A) FRONT view, foot dragged straight UP on screen -> forward leg raise
//       (thigh flexes forward, knee rises and stays IN FRONT of the hip-foot
//       line, never heel-to-butt);
//   (B) SIDE view, foot dragged toward her front -> leg swings forward from
//       the hip, backward-extension cap must cap BACKWARD only.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  solveTwoBoneIK, anatomicalPole, clampHipTarget, bendSideSignM,
  quatFromFrames, twistAngleDeg, measureFrontWorld, screenUpLegRaiseBias,
  sub, add, mul, dot, norm, cross, len,
} from './ik.js';

let THREE = null;
try { THREE = await import('three'); } catch { /* devDependency missing */ }
const need = { skip: THREE ? false : 'run `npm install` in client/' };

const DEG = Math.PI / 180;
// (owner rig truth, vision-confirmed): she faces the +z camera
const F = [0, 0, 1], UP = [0, 1, 0];
const HIP = [0, 0.9, 0], L1 = 0.42, L2 = 0.4;
const restKneeY = HIP[1] - L1;                    // ~0.48 straight-leg rest

const qRot = (q, v) => {                          // quaternion [x,y,z,w] . v
  const u = [q[0], q[1], q[2]], w = q[3];
  const uv = cross(u, v), uuv = cross(u, uv);
  return add(v, add(mul(uv, 2 * w), mul(uuv, 2)));
};
const qLen = (q) => Math.hypot(q[0], q[1], q[2], q[3]);
const hingeDeg = (sol) =>                         // 0 = straight, 180 folded
  Math.acos(Math.max(-1, Math.min(1, dot(sol.dirUpper, sol.dirLower)))) / DEG;

// ── quatFromFrames: the twist-lock primitive ───────────────────
test('quatFromFrames maps both rest frame axes onto the target frame', () => {
  const d0 = [0, -1, 0], r0 = [0, 0, 1];         // hanging thigh, kneecap +z
  const d1 = norm([0, -0.4, 0.9]), r1 = F;       // raised forward, pole fwd
  const q = quatFromFrames(d0, r0, d1, r1);
  assert.ok(Math.abs(qLen(q) - 1) < 1e-9, 'not unit');
  const a = qRot(q, d0);
  assert.ok(dot(a, d1) > 1 - 1e-9, `axis not mapped: ${a} -> ${d1}`);
  const v0 = norm(sub(r0, mul(d0, dot(r0, d0))));
  const v1 = norm(sub(r1, mul(d1, dot(r1, d1))));
  const b = qRot(q, v0);
  assert.ok(dot(b, v1) > 1 - 1e-6, `twist ref not mapped: ${b} vs ${v1}`);
});

test('quatFromFrames is deterministic and history-free on a circular path', () => {
  // Same end target reached along every point of a circle: the solved thigh
  // rotation must be BIT-IDENTICAL (old minimal-arc-on-current-pose rotated
  // differently per arrival direction -> mouse-path twist).
  const end = norm([0.15, -0.5, 0.85]);
  const start = [0, -1, 0];
  let ref = null;
  for (const phase of [0, 0.7, 1.9, 3.5, 5.4]) {
    let q = [0, 0, 0, 1], d = start, r = F;
    const steps = 24;
    for (let i = 1; i <= steps; i++) {            // circle then straight to end
      const a = phase + (i / steps) * 2 * Math.PI;
      d = i === steps ? end : norm([Math.sin(a) * 0.3, -0.85, Math.cos(a) * 0.3 + 0.2]);
      const pole = anatomicalPole(sub(d, [0, 0, 0]), F, UP, 'knee');
      q = quatFromFrames(start, F, d, pole);      // twist-locked: pure f(d)
    }
    const pole = anatomicalPole(d, F, UP, 'knee');
    q = quatFromFrames(start, F, end, pole);
    if (ref) {
      const close = Math.min(len(sub(q, ref)), len(sub(q, ref.map((v) => -v))));
      assert.ok(close < 1e-9, `path-dependent result (phase ${phase})`);
    }
    ref = q;
  }
});

test('twistAngleDeg reads 0 for twist-locked solves on a full sweep', () => {
  const rest = [0, -1, 0], cap0 = F;
  for (let az = -80; az <= 80; az += 10) {
    for (let el = -20; el <= 100; el += 10) {     // sweep the foot all around
      const d = norm([Math.sin(az * DEG) * Math.cos(el * DEG),
                      -Math.cos(az * DEG) * Math.cos(el * DEG),
                      Math.sin(el * DEG)]);
      const pole = anatomicalPole(d, F, UP, 'knee');
      const q = quatFromFrames(rest, cap0, d, pole);
      const cap = qRot(q, cap0);
      assert.ok(Math.abs(twistAngleDeg(d, cap, pole)) < 1e-6,
                `knee-cap rolled ${twistAngleDeg(d, cap, pole)}deg at az=${az} el=${el}`);
    }
  }
});

test('twistAngleDeg is non-vacuous: a rolled kneecap reads the roll', () => {
  const d = [0, -1, 0];                      // straight-down thigh (axis = Y)
  const rolled = [Math.sin(40 * DEG), 0, Math.cos(40 * DEG)];  // cap rolled 40deg
  const t = twistAngleDeg(d, rolled, F);
  assert.ok(Math.abs(Math.abs(t) - 40) < 1.0,
            `40 deg kneecap roll measured as ${t} deg — metric is vacuous`);
});

// ── root cause 1: the forward vector must come from landmarks ──
test('measureFrontWorld reads the facing from toes / eyes, not scene math', () => {
  // +z rig (live Jahoda): scene-quaternion guess said -z (mirrored planes)
  const plusZ = measureFrontWorld({
    toes: [{ ankle: [0.08, 0.05, 0], toe: [0.08, 0.02, 0.14] },
           { ankle: [-0.08, 0.05, 0], toe: [-0.08, 0.02, 0.14] }],
    eyes: [[0.03, 1.55, 0.07], [-0.03, 1.55, 0.07]], head: [0, 1.5, 0],
  });
  assert.ok(plusZ.fwd[2] > 0.99 && plusZ.src === 'toes', JSON.stringify(plusZ));
  // mirrored export (local -z facing): everything mirrored, gates flip too
  const minusZ = measureFrontWorld({
    toes: [{ ankle: [0.08, 0.05, 0], toe: [0.08, 0.02, -0.14] },
           { ankle: [-0.08, 0.05, 0], toe: [-0.08, 0.02, -0.14] }],
    eyes: [], head: [0, 1.5, 0],
  });
  assert.ok(minusZ.fwd[2] < -0.99 && minusZ.src === 'toes', JSON.stringify(minusZ));
  // no toes rigged -> eyes-in-front-of-head still fixes the sign
  const eyesOnly = measureFrontWorld({
    toes: [], eyes: [[0.03, 1.55, 0.06], [-0.03, 1.55, 0.06]], head: [0, 1.5, 0],
  });
  assert.ok(eyesOnly.fwd[2] > 0.99 && eyesOnly.src === 'eyes-head');
  // nothing usable -> declared fallback
  const fb = measureFrontWorld({ toes: [], eyes: [], fallback: [0, 0, -1] });
  assert.deepEqual(fb.fwd, [0, 0, -1]);
  assert.equal(fb.src, 'fallback');
});

test('the mirrored-forward circularity is what hid the live bug', () => {
  // Owner drag A geometry in TRUE frame (F=+z): knee must land forward.
  // Grading the SAME solve with the mirrored frame the scene quaternion
  // gave (F=-z) must REVERSE the sign — proving old gates were self-grading.
  const hip = HIP;
  const target = [0, 0.55, 0.15];                // foot dragged up + camera-ward
  const pole = anatomicalPole(sub(target, hip), F, UP, 'knee');
  const sol = solveTwoBoneIK(hip, target, L1, L2, pole, { maxFlexDeg: 150 });
  assert.ok(sol, 'no solve');
  const trueSign = bendSideSignM(hip, sol.elbow, target, F);
  const mirrorSign = bendSideSignM(hip, sol.elbow, target, [0, 0, -1]);
  assert.ok(trueSign > 0.02, `knee NOT forward in true frame: ${trueSign}`);
  assert.ok(mirrorSign < -0.02, `mirrored frame did not invert: ${mirrorSign}`);
});

// ── anatomical pole: no 180-deg flip through the leg-raise transition ──
test('knee pole stays continuous (no flip) from hip-height to above-horizontal', () => {
  // The forward-perp reference degenerates when the thigh goes past
  // horizontal; the pole's fallback (up) must join it SMOOTHLY, otherwise
  // the knee snaps sideways/back mid-drag.
  let prev = null;
  for (let el = 20; el <= 170; el += 2.5) {       // line direction: down -> up-over
    const dir = norm([0, -Math.cos(el * DEG), Math.sin(el * DEG)]);
    const pole = anatomicalPole(dir, F, UP, 'knee');
    if (prev && el <= 98) {        // up-bridge zone: the practical leg-raise band
      const ang = Math.acos(Math.max(-1, Math.min(1, dot(pole, prev)))) / DEG;
      assert.ok(ang < 30, `pole jumped ${ang.toFixed(1)}deg at elev ${el}`);
    }
    assert.ok(pole[2] > -0.35, `pole swung BACKWARD at elev ${el}: ${pole}`);
    prev = pole;
  }
});

// ── root cause 2 / owner rule: SCREEN-UP DRAG = FORWARD LEG RAISE ──
test('drag A (FRONT view, foot straight up): thigh flexes forward, knee rises in FRONT', () => {
  // Live config: front camera (+z, slight downward look), foot at ~(0.08,
  // 0.10, 0.04); an on-screen UP ray at grab depth lands up AND toward the
  // camera = toward her front. Sequence = a 190 px up drag (3 eased steps).
  const targets = [[0, 0.24, 0.07], [0, 0.38, 0.12], [0, 0.52, 0.20]];
  for (const [i, target] of targets.entries()) {
    const bt = screenUpLegRaiseBias(HIP, target, F);   // live _grabLeg order
    const pole = anatomicalPole(sub(bt, HIP), F, UP, 'knee');
    const sol = solveTwoBoneIK(HIP, bt, L1, L2, pole, { maxFlexDeg: 150 });
    assert.ok(sol, `no solve for drag step ${i}`);
    const kneeFwd = bendSideSignM(HIP, sol.elbow, bt, F);
    const th = norm(sub(sol.elbow, HIP));
    const pitchFwd = Math.atan2(dot(th, F), -th[1]) / DEG;
    assert.ok(kneeFwd > 0.02,
      `step ${i}: knee BEHIND hip-foot line (${kneeFwd}) = heel-to-butt`);
    assert.ok(sol.elbow[1] > restKneeY + 0.02,
      `step ${i}: knee did not rise (${sol.elbow[1]})`);
    assert.ok(pitchFwd > 10, `step ${i}: thigh not flexing forward (${pitchFwd})`);
    // shin hangs below the knee: foot solved y < knee y
    assert.ok(bt[1] < sol.elbow[1] + 1e-9 || target[1] < sol.elbow[1],
      `step ${i}: knee below the ankle (shin points up)`);
    // twist-locked thigh frame: knee cap yaw vs the pole is 0
    const q = quatFromFrames([0, -1, 0], F, sol.dirUpper, pole);
    assert.ok(Math.abs(twistAngleDeg(sol.dirUpper, qRot(q, F), pole)) < 1e-6,
              `step ${i}: thigh rolled about its axis`);
  }
  // deepest step must show a CLEAR forward bend, not a straight strut
  const bt2 = screenUpLegRaiseBias(HIP, targets[2], F);
  const deep = anatomicalPole(sub(bt2, HIP), F, UP, 'knee');
  const solD = solveTwoBoneIK(HIP, bt2, L1, L2, deep, { maxFlexDeg: 150 });
  assert.ok(solD && hingeDeg(solD) > 25,
            `full-reach knee not clearly bent: ${solD && hingeDeg(solD)}`);
});

test('drag A stays forward-bent even beyond horizontal (the pole-flip zone)', () => {
  // Foot pulled up past hip height: thigh above horizontal -> the classic
  // fwd-perp degeneracy. Knee must STILL be forward/up, never heel-to-butt.
  for (const tz of [0.15, 0.3, 0.45]) {
    const target = screenUpLegRaiseBias(HIP, [0, 0.95, tz], F);
    const pole = anatomicalPole(sub(target, HIP), F, UP, 'knee');
    const sol = solveTwoBoneIK(HIP, target, L1, L2, pole, { maxFlexDeg: 150 });
    assert.ok(sol, 'no solve above hip height');
    // knee FORWARD of the hip and at/above it: a deep knee raise, never a
    // backwards heel-to-butt fold (knee behind hip or below the line's y).
    // At a foot just 5 cm above the hip plane the natural knee sits nearly
    // directly above the hip, so "not behind" is the hard floor here.
    assert.ok(dot(sub(sol.elbow, HIP), F) >= 0,
              `thigh swung BACKWARD at tz=${tz}`);
    assert.ok(sol.elbow[1] > HIP[1] - 0.05,
              `knee stayed below hip while the foot is above it (tz=${tz})`);
    // the foot may not sweep far BEHIND the knee (shin folded backwards
    // past it); a slightly trailing dangle (< 8 cm) is a natural raise
    assert.ok(dot(sub(target, sol.elbow), F) > -0.08,
              `shin swung behind the knee at tz=${tz} (heel-to-butt)`);
  }
});

// ── owner rule B: DRAG FORWARD swings the hip; caps stay anatomical ──
test('drag B (SIDE view, foot toward her front): hip flexes, cap only bites BACKWARD', () => {
  const hipOut = [1, 0, 0];
  // forward targets well past the old mis-capped 30 deg must survive intact
  for (const deg of [15, 35, 55]) {
    const d = norm([0, -Math.cos(deg * DEG), Math.sin(deg * DEG)]);
    const t = add(HIP, mul(d, 0.8));
    const capped = clampHipTarget(HIP, t, F, UP, hipOut);
    const got = Math.atan2(dot(norm(sub(capped, HIP)), F), -norm(sub(capped, HIP))[1]) / DEG;
    assert.ok(got > deg - 1,
      `forward ${deg}deg target clamped to ${got} (backward cap hitting FORWARD)`);
    const pole = anatomicalPole(sub(capped, HIP), F, UP, 'knee');
    const sol = solveTwoBoneIK(HIP, capped, L1, L2, pole, { maxFlexDeg: 150 });
    assert.ok(sol);
    assert.ok(bendSideSignM(HIP, sol.elbow, capped, F) > -0.005,
              `knee behind line at forward ${deg}`);
  }
  // backward drag: extension capped at 30, and NOTHING else changes
  const back = add(HIP, mul(norm([0, -Math.cos(60 * DEG), -Math.sin(60 * DEG)]), 0.8));
  const cappedB = clampHipTarget(HIP, back, F, UP, hipOut);
  const bd = norm(sub(cappedB, HIP));
  const backDeg = Math.asin(Math.max(-1, Math.min(1, -dot(bd, F)))) / DEG;
  assert.ok(backDeg <= 30.5 && backDeg > 25,
            `backward extension not capped at 30: ${backDeg}`);
  // small forward move keeps a nearly straight leg (owner: straight-ish for
  // small moves) and rises toward the hip -> knee flexes forward, never back
  const t2 = add(HIP, mul(norm([0, -Math.cos(35 * DEG), Math.sin(35 * DEG)]), 0.78));
  const pole2 = anatomicalPole(sub(t2, HIP), F, UP, 'knee');
  const sol2 = solveTwoBoneIK(HIP, t2, L1, L2, pole2, { maxFlexDeg: 150 });
  assert.ok(sol2 && bendSideSignM(HIP, sol2.elbow, t2, F) > 0.004,
            'forward swing folded the knee backwards');
});

// ── live geometry: banded window + zoom do not invert the drag ──
test('banded live framing (160px band, 561x1068, dolly 1/1.335): up-drag targets forward', need, () => {
  // Reproduce the page's grab unprojection: PerspectiveCamera on her front
  // (+z), the window's 160 px speech-bubble band applied as a permanent
  // view offset (bottom band of the full canvas frames the avatar), cursor
  // -> ray at the ankle's grab depth. A 190 px UP screen drag must bias the
  // world target toward her front (+z), never behind the hip.
  const W = 561, H = 1068, BAND = 160;
  const distBase = 3.0 / 1.335;                    // zoomed close-up
  const cam = new THREE.PerspectiveCamera(30, W / (H - BAND), 0.1, 50);
  cam.position.set(0, 1.35, distBase + 1.05);
  cam.lookAt(0, 1.0, 0);
  cam.setViewOffset(W, H, 0, BAND, W, H - BAND);   // bubble band on top
  cam.updateMatrixWorld(true);
  const ankle = new THREE.Vector3(0.08, 0.10, 0.04);
  const toNdc = (x, y) => [x / W * 2 - 1, -(y / H * 2 - 1)];  // css px -> ndc
  const unproject = (px, py) => {
    const [nx, ny] = toNdc(px, py);
    const nearP = new THREE.Vector3(nx, ny, 0).unproject(cam);
    const dir = nearP.sub(cam.position).normalize();
    const d = cam.position.distanceTo(ankle);       // grab plane depth
    return new THREE.Vector3().copy(cam.position).addScaledVector(dir, d);
  };
  // find the screen px of the ankle through the SAME camera
  const proj = ankle.clone().project(cam);
  const px = (proj.x + 1) / 2 * W;
  const py = (1 - proj.y) / 2 * H;
  const w0 = unproject(px, py);
  const w1 = unproject(px, py - 190);               // straight UP drag
  assert.ok(w1.y > w0.y + 0.15, `up drag did not raise the target: ${w0.y}->${w1.y}`);
  const hip = [0, 0.909, 0.0385];
  // raw ray physics may slide a rising foot slightly BACKWARD (documented
  // in ik.js) -> screenUpLegRaiseBias adds the owner-rule forward push
  const raw = [w1.x, w1.y, w1.z];
  const target = screenUpLegRaiseBias(hip, raw, F);
  assert.ok(target[2] >= raw[2],
    `bias moved a rising foot backward: ${raw[2]} -> ${target[2]}`);
  assert.ok(target[2] > raw[2] - 1e-9 && w1.y > 0.0, 'bias gate sanity');
  const pole = anatomicalPole(sub(target, hip), F, UP, 'knee');
  const sol = solveTwoBoneIK(hip, target, L1, L2, pole, { maxFlexDeg: 150 });
  assert.ok(sol && bendSideSignM(hip, sol.elbow, target, F) > 0.005,
            'banded-framing up-drag solved to a backward knee');
  assert.ok(dot(sol.dirUpper, F) > 0.05, 'banded-framing thigh not flexing forward');
  assert.ok(sol.elbow[1] > restKneeY, 'banded-framing up-drag knee did not rise');
});

// ── the screen-up = leg-raise bias itself ──
test('screenUpLegRaiseBias: low targets untouched, rising feet biased forward, capped', () => {
  const hip = HIP;
  const low = [0, 0.3, 0.0];                      // below hip - 0.15: no change
  assert.deepEqual(screenUpLegRaiseBias(hip, low, F), low);
  const mid = screenUpLegRaiseBias(hip, [0, 0.8, 0.0], F);
  assert.ok(mid[2] > 0.3, `rising target not biased forward: ${mid}`);
  const high = screenUpLegRaiseBias(hip, [0, 2.4, 0.0], F);   // absurdly high
  // capped so hip flexion stays <= 100 deg: past-horizontal the forward
  // offset is <= tan(10 deg) * height above hip
  assert.ok(high[2] <= (2.4 - hip[1]) * Math.tan(10 * DEG) + 1e-6,
            `forward bias uncapped (hip would over-flex): ${high[2]}`);
  assert.ok(high[2] > 0.2, `high target not biased at all: ${high[2]}`);
  // mirrored rig: forward -z -> bias toward -z
  const mir = screenUpLegRaiseBias(hip, [0, 0.8, 0], [0, 0, -1]);
  assert.ok(mir[2] < -0.3, `mirrored bias wrong: ${mir}`);
});

// ── elbow: same rules for hand drags ──
test('elbow hinge: twist-locked frame keeps the olecranon back on any hand path', () => {
  const shoulder = [0.18, 1.38, 0];
  const restU = [0, -1, 0], cap0 = anatomicalPole(restU, F, UP, 'elbow');
  for (const target of [[0.18, 0.9, 0.3], [0.45, 1.2, 0.1], [0.18, 1.5, -0.2],
                        [0.18, 1.0, 0.55], [0.18, 0.95, 0.45]]) {
    const pole = anatomicalPole(sub(target, shoulder), F, UP, 'elbow');
    const sol = solveTwoBoneIK(shoulder, target, 0.28, 0.26, pole, { maxFlexDeg: 145 });
    assert.ok(sol, `no elbow solve for ${target}`);
    assert.ok(bendSideSignM(shoulder, sol.elbow, target, F) < 0.005 ||
              hingeDeg(sol) < 8,
              `elbow drifted forward at ${target}`);
    const q = quatFromFrames(restU, cap0, sol.dirUpper, pole);
    assert.ok(Math.abs(twistAngleDeg(sol.dirUpper, qRot(q, cap0), pole)) < 1e-6,
              `upper arm rolled about its axis at ${target}`);
  }
});
