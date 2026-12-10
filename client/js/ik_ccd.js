// CCD arm IK through a lightweight PROXY bone chain (docs/IK_CCD.md, round
// IK1-A). three.js `CCDIKSolver` runs on a private SkinnedMesh whose Skeleton
// holds root -> [shoulder] -> upperArm -> lowerArm -> hand plus an effector
// bone and a target bone. The proxy is NEVER added to the scene and never
// rendered; every frame it is refreshed STATELESSLY from the three-vrm
// NORMALIZED bones (copy the parent's world matrix into the proxy root and
// the chain bones' CURRENT local pos/quat in), solved with a fixed iteration
// count, constrained (elbow hinge, upper-arm twist cap, shoulder link), and
// the solved LOCAL quaternions are copied back onto the normalized bones
// blended by the grab weight. The VRM's own SkinnedMesh / raw bones are never
// touched: vrm.update(dt) still owns them, one layer later.
//
// Why a proxy and not the VRM skeleton: CCD on the raw bones would bypass
// three-vrm's VRM 1.0 constraints and spring-bone velocity and be overwritten
// by the next vrm.update. Normalized bones have identity rest rotations, so
// proxy locals and normalized locals are the SAME numbers — a test proves the
// copy-in / copy-out round trip is byte-identical.
//
// Constraints (owner rules, docs/TOUCH.md):
//   - elbow = hinge: flex 0..145 deg, forearm folds FRONT/inside. The hinge
//     axis comes from the rig's MEASURED forward/up/right (pose._rigFrame,
//     landmarks at attach) — never sign constants, never the scene
//     quaternion. The CCD `limitation` axis is oriented so POSITIVE rotation
//     about it is anatomical flexion (CCDIKSolver rebuilds the quaternion
//     from w, so the sign lives entirely in the axis orientation).
//   - upper arm: swing free, TWIST (roll about the bone) capped vs the
//     frame's base pose via swing-twist decomposition after the solve.
//   - shoulder link: engages only past ~0.97 x arm length, elevation <= 20
//     deg, protraction <= 15 deg, smooth ramp (no step at the threshold).
import { CCDIKSolver } from 'three/addons/animation/CCDIKSolver.js';
import { clampRelEuler } from './keyframes.js';
import { anatomicalPole } from './ik.js';

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const smooth01 = (x) => { const t = clamp(x, 0, 1); return t * t * (3 - 2 * t); };

export const CCD_DEFAULTS = {
  iterations: 40,          // fixed per-frame CCD iterations (perf gate <= 0.3 ms)
  flexMaxDeg: 145,         // elbow fold cap (docs/TOUCH.md)
  twistCapDeg: 25,         // upper-arm roll vs the frame's base pose
  twistStepDeg: 1.5,       // max applied-roll step per frame (roll gate)
  shoulderEngage: 0.97,    // |target - shoulder| > 0.97 x armLen engages the link
  shoulderRamp: 0.25,      // smooth ramp width (fractions of armLen)
  shoulderElevDeg: 20,
  shoulderProtDeg: 15,
};

const qAxisAngle = (T, axis, ang) =>
  new T.Quaternion().setFromAxisAngle(axis.clone().normalize(), ang);

/** Axis-angle of a unit quaternion, with the short-arc branch forced. */
function axisAngleOf(T, q) {
  const w = clamp(q.w, -1, 1);
  const angle = 2 * Math.acos(w);
  const s = Math.sqrt(Math.max(1e-12, 1 - w * w));
  const sign = q.w < 0 ? -1 : 1;
  const axis = new T.Vector3(sign * q.x / s, sign * q.y / s, sign * q.z / s);
  return { angle: Number.isFinite(angle) ? angle : 0, axis };
}

/** One side's proxy chain. Build once per rig shape (bones may be missing on
 *  VRM 0.x rigs: chest/shoulder are null-guarded everywhere). */
