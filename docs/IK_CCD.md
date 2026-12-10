# CCD arm IK (proxy chain) + raycast limb picking — contract (round IK1)

Status: **IK1 merged 2026-12-10** (IK1-A CCD arms + IK1-B raycast picking). See "As built" below.

## What the owner gets

1. **Arm grabs solve with three.js `CCDIKSolver`** (vendored `three/addons/animation/CCDIKSolver.js`, three 0.179.1)
   instead of the analytic two-bone solver. The chain is `upperArm → lowerArm → hand`, plus an **optional shoulder
   link** that only engages when the grab target is past the arm's reach, so a far drag moves her hand further than
   today's reach clamp allows. Legs and the head keep their tuned solvers unchanged.
2. **`?ik=analytic` keeps today's arm solver** as a fallback (page URL param; default `ccd`). With `?ik=analytic`
   every existing grab test and capture must behave exactly as before this round.
3. **Presses are picked with a `THREE.Raycaster`** against invisible capsule colliders on her limb bones. A ray hit
   decides the part; the existing 2D part boxes (`touch.js hitTest`) stay as the fallback when no capsule is hit.
   The hit point also decides **where on the limb she is held**: grabbing mid-forearm drags that point of the
   forearm (CCD effector = the hit point), not the wrist.

## Owner decisions (2026-12-10)

- CCD is the DEFAULT for ARM grabs, with an optional shoulder link for longer reach; legs keep the analytic solver;
  `?ik=analytic` is the fallback.
- Raycast target = invisible per-limb capsule colliders (fast on big PMX meshes, unaffected by released morph
  arrays — `client/js/release.js` empties morph arrays after upload, so a real skinned-mesh raycast would read
  them), 2D boxes as fallback, hit point = hold point.

## Design rules (both children follow these literally)

### Normalized vs raw bones (three-vrm 3.4.1)

- three-vrm keeps **normalized** humanoid bones (`vrm.humanoid.getNormalizedBoneNode(name)`, identity local rest
  rotation = standardised T-pose, what every page layer animates) and **raw** bones (the real `SkinnedMesh`
  skeleton, written by `vrm.update(dt)` from the normalized rig).
- The page order is fixed: `motion.update` → `danceFrame` → `pose.apply` → `vrm.update(dt)`. IK runs inside
  `pose.apply`, i.e. BEFORE `vrm.update`.
- **Never run `CCDIKSolver` on the VRM's own SkinnedMesh / raw bones**, and never write raw bones. That would
  bypass three-vrm's VRM 1.0 constraints and spring-bone velocity, and be overwritten by the next `vrm.update`.
- Instead build a **lightweight proxy chain**: a private `THREE.SkinnedMesh` (empty `BufferGeometry`, never added
  to the scene, never rendered) whose `Skeleton` holds `root → [shoulder] → upperArm → lowerArm → hand` plus an
  effector bone and a target bone. Each frame:
  1. copy the normalized parent's (chest/upperChest/spine fallback — rigs miss bones, null-guard) WORLD matrix into
     the proxy root, and the normalized chain bones' CURRENT local position + quaternion (the life/dance/keyframe
     pose of this frame) into the proxy bones — stateless: nothing solved is carried between frames;
  2. place the effector bone at the grab anchor (child of proxy lowerArm or hand, see "Grab anchor") and the target
     bone at the (already clamped) IK target, `updateMatrixWorld(true)` on the proxy root;
  3. `solver.update()` with a fixed iteration count;
  4. apply the joint/twist constraints below, then copy the solved LOCAL quaternions back onto the normalized bones,
     blended by the grab weight `ew` exactly where `_grabArm` writes today.
- Because normalized bones have identity rest rotations, proxy locals and normalized locals are the same numbers;
  a test must prove the round trip (copy in → no solve → copy out) is byte-identical.

### Constraints (owner rules from docs/TOUCH.md and the grab rounds — keep every one)

