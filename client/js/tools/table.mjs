// Frame table around a doc-time window: node tools/table.mjs <anims> <rig> <name> <t0> <t1> [step]
import { readFileSync } from 'node:fs';
import { solveHopLegs, landingEff, tuckCurve, kneeBlendCurve, hopFrame } from '../legs.js';
const rigs = {
  straight: { forward: [0, 0, -1],
    left: { hip: [0.0761, 0.9090, 0.0385], knee: [0.0761, 0.5136, 0.0385], ankle: [0.0761, 0.0998, 0.0385] },
    right: { hip: [-0.0761, 0.9090, 0.0385], knee: [-0.0761, 0.5136, 0.0385], ankle: [-0.0761, 0.0998, 0.0385] } },
};
const [file, rigName, name, t0, t1, step = 0.01] = process.argv.slice(2);
const rig = rigs[rigName || 'straight'];
const anims = JSON.parse(readFileSync(file, 'utf8')).animations;
const anim = anims.find((a) => a.name === name);
const { forward } = hopFrame(rig.forward);
const eff = landingEff(anim), tuck = tuckCurve(anim), blend = kneeBlendCurve(anim);
for (let t = +t0; t <= +t1 + 1e-9; t += +step) {
  const e = eff(t), phi = tuck(t), w = blend(t);
  const solved = solveHopLegs({ legs: { left: rig.left, right: rig.right },
    forward: rig.forward, hipsY: e, tuckFlexDeg: phi, blendW: w });
  const s = solved.left;
  const hip = [rig.left.hip[0], rig.left.hip[1] + e, rig.left.hip[2]];
  const [k, a] = [s.kneePos, s.anklePos];
  const line = a.map((v, i) => v - hip[i]); const ll = Math.hypot(...line);
  const u = line.map((v) => v / ll);
  const tt = Math.max(0, Math.min(ll, (k[0]-hip[0])*u[0]+(k[1]-hip[1])*u[1]+(k[2]-hip[2])*u[2]));
  const fwdOff = ((k[0]-(hip[0]+u[0]*tt))*forward[0] + (k[2]-(hip[2]+u[2]*tt))*forward[2]) * 1000;
  const ankFwd = ((a[0]-k[0])*forward[0] + (a[2]-k[2])*forward[2]) * 1000;
  const thighPitch = Math.atan2((k[0]-hip[0])*forward[0]+(k[2]-hip[2])*forward[2], -(k[1]-hip[1])) * 180/Math.PI;
  console.log(`t=${t.toFixed(3)} eff=${e.toFixed(4)} phi=${phi.toFixed(1)} w=${w.toFixed(2)} mode=${s.mode} knee=${s.kneeFlexDeg.toFixed(1)} fwd=${fwdOff.toFixed(0)}mm thigh=${thighPitch.toFixed(1)} ankFwd=${ankFwd.toFixed(0)}mm footY=${a[1].toFixed(3)}`);
}