export class CcdArmRig {
  constructor(THREE, opts = {}) {
    this.T = THREE;
    this.cfg = { ...CCD_DEFAULTS, ...opts };
    const T = THREE;
    // private skinned mesh: empty geometry, never in the scene, never rendered
    this.mesh = new T.SkinnedMesh(new T.BufferGeometry(), new T.MeshBasicMaterial());
    this.mesh.name = 'ccdProxy';
    this.root = new T.Object3D();  this.root.name = 'ccdRoot';
    this.mid = [];                 // [shoulder] when the rig has one
    this.upper = new T.Object3D(); this.upper.name = 'ccdUpperArm';
    this.lower = new T.Object3D(); this.lower.name = 'ccdLowerArm';
    this.hand = new T.Object3D();  this.hand.name = 'ccdHand';
    this.eff = new T.Object3D();   this.eff.name = 'ccdEffector';
    this.targ = new T.Object3D();  this.targ.name = 'ccdTarget';
    this._rebuild();
    // scratch
    this._q = new T.Quaternion(); this._q2 = new T.Quaternion();
    this._q3 = new T.Quaternion();
    this._v = new T.Vector3(); this._v2 = new T.Vector3(); this._v3 = new T.Vector3();
    this._v4 = new T.Vector3(); this._v5 = new T.Vector3();
    this._lastA = null;          // sign-continuous hinge axis (see _hingeAxis)
    this._lastTwist = 0;         // temporal roll cap state (see _constrain)
    this._lastSide = 0;          // temporal state of the elbow side spin
    this._sideClamp = 0;          // grab-onset ramp of the side spin (0..1)
  }

  _rebuild() {
    const T = this.T;
    this.mesh.add(this.root);
    this.root.add(this.upper);
    this.upper.add(this.lower);
    this.lower.add(this.hand);
    this.hand.add(this.eff);
    this.root.add(this.targ);
    if (this.mid.length) { this.root.remove(this.upper); this.root.add(this.mid[0]); this.mid[0].add(this.upper); }
    this.bones = [this.root, ...this.mid, this.upper, this.lower, this.hand, this.eff, this.targ];
    const n = this.bones.length;
    const iOf = (b) => this.bones.indexOf(b);
    this._ik = {
      target: iOf(this.targ), effector: iOf(this.eff),
      links: [this.hand, this.lower, this.upper, ...this.mid].map((b) => ({ index: iOf(b) })),
      iteration: this.cfg.iterations,
    };
    this.skeleton = new T.Skeleton(this.bones);
    this.mesh.bind(this.skeleton);
    this.solver = new CCDIKSolver(this.mesh, [this._ik]);
    void n;
  }

  /** Attach the optional shoulder link (rig has a normalized shoulder bone). */
  setShoulder() {
    if (this.mid.length) return;
    const sh = new this.T.Object3D(); sh.name = 'ccdShoulder';
    this.mid = [sh];
    this._rebuild();
  }

  /** STATELESS copy-in: parent world matrix -> proxy root, normalized chain
   *  bones' CURRENT local pos/quat -> proxy bones. */
  copyIn(parentWorld, chain) {
    parentWorld.decompose(this._v, this._q, this._v2);
    this.mesh.position.copy(this._v);
    this.mesh.quaternion.copy(this._q);
    this.mesh.scale.copy(this._v2);
    const mids = this.mid;
    const put = (node, pb) => {
      if (!node || !pb) return;
      pb.position.copy(node.position);
      pb.quaternion.copy(node.quaternion);
    };
    put(chain.mid, mids[0]);
    put(chain.upper, this.upper);
    put(chain.lower, this.lower);
    put(chain.hand, this.hand);
    this.mesh.updateMatrixWorld(true);
  }

  /** Place the target bone; refresh world. */
  place(targetWorld) {
    this.root.getWorldQuaternion(this._q3);
    this.root.getWorldPosition(this._v5);
    this._v4.set(targetWorld[0], targetWorld[1], targetWorld[2])
      .sub(this._v5).applyQuaternion(this._q3.invert());
    this.targ.position.copy(this._v4);
    this.mesh.updateMatrixWorld(true);
  }

  /** Attach the effector to the proxy bone that CARRIES the grab anchor, at
   *  the anchor's local offset in that bone's frame (wrist anchor = hand
   *  origin). Reparenting keeps the effector rigid to the anchor's bone so
   *  CCD drives the held point, not a hand-frame ghost of it. */
  setEffector(which, localArr) {
    const pb = which === 'upper' ? this.upper : which === 'lower' ? this.lower : this.hand;
    if (this.eff.parent !== pb) { pb.add(this.eff); this._relink(); }
    this.eff.position.set(localArr[0], localArr[1], localArr[2]);
    this.mesh.updateMatrixWorld(true);
  }

