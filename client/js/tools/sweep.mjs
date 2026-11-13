// Dense doc-time replay of the pure hop solver on a real rig's rest values.
// Usage: node sweep.mjs <animJsonFile> <rigName>
import { readFileSync } from 'node:fs';
import { solveHopLegs, landingEff, tuckCurve, kneeBlendCurve, hopFrame } from '../legs.js';

const rigName = process.argv[3] || 'straight';
const rigs = {
  straight: {
    forward: [0, 0, -1],
    left: { hip: [0.07609198987484002, 0.908985435962677, 0.038501005619764335],
            knee: [0.07609198242425942, 0.5135664939880371, 0.03850099816918374],
            ankle: [0.07609198242425942, 0.09982448816299438, 0.038501001894474036] },
    right: { hip: [-0.07609198987483955, 0.908985435962677, 0.03850100561976432],
             knee: [-0.07609198242425895, 0.5135664939880371, 0.038500998169183724],
             ankle: [-0.07609198242425895, 0.09982448816299438, 0.03850100189447402] },
  },
  // mirrored VRM0-style rig: same shape, knee bent slightly BACKWARD at rest
  backknee: {
    forward: [0, 0, -1],
    left: { hip: [0.076, 0.909, 0.0385], knee: [0.076, 0.52, 0.015], ankle: [0.076, 0.0998, 0.04] },
    right: { hip: [-0.076, 0.909, 0.0385], knee: [-0.076, 0.52, 0.015], ankle: [-0.076, 0.0998, 0.04] },
  },
};
const rig = rigs[rigName];
const file = process.argv[2];
const raw = JSON.parse(readFileSync(file, 'utf8'));
const anims = raw.animations || [raw];
const { forward } = hopFrame(rig.forward);
const axisX = forward;
for (const anim of anims) {
  const dur = anim.duration_s;
  const eff = landingEff(anim), tuck = tuckCurve(anim), blend = kneeBlendCurve(anim);
  const N = Math.round(dur * 240);
  let prevKnee = {}, fails = [];
  for (let i = 0; i <= N; i++) {
    const t = (i / N) * dur;
    const e = eff(t), phi = tuck(t), w = blend(t);
    const solved = solveHopLegs({
      legs: { left: rig.left, right: rig.right },
      forward: rig.forward, hipsY: e, tuckFlexDeg: phi, blendW: w,
    });
    for (const side of ['left', 'right']) {
      const s = solved[side];
      if (!s) continue;
      // knee forward offset from hip->ankle line (world, character fwd)
      const hip = [rig[side].hip[0], rig[side].hip[1] + e, rig[side].hip[2]];
      const k = s.kneePos, a = s.anklePos;
      const line = [a[0]-hip[0], a[1]-hip[1], a[2]-hip[2]];
      const ll = Math.hypot(...line);
      const tt = Math.max(0, Math.min(ll, ((k[0]-hip[0])*line[0]+(k[1]-hip[1])*line[1]+(k[2]-hip[2])*line[2])/(ll*ll)));
      const Pc = [hip[0]+line[0]*tt, hip[1]+line[1]*tt, hip[2]+line[2]*tt];
      const fwdOff = (k[0]-Pc[0])*forward[0] + (k[2]-Pc[2])*forward[2];
      const thighFwd = (k[0]-hip[0])*forward[0] + (k[2]-Pc[2]*0)*forward[2];
      const ankFwd = (a[0]-k[0])*forward[0] + (a[2]-k[2])*forward[2];
      const thighPitch = Math.atan2(thighFwd, -(k[1]-hip[1])) * 180/Math.PI;
      if (s.kneeFlexDeg > 10 && fwdOff < -0.002)
        fails.push(`t=${t.toFixed(3)} ${side} mode=${s.mode} knee BEHIND ${(fwdOff*1000).toFixed(1)}mm flex=${s.kneeFlexDeg.toFixed(1)} eff=${e.toFixed(3)} phi=${phi.toFixed(1)} w=${w.toFixed(2)} ankFwd=${(ankFwd*1000).toFixed(0)}`);
      if (thighPitch < -5)
        fails.push(`t=${t.toFixed(3)} ${side} mode=${s.mode} THIGH BACK ${thighPitch.toFixed(1)}deg flex=${s.kneeFlexDeg.toFixed(1)} eff=${e.toFixed(3)} w=${w.toFixed(2)}`);
      const pk = prevKnee[side];
      if (pk !== undefined && Math.abs(s.kneeFlexDeg - pk) > 15 * (dur / N) * 60)
        fails.push(`t=${t.toFixed(3)} ${side} KNEE RATE ${Math.abs(s.kneeFlexDeg-pk).toFixed(1)}deg/frame flex=${s.kneeFlexDeg.toFixed(1)}`);
      prevKnee[side] = s.kneeFlexDeg;
    }
  }
  console.log(`${anim.name}: ${fails.length} violations (240 Hz sweep, ${rigName})`);
  for (const f of fails.slice(0, 25)) console.log('  ', f);
}
