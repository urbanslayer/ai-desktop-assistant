// eff/phi/w continuity + crouch probe with rig: node tools/probe.mjs <anims> <name>
import { readFileSync } from 'node:fs';
import { sample } from '../keyframes.js';
import { landingEff, tuckCurve, kneeBlendCurve, crouchDepth, solveHopLegs, hopFrame, hopTakeoffs } from '../legs.js';
const rigs = {
  straight: { forward: [0, 0, -1],
    left: { hip: [0.0761, 0.9090, 0.0385], knee: [0.0761, 0.5136, 0.0385], ankle: [0.0761, 0.0998, 0.0385] },
    right: { hip: [-0.0761, 0.9090, 0.0385], knee: [-0.0761, 0.5136, 0.0385], ankle: [-0.0761, 0.0998, 0.0385] } },
};
const anims = JSON.parse(readFileSync(process.argv[2], 'utf8')).animations;
const anim = anims.find((a) => a.name === process.argv[3]);
const dist = (a, b) => Math.hypot(a[0]-b[0], a[1]-b[1], a[2]-b[2]);
const rig = rigs.straight;
const leg = rig.left;
const { forward } = hopFrame(rig.forward);
const rigArg = { l1: dist(leg.hip, leg.knee), l2: dist(leg.knee, leg.ankle), restDist: dist(leg.hip, leg.ankle) };
const depth = crouchDepth({ left: { ...leg, l1: rigArg.l1, l2: rigArg.l2 }, right: { ...rig.right, l1: rigArg.l1, l2: rigArg.l2 } });
console.log(`rig ${JSON.stringify(rigArg)} depth=${depth.toFixed(4)} takeoffs=${hopTakeoffs(anim).map(t=>t.toFixed(3)).join(',')}`);
const eff = landingEff(anim, undefined, rigArg), tuck = tuckCurve(anim), blend = kneeBlendCurve(anim, undefined, rigArg);
let prev = null, worst = 0, worstT = 0;
for (let t = 0.004; t <= 1.5; t += 1/60) {
  const e = eff(t), phi = tuck(t), w = blend(t);
  const solved = solveHopLegs({ legs: { left: { ...leg, hipLive: [leg.hip[0], leg.hip[1]+e, leg.hip[2]] } },
    forward: rig.forward, hipsY: e, tuckFlexDeg: phi, blendW: w });
  const s = solved.left;
  if (prev !== null && Math.abs(s.kneeFlexDeg - prev) > worst) { worst = Math.abs(s.kneeFlexDeg - prev); worstT = t; }
  prev = s.kneeFlexDeg;
  if (t > 0.05 && t < 1.05 && (t * 1000) % 40 < 17) {
    console.log(`t=${t.toFixed(3)} doc=${sample(anim,t).hips_y.toFixed(4)} eff=${e.toFixed(4)} phi=${phi.toFixed(1)} w=${w.toFixed(2)} knee=${s.kneeFlexDeg.toFixed(1)} mode=${s.mode}`);
  }
}
console.log(`WORST knee step at 60fps: ${worst.toFixed(1)}deg @ t=${worstT.toFixed(3)}`);