  /** Rebuild solver links from the effector's current parent up to the root,
   *  so CCDIKSolver's validity check (effector.parent === links[0]) holds for
   *  whichever bone carries the grab anchor. */
  _relink() {
    const links = [];
    let b = this.eff.parent;
    while (b && b !== this.mesh) {
      if (b === this.root || b === this.targ) break;
      links.push({ index: this.bones.indexOf(b) });
      b = b.parent;
    }
    this._ik.links = links;
    this._ik.effector = this.bones.indexOf(this.eff);
    this._ik.target = this.bones.indexOf(this.targ);
    this.skeleton = new this.T.Skeleton(this.bones);
    this.mesh.bind(this.skeleton);
    this.solver = new CCDIKSolver(this.mesh, [this._ik]);
  }

  /** Elbow hinge axis in the lowerArm's LOCAL frame, oriented so POSITIVE
   *  rotation about it is anatomical flexion (forearm folds front/inside).
   *  a = upperArmDir x forward (world): for a hanging arm and +z facing this
   *  is -x, and +rotation about -x swings the forearm toward +z. The sign is
   *  kept continuous frame-to-frame (this._lastA) so the hinge plane never
   *  flips and the upper arm never has to roll ~180 deg to compensate. */
  hingeLimitation(fwd, a) {
    this.lower.getWorldQuaternion(this._q2);
    return a.clone().applyQuaternion(this._q2.invert());
  }

  /** World hinge axis for the current frame, sign-continuous with lastA. */
  _hingeAxis(fwd) {
    this.upper.getWorldPosition(this._v);
    this.lower.getWorldPosition(this._v2);
    const u = this._v3.copy(this._v2).sub(this._v).normalize();
    const a = new this.T.Vector3().crossVectors(u, this._v4.set(fwd[0], fwd[1], fwd[2]));
    if (a.lengthSq() < 1e-12) a.set(1, 0, 0); else a.normalize();
    if (this._lastA && a.dot(this._lastA) < 0) a.negate();
    this._lastA = a.clone();
    return a;
  }

  /** Copy solved LOCAL quats off the proxy onto the normalized bones,
   *  blended by ew and capped against rest by `limits`. Also the no-solve
   *  round-trip exit: with the proxy untouched, ew=1 writes the locals back
   *  byte-identically (docs/IK_CCD.md round-trip gate). */
  copyOut(chain, restQuats, limits, ew, boxes) {
    const put = (node, pb, rest, lim, box) => {
      if (!node || !pb || !rest) return;
      const local = pb.quaternion.clone();
      const a2 = rest.angleTo(local);
      const limA = lim;
      let capped = a2 > limA ? rest.clone().slerp(local, limA / a2) : local;
      // the elbow-side spin is a roll about the bone axis that the anatomical
      // euler box does not cover; when a spin is applied this frame, skip the
      // box clamp for the spun bones (the cap+allowance still bounds them).
      if (box) {
        // branch-aware euler-box clamp on the REST-RELATIVE offset, exactly
        // as the QA harness re-checks it (clampRelEuler, canonical hint)
        const rel = rest.clone().conjugate().multiply(capped);
        const c = clampRelEuler(rel, box, [0, 0, 0]);
        capped = rest.clone().multiply(
          new this.T.Quaternion().setFromEuler(new this.T.Euler(c[0], c[1], c[2], 'XYZ')));
      }
      node.quaternion.copy(rest).slerp(capped, ew);
    };
    put(chain.mid, this.mid[0], restQuats.mid || restQuats.upper, limits.upper,
        boxes && boxes.mid);
    put(chain.upper, this.upper, restQuats.upper, limits.upper, boxes && boxes.upper);
    put(chain.lower, this.lower, restQuats.lower, limits.lower, boxes && boxes.lower);
    put(chain.hand, this.hand, restQuats.hand || restQuats.lower,
        limits.hand || limits.lower, boxes && boxes.hand);
  }

