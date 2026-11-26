// D2.1 live fix (docs/DANCE.md "D2.1"): in hands_up_sway the raised hands
// must present PALMS FORWARD with each THUMB on the head side. The raised-arm
// IK leaves the roll about the forearm arbitrary (minimal-arc from rest);
// applyDanceHandTwist adds the pronation/supination, derived per frame from
// each rig's REST hand geometry (palm normal by the finger-root ray-vote,
// thumb side by the thumb root) — never a per-rig or VRM0/VRM1 constant —
// split across LowerArm roll and Hand roll so no single bone twists ~90 deg.
//
// The fake rigs below hang anatomical hands (right: thumb on local +x,
// left: x-mirrored), then stress the conventions the real rigs ship with:
// mirrored side layout, a spun rest hand frame, a rest pose whose palm
// faces BACKWARD, and one whose palm faces INWARD. After the raised solve
// the gates are the docs ones: palm normal · character forward >= 0.6 and
// the thumb root medial of the middle-finger root.
//
// ROUND D4 UPDATE (docs/DANCE.md "Round D4" item 2, owner texture-blip
// report): the D2 "split so no single bone twists ~90 deg" rule is
// SUPERSEDED. The LowerArm's roll share is now capped at 35 deg from rest
// (sleeve-skin budget), the Hand carries the rigid remainder, a constant
// cosmetic humeral roll takes a third of the relative twist, optional
// twist bones carry more, and the whole choice LOCKS once per
// hands_up_sway segment so the stateless 180-deg candidate flip cannot
// blip the sleeve on the beat. The capture gates (lowerArm roll <= 35,
// frame-to-frame roll change <= 1.5 deg, palm . forward >= 0.5) grade the
// live rigs; js/dance_d4.test.js grades the flip and continuity.

import test from 'node:test';
import assert from 'node:assert/strict';
import * as THREE from 'three';
import { makeDanceRig, applyDanceArms, applyDanceHandTwist } from './dance_stage.js';

const DEG = 180 / Math.PI;
const FWD = [0, 0, 1];                 // character forward (landmark-derived)
const LEFT = [1, 0, 0];                // character-left unit for FWD

const P_SAMPLE = {
  armW: 1, armSway: 0, armWig: { y: 0, z: 0 }, elbowFlex: { left: 0, right: 0 },
};

/**
 * Head/eyes + both arm chains with a born-curved anatomical hand per side.
 * `mirror` x-mirrors the WHOLE rig (side positions, eye order and the hand
 * layout — a rig whose side convention is inverted, like the VRM 0.x maps;
 * each hand keeps its own chirality, so palm-forward + thumb-medial stays
 * physically achievable on every variant). `spun` bakes an arbitrary rest
 * rotation into both hand bones; `back` puts the rest palm facing backward;
 * `inward` puts it facing the body midline.
 */
