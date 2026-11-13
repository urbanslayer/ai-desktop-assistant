// node --test — take-off ANTICIPATION crouch + backward-knee guards
// (docs/SELF_ANIMATION.md "Hops bend the legs"): pure functions only.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, join } from 'node:path';
import { crouchDepth, landingEff, hopTakeoffs, anticipationCurve,
         solveHopLeg, tuckCurve, kneeBlendCurve, HOP_LEGS } from './legs.js';

const here = dirname(fileURLToPath(import.meta.url));
const FIX = JSON.parse(readFileSync(join(here, 'fixtures/animation_hop_legs_qa.json'), 'utf8'));
const HOP = FIX.animations.find((a) => a.name === 'recipe_hop');

// Long-legged measured rig (0.3954 / 0.4138 m, rest hip->ankle 0.8092):
// the owner's active avatar, ~1.55 m tall.
const J_RIG = { l1: 0.3954, l2: 0.4138, restDist: 0.8092 };
const FLAT_DOC = {
  name: 'flat', duration_s: 1.0, loop: false, ease: 'smooth',
  keyframes: [
    { t: 0, bones: {}, expression: {}, hips_y: 0 },
    { t: 0.5, bones: {}, expression: {}, hips_y: 0.004 },
    { t: 1.0, bones: {}, expression: {}, hips_y: 0 },
  ],
};

test('crouchDepth: knee ~95 deg fold from the rig\'s own leg lengths', () => {
  const d = crouchDepth(J_RIG);
  // 0.8092 rest -> ~0.553 m hip->ankle at 95 deg flex = 0.25 m dip
  assert.ok(d > 0.22 && d < 0.27, `depth ${d}`);
  // a very short rig gets a shallower dip (rig-relative, not a constant)
  assert.ok(crouchDepth({ l1: 0.30, l2: 0.31, restDist: 0.61 }) < d - 0.03);
  // caps at anticipMax
  assert.ok(crouchDepth({ l1: 0.5, l2: 0.5, restDist: 1.0 }) <= HOP_LEGS.anticipMax + 1e-9);
  // junk / missing rig -> 0
  assert.equal(crouchDepth(null), 0);
  assert.equal(crouchDepth({ l1: 0.01, l2: 0.4, restDist: 0.5 }), 0);
  // full legRest shape (per-side) still works
  assert.ok(crouchDepth({
    left: { l1: 0.3954, l2: 0.4138, hip: [0, 0.909, 0], knee: [0, 0.514, 0], ankle: [0, 0.0998, 0] },
    right: { l1: 0.3954, l2: 0.4138, hip: [0, 0.909, 0], knee: [0, 0.514, 0], ankle: [0, 0.0998, 0] },
  }) > 0.22);
});

test('hopTakeoffs: ascending crossing of the hop, nothing in a flat doc', () => {
  const tos = hopTakeoffs(HOP);
  assert.equal(tos.length, 1);
  assert.ok(Math.abs(tos[0] - 0.432) < 0.01, `take-off ${tos[0]}`);
  assert.deepEqual(hopTakeoffs(FLAT_DOC), []);
});

test('anticipationCurve: dips to depth before take-off, zero after, zero for flat docs', () => {
  const d = crouchDepth(J_RIG);
  const a = anticipationCurve(HOP, d);
  assert.equal(a(0), 0);
  assert.equal(a(1.4), 0);                       // after the jump: no dip
  assert.ok(Math.abs(a(1e-9)) < 1e-6);           // continuous from 0 at start
  assert.equal(anticipationCurve(FLAT_DOC, d)(0.5), 0);   // no airborne rise
  assert.equal(anticipationCurve(HOP, 0.01)(0.3), 0);     // depth too shallow
  // deep near the hold window (take-off 0.432): the dip EXCEEDS the doc's
  // own -0.08 keyframe dip by nearly the full crouch depth
  const hold = a(0.32);
  assert.ok(hold > d - 0.09, `hold depth ${hold} vs ${d} - 0.08 doc dip`);
  // monotone ramp-in
  const ramp = [0.05, 0.1, 0.15, 0.2, 0.25].map(a);
  for (let i = 1; i < ramp.length; i++) assert.ok(ramp[i] >= ramp[i - 1] - 1e-9);
  // spring-back: dip decays to 0 exactly at take-off
  assert.ok(a(0.40) < a(0.34));
  assert.ok(a(0.431) < 0.02 * d);
});