- Elbow = hinge: flex 0–145°, forearm folds to the front/inside. Derive the hinge axis from the rig's MEASURED
  forward/up/right (`_rigFrame()` / `measureFrontWorld`, from toes/eyes landmarks), never per-rig sign constants
  and never the scene quaternion (VRM 0.x is rotated 180° and mirrors arm axes).
  Note: `CCDIKSolver`'s `limitation` keeps only the rotation magnitude (it rebuilds the quaternion from `w`), so a
  limitation axis must be oriented so that POSITIVE rotation is anatomical flexion; a test proves it on a VRM 0.x
  and a VRM 1.0 rig.
- Upper arm: swing within today's limits; **twist (roll about the bone) capped** — limbs never twist with the mouse.
  CCD's shortest-arc steps add roll; remove it with a swing–twist decomposition after the solve (cap the twist vs the
  frame's base pose), not per-iteration Euler clamps alone.
- Shoulder link (only when present on the rig): engages only when `|target − shoulderJoint| > ~0.97 × arm length`;
  elevation ≤ ~20°, protraction/retraction ≤ ~15°, smooth ramp (no step when crossing the threshold).
- The torso-capsule clamp and ray-plane target logic (`clampOutsideCapsule`, `clampGrabTarget`) stay as they are and
  run before the solve.
- Grab in/out blend, release spring-back, the exact ew=0 final frame and `debug()` QA fields keep working; add
  `solver: 'ccd'|'analytic'`, `iterations`, `reachM`, `shoulderDeg` to the arm grab debug entry.

### Grab anchor (seam between IK1-A and IK1-B)

- `pose.setTarget(id, worldPos, opts = {})` gains an optional `opts.anchor = { bone, local: [x, y, z] }`:
  `bone` is a normalized humanoid bone name (`leftLowerArm`, `leftHand`, …) and `local` the hit point in that
  bone's LOCAL frame, captured at grab start. Only the first `setTarget` of a grab sets the anchor; later calls
  without `anchor` keep it. Missing/invalid anchor = today's behaviour (wrist/ankle).
- CCD arm grabs use the anchor as the effector; the analytic fallback and legs ignore it (they keep driving the
  wrist/ankle) — documented, not an error.
- `pose.setSolver('ccd' | 'analytic')` switches the ARM solver at runtime (default `'ccd'`); unknown values are
  ignored with a console warning.

### Raycast picking

