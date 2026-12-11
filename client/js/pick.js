// Raycast limb picking (docs/IK_CCD.md "Raycast picking") — pure module,
// three.js passed in (like motion.js / pose.js), no DOM.
//
// Why colliders instead of the skinned meshes: client/js/release.js empties
// the morph arrays after GPU upload, so a real SkinnedMesh raycast would
// read released geometry. Instead every limb bone carries an INVISIBLE
// capsule collider, built at attach from the rig's measured proportions
// (bone lengths, shoulder width, head length) and the same sizes the 2D
// part boxes use. The colliders are NEVER added to the scene graph (so
// motion.js' Box3.setFromObject(vrm.scene) never sees them and the camera
// framing is untouched) and never rendered: at pick time the ray is
// transformed against the bone's CURRENT matrixWorld, which
// `bone.updateWorldMatrix(true, false)` refreshes first — the collider
// follows the NORMALIZED bone with no one-frame lag.
//
// Ray-capsule intersection is analytic (segment-ray closest approach +
// sphere caps), nearest hit wins. A collider maps to the existing part ids
// computeParts() uses: hand_l/hand_r, arm_l/arm_r (lowerArm OR upperArm),
// foot_l/foot_r, head, torso, hips. Upper leg maps to `hips` (IK_CCD.md:
// "upper leg maps to hips as today's boxes do"); lower leg maps to `foot_*`
// (the nearest existing leg id — the 2D boxes have no shin rect).
//
// VRM 0.x note: after VRMUtils.rotateVRM0 the model faces +Z and arm axes
// mirror — nothing here assumes a facing; everything is world-space from
// the normalized nodes. Missing bones (VRM 0.x rigs lack chest/shoulders)
// are null-guarded: the collider is simply skipped.

// Collider table: bone -> part id. Order = build order (irrelevant: nearest
// hit wins, not table order).
import { HEAD_TOP, headHatPad } from './touch_parts.js';
import { torsoBandAt } from './touch.js';

export const PICK_BONES = [
  { bone: 'leftUpperArm', part: 'arm_l' },
  { bone: 'leftLowerArm', part: 'arm_l' },
  { bone: 'leftHand', part: 'hand_l' },
  { bone: 'rightUpperArm', part: 'arm_r' },
  { bone: 'rightLowerArm', part: 'arm_r' },
  { bone: 'rightHand', part: 'hand_r' },
  { bone: 'leftUpperLeg', part: 'hips' },    // IK_CCD.md: upper leg -> hips
  { bone: 'leftLowerLeg', part: 'foot_l' },  // nearest existing leg id
  { bone: 'leftFoot', part: 'foot_l' },
  { bone: 'rightUpperLeg', part: 'hips' },
  { bone: 'rightLowerLeg', part: 'foot_r' },
  { bone: 'rightFoot', part: 'foot_r' },
  { bone: 'head', part: 'head' },
  { bone: 'hips', part: 'hips' },
];

// Radii in metres, sized like the 2D part boxes they back (hand box 0.055,
// arm box 0.05, foot box 0.07/0.05, head 0.55*headLen, torso 0.425*shW).
const RADII = {
  upperArm: 0.05, lowerArm: 0.048, hand: 0.06,
  upperLeg: 0.07, lowerLeg: 0.055, foot: 0.06,
};

/**
 * Build the capsule colliders for an attached VRM.
 * `vrm` needs .humanoid.getNormalizedBoneNode(name); `rig` is motion.rig
 * (arms[].l1/l2, legs, shoulderWidth, headLen) — all optional, measured
 * proportions fall back to defaults. Returns a plain array of colliders
 * {part, boneName, bone, boneB, boneBName, a, b, r} — NOT scene objects.
 * A two-bone collider (torso: spine -> bust, hip-side end extended 0.06 m
 * below the bone origin via `aExt`) carries boneB.
 */