function makeTwistRig({ mirror = false, spun = false, back = false, inward = false } = {}) {
  const root = new THREE.Object3D();
  const nodes = {};
  const mk = (name, parent, x, y, z) => {
    const o = new THREE.Object3D();
    o.position.set(x, y, z);
    parent.add(o);
    nodes[name] = o;
    return o;
  };
  const s = mirror ? -1 : 1;           // side convention flip for the whole rig
  // proportions copied from the round-D1/D2 fixture (js/dance.test.js
  // makeRig): stylized 2.3-head-length arms, narrow shoulders — the body
  // the docs raised-arm gate set describes.
  const head = mk('head', root, 0, 1.68, 0);
  mk('eyeLeft', head, s * 0.033, 0.06, 0.05);
  mk('eyeRight', head, -s * 0.033, 0.06, 0.05);
  const Y = new THREE.Vector3(0, 1, 0);
  const rest = {};
  for (const [side, base] of [['right', -1], ['left', 1]]) {
    const sgn = s * base;              // which side the arm hangs on
    const up = mk(`${side}UpperArm`, root, sgn * 0.115, 1.43, 0);
    // arms hang with the wrist slightly ahead of the elbow (real rigs never
    // hang exactly straight down, and an exactly-antiparallel rest->raise arc
    // is degenerate for the minimal-arc orientation the stage uses)
    const lo = mk(`${side}LowerArm`, up, 0, -0.185, -0.015);
    const hand = mk(`${side}Hand`, lo, 0, -0.17, 0.04);
    // anatomical hand of THIS side hanging down (right: thumb local +x;
    // left: x-mirrored layout); the mirrored rig gives each side the other
    // side's layout, so the solve must re-derive every axis from rest.
    let sx = side === 'right' ? 1 : -1;
    if (mirror) sx = -sx;
    const curl = (o, a) => o.quaternion.setFromAxisAngle(new THREE.Vector3(1, 0, 0), a);
    for (const [f, x, y, l1, l2] of [
      ['Index', 0.033, 0.068, 0.030, 0.024], ['Middle', 0.011, 0.072, 0.034, 0.026],
      ['Ring', -0.011, 0.071, 0.030, 0.024], ['Little', -0.032, 0.064, 0.024, 0.020]]) {
      const p = mk(`${side}${f}Proximal`, hand, sx * x, y, 0);
      curl(p, 1.05);                   // born ~60 deg curled, palm-side (+z)
      const i = mk(`${side}${f}Intermediate`, p, 0, l1, 0);
      curl(i, 0.9);
      const d = mk(`${side}${f}Distal`, i, 0, l2, 0);
      curl(d, 0.7);
    }
    const tp = mk(`${side}ThumbProximal`, hand, sx * 0.05, 0.015, 0.008);
    curl(tp, 0.6);
    const ti = mk(`${side}ThumbIntermediate`, tp, sx * 0.012, 0.024, 0);
    curl(ti, 0.5);
    mk(`${side}ThumbDistal`, ti, sx * 0.006, 0.018, 0);
    // BASE hand rest: 180 deg about local z — knuckles hang DOWN (away from
    // the elbow), palm forward, thumb outward (anatomical). The raised solve
    // then flips it; the variants rotate the resting palm to backward /
    // midline / an arbitrary spun frame.
    const q0h = new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(0, 0, 1), Math.PI);
    const qv = new THREE.Quaternion();
    if (back) qv.setFromAxisAngle(Y, Math.PI);
    else if (inward) qv.setFromAxisAngle(Y, sgn * Math.PI / 2);
    if (spun) qv.multiply(new THREE.Quaternion().setFromEuler(new THREE.Euler(0.55, 2.3, -0.7)));
    hand.quaternion.copy(q0h).multiply(qv);
  }
  root.updateMatrixWorld(true);
  for (const n of Object.keys(nodes)) rest[n] = nodes[n].quaternion.clone();
  return {
    root, nodes, rest,
    danceRig: makeDanceRig(THREE, (b) => nodes[b] || null, FWD),
    st: { fingerRest: null },
  };
}

// ground-truth palm normal, computed from LIVE world finger positions by the
// physics definition (independent of the module's cache): cross of the
// knuckle fan and the wrist->middle ray, sign fixed to the side the fingers
// curl TOWARD (the palm).
function palmWorld(nodes, side) {
  const wp = (b) => nodes[b].getWorldPosition(new THREE.Vector3());
  const wrist = wp(`${side}Hand`);
  const aR = wp(`${side}IndexProximal`), bR = wp(`${side}LittleProximal`);
  const mR = wp(`${side}MiddleProximal`);
  const n = bR.clone().sub(aR).cross(mR.clone().sub(wrist)).normalize();
  let vote = 0;
  for (const f of ['Index', 'Middle', 'Ring', 'Little']) {
    const P0 = wp(`${side}${f}Proximal`), I0 = wp(`${side}${f}Intermediate`);
    const ray = P0.clone().sub(wrist).normalize();
    const v = I0.clone().sub(P0);
    const dev = v.sub(ray.multiplyScalar(v.dot(ray)));
    vote += Math.sign(dev.dot(n));
  }
  if (vote < 0) n.negate();
  return n;
}
// lateral offset (character-left component) of the THUMB TIP from the
// middle-finger TIP, signed so > 0 means the thumb leans OUTWARD. Tips,
// not roots: real rigs (furina/jahoda capture) place the thumbProximal
// bone head off the visible thumb.
function thumbOutward(nodes, danceRig, side) {
  const wp = (b) => nodes[b].getWorldPosition(new THREE.Vector3());
  const endOf = (base) => {
    for (const sfx of ['Distal', 'Intermediate', 'Proximal']) {
      if (nodes[`${base}${sfx}`]) return wp(`${base}${sfx}`);
    }
    return null;
  };
  const d = endOf(`${side}Thumb`).sub(endOf(`${side}Middle`));
  return (danceRig.arms[side].sideSign ?? 1) * d.dot(new THREE.Vector3(...LEFT));
}

const VARIANTS = [
  ['plain', {}],
  ['mirrored', { mirror: true }],
  ['spun', { spun: true }],
  ['palm-backward', { back: true }],
  ['palm-inward', { inward: true }],
  ['mirrored+backward', { mirror: true, back: true }],
  ['mirrored+inward', { mirror: true, inward: true }],
  ['mirrored+spun', { mirror: true, spun: true }],
];