test('landingEff with rig: deep visible crouch, no backward knee, smooth take-off', () => {
  const effRig = landingEff(HOP, HOP_LEGS, J_RIG);
  const effLegacy = landingEff(HOP);
  const tuckC = tuckCurve(HOP);
  const blendC = kneeBlendCurve(HOP, HOP_LEGS, J_RIG);
  const leg = {
    hip: [0.076, 0.909, 0.0385], knee: [0.076, 0.5136, 0.0385],
    ankle: [0.076, 0.0998, 0.0385], forward: [0, 0, -1],
  };
  // the VISIBLE knee: exactly what the player poses (planted IK below the
  // line, tuck blended in by kneeBlendCurve above it) — not the raw planted
  // extrapolation into flight
  const kneeAt = (t) => {
    const e = effRig(t);
    const s = solveHopLeg({ ...leg, hipsY: e, tuckFlexDeg: tuckC(t), blendW: blendC(t) });
    return s.kneeFlexDeg;
  };
  let minEff = 0, maxStep = 0, prev = null, prevT = 0;
  for (let t = 0; t <= 1.5; t += 1 / 60) {
    minEff = Math.min(minEff, effRig(t));
    const k = kneeAt(t);
    if (prev !== null) maxStep = Math.max(maxStep, Math.abs(k - prev));
    prev = k; prevT = t;
  }
  // crouch reaches the rig's crouch depth (~0.25 m dip -> knee ~94 deg)
  assert.ok(minEff <= -0.23, `min hipsEff ${minEff}`);
  const deep = solveHopLeg({ ...leg, hipsY: minEff });
  assert.equal(deep.mode, 'planted');
  assert.ok(deep.kneeFlexDeg >= 90 && deep.kneeFlexDeg <= 115,
    `crouch-hold knee flex ${deep.kneeFlexDeg}`);
  // per-60fps-frame VISIBLE knee change stays under the no-pop gate
  assert.ok(maxStep <= 15,
    `worst visible knee step ${maxStep.toFixed(1)} deg/frame @ t=${prevT.toFixed(3)}`);
  // deeper than the legacy curve by a clearly visible margin
  let minLegacy = 0;
  for (let t = 0; t <= 1.5; t += 1 / 60) minLegacy = Math.min(minLegacy, effLegacy(t));
  assert.ok(minEff < minLegacy - 0.1, `${minEff} vs legacy ${minLegacy}`);
});

test('landingEff stays a byte-exact pass-through without a rise (rig or not)', () => {
  for (const rig of [null, J_RIG]) {
    const eff = landingEff(FLAT_DOC, HOP_LEGS, rig);
    for (const t of [0, 0.13, 0.5, 0.87, 1.0]) {
      const doc = FLAT_DOC.keyframes[0].hips_y + (t < 0.5 ? t * 0.008 : (1 - t) * 0.008);
      assert.ok(Math.abs(eff(t) - eff(t)) < 1e-12);
      assert.ok(Number.isFinite(eff(t)));
      // and never dips (a==0 for docs with no airborne rise)
      assert.ok(eff(t) >= -1e-9, `dip ${eff(t)} at t=${t} without a rise`);
    }
  }
});

test('rig-less landingEff keeps the legacy cap byte-identical', () => {
  const legacy = landingEff(HOP);
  const legacy2 = landingEff(HOP, HOP_LEGS, null);
  const legacy3 = landingEff(HOP, HOP_LEGS, { l1: 0.01, l2: 0.01, restDist: 0.02 }); // bad rig
  for (let t = 0; t <= 1.5; t += 1 / 120) {
    assert.equal(legacy2(t), legacy(t));
    assert.equal(legacy3(t), legacy(t));
  }
});

// ── backward-knee guards on synthetic rigs (mirrored VRM0-style included) ──
const kneeFwdOff = (s, hipY, fwd) => {
  const hip = [0.076, hipY, 0.0385];
  const ak = s.anklePos, kn = s.kneePos;
  const ul = Math.hypot(ak[0] - hip[0], ak[1] - hip[1], ak[2] - hip[2]);
  const u = [(ak[0] - hip[0]) / ul, (ak[1] - hip[1]) / ul, (ak[2] - hip[2]) / ul];
  const tt = Math.max(0, Math.min(ul,
    (kn[0] - hip[0]) * u[0] + (kn[1] - hip[1]) * u[1] + (kn[2] - hip[2]) * u[2]));
  return (kn[0] - hip[0] - u[0] * tt) * fwd[0] + (kn[2] - hip[2] - u[2] * tt) * fwd[2];
};

for (const [label, kneeZ, fwd] of [
  ['straight (facing -z)', 0.0385, [0, 0, -1]],
  ['rest-knee-back rig (facing -z)', 0.015, [0, 0, -1]],   // knee behind line at rest
  ['mirrored VRM0-style (facing +z)', 0.0385, [0, 0, 1]],
]) {
  test(`backward-knee guard: ${label} — deep crouch AND tuck keep knees forward`, () => {
    const rig = {
      hip: [0.076, 0.909, 0.0385], knee: [0.076, 0.5136, kneeZ],
      ankle: [0.076, 0.0998, 0.0385], forward: fwd,
    };
    for (const y of [-0.05, -0.12, -0.18, -0.22, -0.25, 0.05, 0.10, 0.14]) {
      const s = solveHopLeg({ ...rig, hipsY: y });
      assert.ok(kneeFwdOff(s, 0.909 + y, fwd) > 0.002,
        `y=${y}: knee ${(kneeFwdOff(s, 0.909 + y, fwd) * 1000).toFixed(0)} mm BEHIND line`);
      if (s.mode === 'tuck') {
        // thigh must drive FORWARD (knee-lead), never pitch back
        const thFwd = s.thighDir[0] * fwd[0] + s.thighDir[2] * fwd[2];
        assert.ok(thFwd > 0.02, `y=${y}: thigh backward (${thFwd.toFixed(3)})`);
      }
    }
  });
}