export function buildColliders(THREE, vrm, rig = null) {
  if (!vrm || !vrm.humanoid) return [];
  const nb = (n) => {
    const b = vrm.humanoid.getNormalizedBoneNode(n);
    return b && b.isObject3D ? b : null;
  };
  const shW = rig?.shoulderWidth > 0 ? rig.shoulderWidth : 0.3;
  const headLen = rig?.headLen > 0 ? rig.headLen : 0.22;
  const out = [];
  const push = (c) => out.push(c);

  // single-bone limb capsule: segment = bone origin -> child joint (or a
  // world-up extension for the head), stored in the bone's LOCAL frame so
  // it follows the bone exactly.
  const limb = (boneName, part, kind, r) => {
    const bone = nb(boneName);
    if (!bone) return;
    bone.updateWorldMatrix(true, false);
    const w0 = bone.getWorldPosition(new THREE.Vector3());
    let w1 = null;
    if (kind === 'hand' || kind === 'foot') {
      w1 = null;                       // sphere (degenerate capsule)
    } else if (kind === 'head') {
      // axis reaches the VISIBLE head top (skull + hair/hat pad — the same
      // measure the 2D head rect uses, touch_parts.js) minus the cap radius,
      // so the sphere cap covers hair/hat: a press on the top of her head
      // must pick 'head' (pat), not miss to the window behind.
      const rr = r ?? RADII[kind];
      const top = HEAD_TOP * headLen + headHatPad(rig);
      w1 = w0.clone().add(new THREE.Vector3(
        0, Math.max(0.55 * headLen, top - rr), 0));
    } else {
      // child joint: upperArm->lowerArm, lowerArm->hand, legs likewise
      const childName = { upperArm: 'LowerArm', lowerArm: 'Hand',
                          upperLeg: 'LowerLeg', lowerLeg: 'Foot' }[kind];
      const side = boneName.startsWith('left') ? 'left' : 'right';
      const child = nb(side + childName);
      if (child) {
        child.updateWorldMatrix(true, false);
        w1 = child.getWorldPosition(new THREE.Vector3());
      }
    }
    if (!w1) w1 = w0.clone();
    const a = bone.worldToLocal(w0.clone());
    const b = bone.worldToLocal(w1.clone());
    push({ part, boneName, bone, boneB: null, boneBName: null,
           a, b, r: r ?? RADII[kind] });
  };

  limb('leftUpperArm', 'arm_l', 'upperArm');
  limb('leftLowerArm', 'arm_l', 'lowerArm');
  limb('leftHand', 'hand_l', 'hand');
  limb('rightUpperArm', 'arm_r', 'upperArm');
  limb('rightLowerArm', 'arm_r', 'lowerArm');
  limb('rightHand', 'hand_r', 'hand');
  limb('leftUpperLeg', 'hips', 'upperLeg');
  limb('leftLowerLeg', 'foot_l', 'lowerLeg');
  limb('leftFoot', 'foot_l', 'foot');
  limb('rightUpperLeg', 'hips', 'upperLeg');
  limb('rightLowerLeg', 'foot_r', 'lowerLeg');
  limb('rightFoot', 'foot_r', 'foot');
  limb('head', 'head', 'head', 0.5 * headLen);

  // hips: short sphere at the pelvis (backs the 2D hips box)
  {
    const bone = nb('hips');
    if (bone) {
      bone.updateWorldMatrix(true, false);
      const o = bone.getWorldPosition(new THREE.Vector3());
      push({ part: 'hips', boneName: 'hips', bone, boneB: null,
             boneBName: null, a: bone.worldToLocal(o.clone()),
             b: bone.worldToLocal(o.clone()), r: 0.3 * shW });
    }
  }

  // torso: two-bone capsule spine -> bust (upperChest preferred, then
  // chest, then neck as the endpoint fallback; hips only when the rig has
  // no spine), so it follows spine bend. TZ2: the hip-side end is extended
  // ~0.06 m below the bone origin (aExt, world -Y — the SAME extension
  // computeParts() applies to its rect axis) so the capsule reaches the
  // groin and the 0.3/0.7 bands land on waist and bust. It must NOT start
  // at the hips: a hips->chest capsule would swallow the hips sphere whole
  // (nearest hit = torso everywhere) and `hips` could never win. Radius
  // matches the hips sphere (0.3*shW); the 2D torso box is wider and stays
  // the rect fallback for the sides. The neck endpoint keeps a torso
  // capsule on rigs that export no chest at all (VRM 0.x / sparse PMX
  // conversions): endpoint = the neck bone's world position, i.e. the neck
  // base.
  {
    const aName = nb('spine') ? 'spine' : 'hips';
    const bName = nb('upperChest') ? 'upperChest'
      : nb('chest') ? 'chest' : 'neck';
    const a = nb(aName), b = nb(bName);
    if (a && b && a !== b) {
      push({ part: 'torso', boneName: aName, bone: a, boneB: b,
             boneBName: bName,
             a: new THREE.Vector3(), b: new THREE.Vector3(),
             aExt: new THREE.Vector3(0, -0.06, 0),
             r: 0.3 * shW });
    }
  }
  return out;
}

/**
 * Analytic ray-capsule entry distance. O/D: ray origin + UNIT direction;
 * P0/P1: capsule axis endpoints (world); r: radius. Returns the smallest
 * t >= 0 where the ray enters the capsule, or null. Exact: sphere caps +
 * cylinder side via segment-ray closest approach.
 */