test('D2.1 twist: after the raised solve every variant faces palms forward, thumbs to the head', () => {
  for (const [label, opts] of VARIANTS) {
    const t2 = makeTwistRig(opts);
    const node = (b) => t2.nodes[b] || null;
    t2.root.updateMatrixWorld(true);
    assert.equal(applyDanceArms(THREE, t2.danceRig, node, 'hands_up_sway', P_SAMPLE, t2.st), true,
      `${label}: raised-arm mode did not run`);
    t2.root.updateMatrixWorld(true);
    const before = {};
    for (const side of ['left', 'right']) {
      before[`${side}LowerArm`] = t2.nodes[`${side}LowerArm`].quaternion.clone();
      before[`${side}Hand`] = t2.nodes[`${side}Hand`].quaternion.clone();
    }
    assert.equal(applyDanceHandTwist(THREE, t2.danceRig, node, 1, t2.st), true,
      `${label}: applyDanceHandTwist wrote nothing at full weight`);
    t2.root.updateMatrixWorld(true);
    for (const side of ['left', 'right']) {
      const n = palmWorld(t2.nodes, side);
      const pd = n.dot(new THREE.Vector3(...FWD));
      assert.ok(pd >= 0.6,
        `${label}/${side}: palm . forward = ${pd.toFixed(3)} < 0.6 after the twist`);
      const out = thumbOutward(t2.nodes, t2.danceRig, side);
      assert.ok(out < 0,
        `${label}/${side}: thumb root is NOT medial of the middle root (outward=${out.toFixed(4)})`);
      // D4 allocation asserts (supersede the D2 <=90-per-bone angleTo cap:
      // the Hand now CARRIES the rigid remainder by design)
      const spl = t2.st.lastTwistSplit[side];
      assert.ok(spl, `${label}/${side}: twist reported no split`);
      assert.ok(Math.abs(spl.lo) <= 35.01,
        `${label}/${side}: LowerArm roll share ${spl.lo.toFixed(1)} deg > 35 (D4 cap)`);
      assert.equal(Math.abs(spl.upper) <= 30.01, true,
        `${label}/${side}: humeral roll ${spl.upper.toFixed(1)} deg > 30 (D4 cap)`);
      if (Math.abs(t2.st.lastTwist[side]) >= 25) {
        const tr = t2.st.twistTrack[side];
        assert.ok(tr && Math.abs(spl.roll - tr.roll * 57.29577951308232) < 0.01,
          `${label}/${side}: engaged twist not tracked at full steady raised weight`);
      }
    }
  }
});

test('D2.1 RED proof: without the twist the bare raised solve flips a palm-forward hang palm-BACKWARD', () => {
  // the owner's live failure, encoded: arms hanging with palms forward, the
  // minimal-arc raise brings the hands up BACKWARD (backs of the hands to
  // the viewer) — the exact Jahoda report — and only the twist fixes it.
  const t2 = makeTwistRig({});
  const node = (b) => t2.nodes[b] || null;
  const restPalm = palmWorld(t2.nodes, 'left');
  assert.ok(restPalm.dot(new THREE.Vector3(...FWD)) > 0.6, 'variant rest palm is not forward');
  t2.root.updateMatrixWorld(true);
  applyDanceArms(THREE, t2.danceRig, node, 'hands_up_sway', P_SAMPLE, t2.st);
  t2.root.updateMatrixWorld(true);
  assert.equal(applyDanceHandTwist(THREE, t2.danceRig, node, 0, t2.st), false,
    'twist at weight 0 must write nothing');
  const n = palmWorld(t2.nodes, 'left');
  assert.ok(n.dot(new THREE.Vector3(...FWD)) < 0.4,
    `without the twist palm . forward = ${n.dot(new THREE.Vector3(...FWD)).toFixed(3)} — the IK alone already fixes it?`);
});