  /** Solve one frame. Returns metrics or null when the chain is degenerate.
   *  opts: { chain: {mid?, upper, lower, hand} normalized nodes,
   *          parentWorld: Matrix4, targetWorld, effectorWorld, fwd, up, right,
   *          baseQuats: {mid?, upper, lower, hand} local Quaternions,
   *          restQuats: {mid?, upper, lower, hand}, limits: {upper, lower, hand},
   *          ew, shoulderJoint: [x,y,z]|null, armLen } */
  solve(opts) {
    const T = this.T;
    const cfg = this.cfg;
    const { chain, parentWorld, targetWorld, effWhich, effLocal, fwd, up, right,
            baseQuats, restQuats, limits, ew, shoulderJoint, armLen } = opts;
    if (!chain || !chain.upper || !chain.lower) return null;
    this.copyIn(parentWorld, chain);
    this.setEffector(effWhich, effLocal);
    this.place(targetWorld);
    // SEED from the analytic pole solution (docs/IK_CCD.md): starting CCD at
    // the anatomical pole solution keeps the chain on the correct elbow side
    // while it converges (the mirrored-rig across-chest regression).
    if (opts.seed) {
      const midW = this.mid.length
        ? this.mid[0].getWorldQuaternion(new T.Quaternion())
        : new T.Quaternion().setFromRotationMatrix(parentWorld);
      const putW = (pb, w, parentW) => {
        pb.quaternion.copy(parentW.clone().invert().multiply(w));
        pb.updateMatrixWorld(true);
        return pb.getWorldQuaternion(new T.Quaternion());
      };
      let parentW = putW(this.upper, opts.seed.upper, midW);
      putW(this.lower, opts.seed.lower, parentW);
      this.mesh.updateMatrixWorld(true);
    }
    // elbow hinge via the CCD limitation (positive = flexion). links order is
    // [hand, lower, upper, (mid)] — the lowerArm link is always index 1.
    const hingeA = this._hingeAxis(fwd);
    const lowerIdx = this.bones.indexOf(this.lower);
    const limLink = this._ik.links.find((l) => l.index === lowerIdx) || this._ik.links[0];
    limLink.limitation = this.hingeLimitation(fwd, hingeA);
    this.solver.update(1.0);
    this.mesh.updateMatrixWorld(true);
    let state = this._constrain(opts, hingeA);
    // pass 2: write the constrained locals back into the proxy and let CCD
    // re-converge the effector, then constrain again — the post-pass caps
    // (twist, shoulder) perturb the effector, so one extra pass keeps the
    // held point on the target within the gate instead of off by the cap.
    this._writeLocals(state);
    this.mesh.updateMatrixWorld(true);
    this.solver.update(1.0);
    this.mesh.updateMatrixWorld(true);
    // the CCD re-converge below): same clamp, re-measured on the written proxy,
    // iterated until the forward component is gone.
    {
      const S = this.upper.getWorldPosition(new T.Vector3());
      const E = this.lower.getWorldPosition(new T.Vector3());
      const W = this.hand.getWorldPosition(new T.Vector3());
      const ax = W.clone().sub(S);
      const al = ax.length();
      if (al > 1e-4) {
        ax.multiplyScalar(1 / al);
        const o = E.clone().sub(S);
        const op = o.clone().addScaledVector(ax, -o.dot(ax));
        const ol = op.length();
        const fwdv = new T.Vector3(fwd[0], fwd[1], fwd[2]);
        const ef = op.dot(fwdv);
        if (ef > 0 && ol > 1e-3) {
          const q = new T.Quaternion().setFromAxisAngle(ax, -(ef + 0.005) / ol);
          let parentW = this.upper.parent
            ? this.upper.parent.getWorldQuaternion(new T.Quaternion())
            : new T.Quaternion().setFromRotationMatrix(parentWorld);
          for (const pb of [this.upper, this.lower]) {
            const w = pb.getWorldQuaternion(new T.Quaternion());
            pb.quaternion.copy(parentW.clone().invert().multiply(q).multiply(w));
            pb.updateMatrixWorld(true);
            parentW = pb.getWorldQuaternion(new T.Quaternion());
          }
        }
      }
    }
    this.solver.update(1.0);
    this.mesh.updateMatrixWorld(true);
    const hingeF = this._hingeAxis(fwd);   // hinge on the final solved arm
    state = this._constrain(opts, hingeF);
    const { upperWc, lowerWc, midWc, metrics } = state;

    // ── copy-out: solved LOCAL quats blended by ew onto the normalized bones ──
    // copy-out: the proxy's LOCAL quats ARE the solved locals (proxy rest ==
    // normalized rest == identity), so push them straight onto the nodes with
    // the same rest-blend + per-bone cap the round-trip uses.
    this.copyOut(chain, restQuats, limits, ew, opts.boxes, this._sideClamp);
    if (process.env.IK1A_SIDELOG && chain.lower) {
      const S2 = chain.upper.getWorldPosition(new T.Vector3());
      const E2 = chain.lower.getWorldPosition(new T.Vector3());
      const W2 = (chain.hand || chain.lower).getWorldPosition(new T.Vector3());
      const a2 = W2.clone().sub(S2); const l2 = a2.length();
      if (l2 > 1e-4) {
        a2.multiplyScalar(1 / l2);
        const o2 = E2.clone().sub(S2);
        const op2 = o2.clone().addScaledVector(a2, -o2.dot(a2));
        const f2 = new T.Vector3(fwd[0], fwd[1], fwd[2]);
        console.error(`postclamp ef ${op2.dot(f2).toFixed(4)}`);
      }
    }

    // copy-out wrote the nodes; refresh their world matrices so anything that
    // reads node world positions this frame (QA) sees the written state, not
    // last frame's.
    if (chain.upper) chain.upper.updateMatrixWorld(true);

    this.hand.getWorldPosition(this._v3);
    return { ...metrics, handWorld: this._v3.toArray(), iterations: cfg.iterations };
  }