export function rayCapsule(THREE, O, D, P0, P1, r) {
  const dd = P1.clone().sub(P0);
  const L = dd.length();
  if (L > 1e-9) dd.divideScalar(L); else dd.set(0, 1, 0);
  const w = O.clone().sub(P0);
  const b = D.dot(dd);
  const d0 = D.dot(w);
  const e0 = dd.dot(w);
  let best = null;
  const consider = (t) => {
    if (Number.isFinite(t) && t >= 0 && (best === null || t < best)) best = t;
  };
  // sphere caps at both endpoints
  const cap = (C) => {
    const ww = O.clone().sub(C);
    const B = D.dot(ww);
    const disc = B * B - (ww.lengthSq() - r * r);
    if (disc < 0) return;
    const sq = Math.sqrt(disc);
    consider(-B - sq);
    consider(-B + sq);
  };
  cap(P0);
  cap(P1);
  // cylinder side: closest approach of ray and segment axis
  const denom = 1 - b * b;
  let s, t;
  if (Math.abs(denom) > 1e-6) {
    s = (b * e0 - d0) / denom;
    t = e0 + s * b;
  } else {
    s = 0; t = e0;                    // (near-)parallel: project on axis
  }
  const tc = Math.max(0, Math.min(L, t));
  s = tc * b - d0;                    // ray param at the clamped axis point
  if (s >= 0) {
    const off = O.clone().addScaledVector(D, s)
      .sub(P0).addScaledVector(dd, -tc);
    const d2 = off.lengthSq();
    if (d2 <= r * r) consider(s - Math.sqrt(Math.max(0, r * r - d2)));
  }
  return best;
}

/**
 * Nearest capsule hit for a world-space ray. Returns
 * {part, bone, local, dist, point} — `bone` the normalized bone name the
 * `local` hit point is expressed in (the grab anchor frame), `local` its
 * coordinates in that bone's LOCAL frame, or null when nothing is hit.
 * Refreshes each bone's world matrix first: colliders follow the normalized
 * bones on the SAME frame (no one-frame lag).
 */
export function pickRay(THREE, colliders, origin, direction) {
  if (!colliders || !colliders.length) return null;
  const D = direction.clone().normalize();
  let best = null;
  for (const c of colliders) {
    const bone = c.bone;
    if (!bone) continue;
    bone.updateWorldMatrix(true, false);
    let w0, w1;
    if (c.boneB) {
      c.boneB.updateWorldMatrix(true, false);
      w0 = bone.getWorldPosition(new THREE.Vector3());
      w1 = c.boneB.getWorldPosition(new THREE.Vector3());
      // TZ2: the torso capsule's hip-side end is extended ~0.06 m below the
      // bone origin (world -Y) so the capsule reaches the groin; the SAME
      // extension computeParts() applies to its rect axis.
      if (c.aExt) w0.add(c.aExt);
    } else {
      w0 = bone.localToWorld(c.a.clone());
      w1 = bone.localToWorld(c.b.clone());
    }
    const t = rayCapsule(THREE, origin, D, w0, w1, c.r);
    if (t !== null && (best === null || t < best.dist)) {
      const point = origin.clone().addScaledVector(D, t);
      best = { part: c.part, bone: c.boneName,
               local: bone.worldToLocal(point.clone()).toArray(),
               dist: t, point: point.toArray() };
      // TZ2: the two-bone torso capsule (extended hip-side end w0 — spine
      // bone origin minus 0.06 m, hips fallback when the rig has no spine —
      // to the bust end w1) also classifies the hit by axial position:
      // `band` = lower_waist/torso/upper_chest via torsoBandAt at the
      // 0.3/0.7 boundaries. `part` stays 'torso'; the page remaps via
      // resolvePickPart. The axis matches computeParts()' three torso rects.
      if (c.boneB) {
        const axis = w1.clone().sub(w0);
        const len2 = axis.lengthSq();
        const axial = len2 > 1e-12
          ? point.clone().sub(w0).dot(axis) / len2 : 0;
        best.band = torsoBandAt(axial);
      }
    }
  }
  return best;
}

/**
 * Pick at viewport pixel (x, y) through `camera` (a THREE.Raycaster from
 * the camera through the press NDC provides the ray, per the contract).
 * viewW/viewH = the px space x/y live in (the page uses innerWidth/Height,
 * the same space as the 2D part rects).
 */
export function pickAt(THREE, colliders, camera, x, y, viewW, viewH) {
  if (!colliders || !colliders.length || !camera) return null;
  camera.updateMatrixWorld();
  const ndc = new THREE.Vector2((x / viewW) * 2 - 1, -(y / viewH) * 2 + 1);
  const rc = new THREE.Raycaster();
  rc.setFromCamera(ndc, camera);
  return pickRay(THREE, colliders, rc.ray.origin, rc.ray.direction);
}