- New pure-ish module `client/js/pick.js`: builds capsule colliders from the rig at attach (one per
  upperArm/lowerArm/hand per side, upperLeg/lowerLeg/foot per side, head, torso, hips), radii from measured rig
  proportions (bone length and the rendered part boxes), parented so they follow the NORMALIZED bones every frame
  (no copies of world matrices that lag a frame). Colliders are invisible, never rendered
  (`visible = false` is not enough for a Raycaster: raycast them explicitly, or keep them out of the scene graph and
  transform rays into bone space — child's choice, documented).
- One `THREE.Raycaster` from the camera through the press point; the NEAREST capsule hit wins. Map collider → the
  existing part ids (`hand_l`, `arm_l` = lowerArm OR upperArm, `foot_l`, `head`, `torso`, `hips`, …; upper leg maps
  to `hips` as today's boxes do — check `computeParts()` and keep the same ids). No hit → `hitTest(parts, x, y)`.
- Only presses are raycast (pointerdown, plus the deferred hold-start) — never per pointermove.
- On a grab start the page passes the anchor (`hit point` in the hit bone's local frame) to `pose.setTarget`.
- The desktop seam is UNCHANGED: `/control/bbox` `parts` rects, the click-through input mask and window-drag
  arbitration still use the 2D boxes. Raycast only refines which part the PAGE thinks was pressed.
- Expose `window.rikoPick(x, y)` → `{part, via: 'ray'|'rect'|null, bone, local, dist}` for QA.

## Acceptance (per child brief; reviewer re-runs)

- Rigs: `character_files/sample_avatar.vrm` (VRM 1.0) and the owner's two persona VRMs (VRM 0.x / PMX-converted,
  fetched into `$TMPDIR`, never into the repo).
- Live config for captures: `--desktop --headroom 160`, scale 1.0 and 1.11 (owner's saved per-persona scale),
  window 420x680, front camera plus an orbit-90 side pass.
- CCD arm grab gates (per frame, every rig): hand (or anchor) displacement from rest ≥ 60 % of the RAW cursor's
  distance from rest; anchor within 2 cm of the raw target when reachable; elbow flex 0–145° and bend sign = front/
  inside (forward from landmarks, an INDEPENDENT measurement, not the solver's own frame); upper-arm twist within the
  cap over zig-zag and circular mouse paths; frame-to-frame roll change ≤ 1.5° at 60 fps; no NaN; exact rest after
  release; a target at 110 % of arm length ends ≥ 3 cm closer to the target with the shoulder link than without.
- `?ik=analytic`: all existing grab tests pass unchanged.
- Picking gates: a press on the rendered forearm pixels picks `arm_*` via `ray` with an anchor on the lowerArm; a
  press on the hand picks `hand_*`; a press on empty space between her arm and torso where the 2D boxes overlap
  picks nothing or the box fallback (documented which); speech-bubble-covered presses still reach touch.
- Perf: a CCD arm solve ≤ 0.3 ms and a pick ≤ 1 ms in the node bench on the largest owner rig's bone set.

## Ownership (round IK1)

| Files | Owner |
|---|---|
| `client/js/ik_ccd.js` (new), `client/js/ik.js`, `client/js/pose.js`, `client/js/ik_ccd*.test.js`, `client/js/pose*.test.js`, `client/vendor/three/addons/animation/CCDIKSolver.js` (new), `client/vendor/README.md`, `tests/test_client_vendor.py` | **IK1-A** |
| `client/js/pick.js` (new), `client/js/pick*.test.js`, `client/js/touch.js`, `client/js/touch.test.js`, `client/index.html`, `client/tools/capture_frames.py` | **IK1-B** |
| this doc, `docs/BACKLOG.md`, `docs/TOUCH.md` status lines | reviewer |

IK1-A does NOT edit `client/index.html`: it exposes `pose.setSolver()` and the `opts.anchor` argument; IK1-B wires
`?ik=` (`pose.setSolver?.(...)` behind a `typeof` guard) and the anchor. IK1-A drives its arm captures through the
existing `grab` scenario and `--touch` steps; if it needs a capture flag, it reports the exact line for IK1-B /
the reviewer instead of editing `capture_frames.py`.

## As built (IK1 merged)

- **Hybrid arm solver** (`client/js/ik_ccd.js`, `pose.js`): every CCD frame starts from the
  analytic anatomical solution (`_grabArmSeed`), written onto the private proxy chain; the vendored
  `CCDIKSolver` runs 8 fixed iterations only as refinement (hold-point residual, shoulder link past
  0.97 x reach). Elbow is a hinge about the seed's own bend axis, upper arm limited to +-15 deg swing
  around the seed. Stateless: no frame-to-frame memory. Pure CCD from the base pose was tried and
  dropped: CCD has no elbow-side preference and needed growing rescue heuristics.
- **Hold points**: forearm and hand presses anchor the grab on the ray-hit point; `pose.grabReach(id)`
  shortens the cursor clamp radius for forearm anchors. **Upper-arm anchors are ignored** (a press on
  the upper arm grabs the hand as before): a hold point a few cm from the shoulder gives no usable
  aiming direction.
- **`?ik=analytic`**: no anchors, `grabReach = l1 + l2`; captures match the pre-round code
  (same elbow position and hand-to-cursor distance at the same frame).
- **Picking** (`client/js/pick.js`): analytic ray-capsule tests on normalized bones; torso capsule
  spine -> chest/upperChest/neck; lower leg maps to `foot_*`, upper leg to `hips`. Fixed on the way: the
  2D torso rect in `computeParts()` was NaN on every rig.
- **Tests**: `ik_ccd.test.js`, `pose_grab_ccd.test.js` (CCD vs analytic side by side: wrist error
  <= analytic + 1 mm, roll step <= analytic + 1.5 deg, elbow-side, anchors <= 2 cm, determinism),
  `pick.test.js`; `pose_grab_anat.test.js` unchanged.