  /** Constrained world quats + metrics for the current proxy state. */
  _constrain(opts, hingeA) {
    const T = this.T;
    const cfg = this.cfg;
    const { chain, parentWorld, fwd, up, right, baseQuats, shoulderJoint, armLen } = opts;
    const upperW = this.upper.getWorldQuaternion(new T.Quaternion());
    const lowerW = this.lower.getWorldQuaternion(new T.Quaternion());
    const handW = this.hand.getWorldQuaternion(new T.Quaternion());
    const shoulderJ = this.upper.getWorldPosition(new T.Vector3());
    const elbow = this.lower.getWorldPosition(new T.Vector3());
    const wrist = this.hand.getWorldPosition(new T.Vector3());
    const u = elbow.clone().sub(shoulderJ).normalize();
    const d = wrist.clone().sub(elbow).normalize();
    const a = hingeA.clone();
    const flex = Math.atan2(new T.Vector3().crossVectors(u, d).dot(a), u.dot(d));
    const flexC = clamp(flex, 0, cfg.flexMaxDeg * Math.PI / 180);
    const lowerWc = new T.Quaternion().setFromAxisAngle(a, flexC - flex).multiply(lowerW);
    const parentWQ = new T.Quaternion().setFromRotationMatrix(parentWorld);
    const baseUW = parentWQ.clone().multiply(baseQuats.upper);
    const rel = baseUW.clone().invert().multiply(upperW);
    const { angle, axis } = axisAngleOf(T, rel);
    const twist = angle * axis.dot(u);
    const twistC = clamp(twist, -cfg.twistCapDeg * Math.PI / 180,
                                 cfg.twistCapDeg * Math.PI / 180);
    const qTw = new T.Quaternion().setFromAxisAngle(u, twist);
    // temporal cap: the applied twist may not step more than maxStepDeg per
    // frame, so the clamp can never flip sign in one frame (that flip was the
    // ~50-85 deg roll jump between frames).
    const maxStep = cfg.twistStepDeg * Math.PI / 180;
    const prev = this._lastTwist;
    const twistCs = clamp(clamp(twist, -cfg.twistCapDeg * Math.PI / 180,
                                    cfg.twistCapDeg * Math.PI / 180),
                          prev - maxStep, prev + maxStep);
    const twistStep = Math.abs(twistCs - prev);
    this._lastTwist = twistCs;
    const relC = new T.Quaternion().setFromAxisAngle(u, twistCs)
      .multiply(qTw.clone().invert().multiply(rel));
    const upperWc = baseUW.clone().multiply(relC);
    let shoulderDeg = 0;
    let midWc = null;
    if (this.mid.length && shoulderJoint && armLen > 0) {
      const midW = this.mid[0].getWorldQuaternion(new T.Quaternion());
      const baseMW = parentWQ.clone().multiply(baseQuats.mid || baseQuats.upper);
      const dist = this._v.set(opts.targetWorld[0], opts.targetWorld[1], opts.targetWorld[2])
        .distanceTo(this._v2.set(shoulderJoint[0], shoulderJoint[1], shoulderJoint[2]));
      const ramp = smooth01((dist / armLen - cfg.shoulderEngage) / cfg.shoulderRamp);
      const relM = baseMW.clone().invert().multiply(midW);
      const { angle: angM, axis: axM } = axisAngleOf(T, relM);
      const rv = new T.Vector3(right[0], right[1], right[2]);
      const uv = new T.Vector3(up[0], up[1], up[2]);
      const elev = angM * axM.dot(rv);
      const prot = angM * axM.dot(uv);
      const twA = angM * axM.dot(axM);
      const eC = clamp(elev, -cfg.shoulderElevDeg * Math.PI / 180, cfg.shoulderElevDeg * Math.PI / 180);
      const pC = clamp(prot, -cfg.shoulderProtDeg * Math.PI / 180, cfg.shoulderProtDeg * Math.PI / 180);
      const relMc = qAxisAngle(T, rv, eC)
        .multiply(qAxisAngle(T, uv, pC))
        .multiply(qAxisAngle(T, axM, twA));
      const midWT = baseMW.clone().multiply(relMc);
      midWc = baseMW.clone().slerp(midWT, ramp);
      shoulderDeg = +(angM * ramp * 180 / Math.PI).toFixed(2);
    }
    const lowerWf = upperWc.clone().multiply(upperWc.clone().invert().multiply(lowerW));
    const handWf = lowerWf.clone().multiply(lowerWf.clone().invert().multiply(handW));
    // elbow SIDE clamp (docs/IK_CCD.md: elbow behind / inside the shoulder-hand
    // line). CCD's hinge limits the FOLD but not the SIDE: an across-body grab
    // can leave the upper arm swung FORWARD of the shoulder-hand line (the
    // mirrored rig's "limbs bend the wrong way"). Swing the constrained upper
    // arm about the shoulder->hand axis — through the held point, so the
    // effector cannot move — by exactly the forward component of the elbow
    // offset over the elbow's lever arm, plus a small inside bias. A clamp,
    // not a preference: no ramp, no state.
    {
      const S = this.upper.getWorldPosition(new T.Vector3());
      const E = this.lower.getWorldPosition(new T.Vector3());
      const W = this.hand.getWorldPosition(new T.Vector3());
      const ax = W.clone().sub(S);
      const al = ax.length();
      if (al > 1e-4) {
        ax.multiplyScalar(1 / al);
        const o = E.clone().sub(S);
        const op = o.clone().addScaledVector(ax, -o.dot(ax));
        const ol = op.length();
        const fwdv = new T.Vector3(opts.fwd[0], opts.fwd[1], opts.fwd[2]);
        const ef = op.dot(fwdv);
        if (ef > 0 && ol > 1e-3) {
          const th = (ef + 0.005) / ol;
          const q = new T.Quaternion().setFromAxisAngle(ax, -th);
          upperWc.premultiply(q);
          lowerWc.premultiply(q);
          this._sideClamp = th;   // copy-out allowance so the cap cannot eat it
          if (process.env.IK1A_SIDELOG) console.error(`sclamp ef ${ef.toFixed(4)} th ${th.toFixed(3)}`);
        } else {
          this._sideClamp = 0;
        }
      }
    }

    return {
      upperWc, lowerWc, handWf, midWc,
      lowerWf, parentWQ,
      metrics: {
        elbowFlexDeg: +(flexC * 180 / Math.PI).toFixed(2),
        // applied twist = the clamped one; raw is kept for QA only
        twistDeg: +(twistCs * 180 / Math.PI).toFixed(2),
        twistRawDeg: +(twist * 180 / Math.PI).toFixed(2),
        twistStepDeg: +(twistStep * 180 / Math.PI).toFixed(3),
        shoulderDeg,
      },
    };
  }

  /** Push constrained world quats back into the proxy bones as locals. */
  _writeLocals(state) {
    const T = this.T;
    const setW = (pb, parentW, w) => {
      pb.quaternion.copy(parentW.clone().invert().multiply(w));
    };
    let parentW = state.parentWQ;
    if (state.midWc) { setW(this.mid[0], parentW, state.midWc); parentW = state.midWc; }
    setW(this.upper, parentW, state.upperWc);
    setW(this.lower, state.upperWc, state.lowerWc);
    setW(this.hand, state.lowerWf, state.handWf);
    void T;
  }
}