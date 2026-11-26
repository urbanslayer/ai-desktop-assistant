// TEST-ONLY snapshot of the STATELESS D2.1 twist (docs/DANCE.md "D2.1 live
// fix" + the 2026-11-26 "Reviewer decision" it led to). Every frame this
// re-solves the roll about the forearm axis from the LIVE swaying pose and
// picks between the two 180-deg candidates by the thumb-lateral vote — the
// per-frame coin flip the owner saw as a one-frame forearm flip (texture
// blip) or, mid-sway, hands churning SIDE-ON. The allocation writes half the
// solved roll to LowerArm and half to Hand (the D2.1 split), blended by the
// arm weight.
//
// It exists ONLY as the RED control for the tracker tests (js/dance_d4.test.js
// RED proof, js/dance_d42.test.js D4.2-T-D): a control that shows what the
// continuous tracker replaced. Do not import it from page code, do not evolve
// it — freeze it as the baseline.
//
// st.fingerGeo must already be populated (same Map shape applyDanceHandTwist
// builds) — the fixtures call applyDanceFingers or the twist once first.

const DEG = Math.PI / 180;
const clamp = (v, lo, hi) => (v < lo ? lo : v > hi ? hi : v);
const norm3 = (a) => {
  const n = Math.hypot(a[0], a[1], a[2]);
  return n > 1e-9 ? [a[0] / n, a[1] / n, a[2] / n] : [0, 0, 0];
};
const leftUnit = (fwd) => norm3([fwd[2], 0, -fwd[0]]);   // cross([0,1,0], fwd)

export function legacyD21Twist(THREE, rig, node, w, st) {
  const ww = clamp(w || 0, 0, 1);
  if (ww <= 1e-3 || !rig?.arms || !st?.fingerGeo) return false;
  const F = norm3([rig.fwd[0], 0, rig.fwd[2]]);
  const Lv = leftUnit(F);
  let any = false;
  for (const side of ['right', 'left']) {
    const arm = rig.arms[side];
    const loN = node(`${side}LowerArm`), handN = node(`${side}Hand`);
    const geo = st.fingerGeo.get(side);
    if (!arm || !loN || !handN || !geo) continue;
    const E = loN.getWorldPosition(new THREE.Vector3());
    const W0 = handN.getWorldPosition(new THREE.Vector3());
    const a = W0.clone().sub(E);
    if (a.lengthSq() < 1e-10) continue;
    a.normalize();
    const qh = handN.getWorldQuaternion(new THREE.Quaternion());
    const sgnS = arm.sideSign ?? (side === 'left' ? 1 : -1);
    const perp = (v) => v.sub(a.clone().multiplyScalar(v.dot(a)));
    const palmN0 = geo.curlPalm || geo.normal;
    const perp2 = (v) => v.sub(a.clone().multiplyScalar(v.dot(a)));
    let from = perp2(palmN0.clone().applyQuaternion(qh));
    let to = perp2(new THREE.Vector3(F[0], F[1], F[2]));
    if (from.lengthSq() < 0.02) {
      const mR = geo.roots?.Middle || geo.roots?.Ring || geo.roots?.Index;
      const tR = geo.roots?.Thumb || null;
      if (!mR || !tR) continue;
      from = perp2(tR.clone().sub(mR).applyQuaternion(qh));
      to = perp2(new THREE.Vector3(-sgnS * Lv[0], 0, -sgnS * Lv[2]));
    }
    if (from.lengthSq() < 1e-8 || to.lengthSq() < 1e-8) continue;
    from.normalize(); to.normalize();
    const d = from.dot(to);
    let theta = Math.atan2(from.clone().cross(to).dot(a), d);
    // THE coin flip: re-decide the 180-deg candidate every frame from the
    // swaying thumb-vs-middle lateral (no palm-forward guard — that guard is
    // a D4.2 patch on top, the baseline flipped freely and churned side-on).
    const endOf = (base) => {
      for (const sfx of ['Distal', 'Intermediate', 'Proximal']) {
        const n2 = node(`${side}${base}${sfx}`);
        if (n2) return n2.getWorldPosition(new THREE.Vector3());
      }
      return null;
    };
    const tTip = endOf('Thumb');
    const mTip = endOf('Middle') || endOf('Ring') || endOf('Index');
    const Lw = new THREE.Vector3(Lv[0], 0, Lv[2]).normalize();
    if (tTip && mTip) {
      const D = perp(tTip.sub(mTip));
      if (D.lengthSq() > 1e-6) {
        const outOf = (th) => sgnS * D.clone()
          .applyAxisAngle(a, th).dot(Lw);
        if (outOf(theta + Math.PI) - outOf(theta) < -1e-3) {
          theta += Math.PI;
          if (theta > Math.PI) theta -= 2 * Math.PI;
        }
      }
    }
    // D2.1 split: half the roll on each raised bone, capped at 90 deg/bone.
    const x = clamp(theta / 2, -90 * DEG, 90 * DEG);
    const qLo = new THREE.Quaternion().setFromAxisAngle(a, x);
    const wL = loN.getWorldQuaternion(new THREE.Quaternion());
    const wH = handN.getWorldQuaternion(new THREE.Quaternion());
    const pL = loN.parent
      ? loN.parent.getWorldQuaternion(new THREE.Quaternion()) : new THREE.Quaternion();
    const newWLo = qLo.multiply(wL);
    let locL = pL.clone().invert().multiply(newWLo);
    const newWHand = new THREE.Quaternion().setFromAxisAngle(a, theta - x).multiply(wH);
    const locH = newWLo.clone().invert().multiply(newWHand);
    loN.quaternion.copy(loN.quaternion.clone().slerp(locL, ww));
    handN.quaternion.copy(handN.quaternion.clone().slerp(locH, ww));
    any = true;
  }
  return any;
}