test('D2.1 curl-palm normal: agrees with the palm-side physics at rest, and recovers when the cached ray-vote normal is garbage', () => {
  for (const [label, opts] of VARIANTS) {
    const t2 = makeTwistRig(opts);
    const node = (b) => t2.nodes[b] || null;
    t2.root.updateMatrixWorld(true);
    applyDanceHandTwist(THREE, t2.danceRig, node, 1, t2.st);  // caches geo at rest
    t2.root.updateMatrixWorld(true);
    for (const side of ['left', 'right']) {
      const geo = t2.st.fingerGeo.get(side);
      assert.ok(geo && geo.curlPalm, `${label}/${side}: no curlPalm measured`);
      const world = geo.curlPalm.clone().applyQuaternion(
        t2.nodes[`${side}Hand`].getWorldQuaternion(new THREE.Quaternion()));
      const pd = world.dot(palmWorld(t2.nodes, side));
      assert.ok(pd > 0.9,
        `${label}/${side}: curlPalm off the palm side at rest (dot=${pd.toFixed(3)})`);
    }
    // sabotage: the failure measured on the live rigs — a ray-vote normal
    // pointing along the finger axis (flat-handed knuckle layout). The twist
    // must ride curlPalm and still land palms forward, thumbs medial.
    for (const side of ['left', 'right']) {
      const geo = t2.st.fingerGeo.get(side);
      geo.normal.set(0, 1, 0.09);            // furina's measured garbage axis
      geo.vote = 4;
    }
    t2.root.updateMatrixWorld(true);
    applyDanceArms(THREE, t2.danceRig, node, 'hands_up_sway', P_SAMPLE, t2.st);
    t2.root.updateMatrixWorld(true);
    // the D4.2 tracker SLEWS (<= 72 deg/s on the page clock): the raise
    // happened between the two calls, so let the virtual-60Hz clock run the
    // worst-case 180 deg across (> 2.5 s) before grading the settled pose.
    for (let f = 0; f < 300; f++) {
      applyDanceHandTwist(THREE, t2.danceRig, node, 1, t2.st);
    }
    t2.root.updateMatrixWorld(true);
    for (const side of ['left', 'right']) {
      const n = palmWorld(t2.nodes, side);
      const pd = n.dot(new THREE.Vector3(...FWD));
      assert.ok(pd >= 0.6,
        `${label}/${side}: ray-vote sabotage, palm . forward = ${pd.toFixed(3)} < 0.6`);
      const out = thumbOutward(t2.nodes, t2.danceRig, side);
      assert.ok(out < 0,
        `${label}/${side}: ray-vote sabotage, thumb outward=${out.toFixed(4)}`);
    }
  }
});

test('D2.1 twist blends by the arm weight and leaves exact rest at weight 0', () => {
  const measure = (w) => {
    const t2 = makeTwistRig({ back: true });
    const node = (b) => t2.nodes[b] || null;
    t2.root.updateMatrixWorld(true);
    applyDanceArms(THREE, t2.danceRig, node, 'hands_up_sway', P_SAMPLE, t2.st);
    t2.root.updateMatrixWorld(true);
    // The split may legally cancel the IK's natural lowerArm roll (roll is
    // about the elbow->wrist axis; the approved arm position is untouched),
    // so the blend is measured on what the fix is FOR: the palm normal.
    const before = palmWorld(t2.nodes, 'left');
    const r0 = {};
    for (const b of Object.keys(t2.nodes)) r0[b] = t2.nodes[b].quaternion.clone();
    applyDanceHandTwist(THREE, t2.danceRig, node, w, t2.st);
    t2.root.updateMatrixWorld(true);
    const after = palmWorld(t2.nodes, 'left');
    const d = Math.max(-1, Math.min(1, before.dot(after)));
    return {
      twist: Math.acos(d) * 57.29577951308232,
      t2, node, r0,
    };
  };
  const zero = measure(0);
  // exact rest at weight 0: with the arm solve faded out too, nothing moves
  const t2 = makeTwistRig({ back: true });
  const node0 = (b) => t2.nodes[b] || null;
  t2.root.updateMatrixWorld(true);
  applyDanceArms(THREE, t2.danceRig, node0, 'hands_up_sway',
    { ...P_SAMPLE, armW: 0 }, t2.st);
  t2.root.updateMatrixWorld(true);
  applyDanceHandTwist(THREE, t2.danceRig, node0, 0, t2.st);
  t2.root.updateMatrixWorld(true);
  for (const b of Object.keys(t2.nodes)) {
    assert.ok(t2.nodes[b].quaternion.angleTo(t2.rest[b]) <= 1e-6,
      `${b} moved at weight 0 (not exact rest)`);
  }
  const half = measure(0.5);
  const full = measure(1);
  // the palm normal is recomputed by ray-vote twice; fp noise there is
  // ~1e-6 deg even with zero motion (exact node rest is asserted below).
  assert.ok(zero.twist < 1e-4, `weight-0 twist ${zero.twist.toFixed(12)} deg != 0`);
  assert.ok(full.twist > 30, `full twist only ${full.twist.toFixed(1)} deg — nothing to blend`);
  assert.ok(half.twist > 5 && half.twist <= full.twist * 0.62,
    `blend broken: half ${half.twist.toFixed(1)} vs full ${full.twist.toFixed(1)} deg`);
});
