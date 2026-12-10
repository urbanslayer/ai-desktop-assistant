// HYBRID arm IK (docs/IK_CCD.md, round IK1-A): the ANALYTIC anatomical
// solution (pose._grabArmSeed: elbow pole, twist-locked, correct branch — a
// pure function of the frame's inputs) sets the arm every frame; three.js
// CCDIKSolver on the private proxy chain (SkinnedMesh + Skeleton, never in
// the scene, refreshed STATELESSLY from the three-vrm normalized bones) only
// REFINES: (a) residual effector error from anchor off-axis offsets and
// joint-limit clamps, (b) the shoulder link when |target - shoulder| >
// 0.97 x reach. Solved local quats copy back blended by the grab weight
// before vrm.update(dt). No frame-to-frame state, no branch flips, no
// rescues, no sweeps. The elbow is a CCD hinge whose positive rotation is
// flexion about the analytic pose's hinge axis (cross(upperDir, lowerDir);
// the anatomical pole when straight); the upper arm gets rotationMin/Max
// +-swingCapDeg around the analytic pose so CCD cannot leave the branch;
// when the analytic effector is within seedSkipM the solver is skipped.
import { CCDIKSolver } from 'three/addons/animation/CCDIKSolver.js';
import { clampRelEuler } from './keyframes.js';
import { anatomicalPole } from './ik.js';

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const smooth01 = (x) => { const t = clamp(x, 0, 1); return t * t * (3 - 2 * t); };

export const CCD_DEFAULTS = {
  iterations: 8,          // fixed refinement iterations (perf gate <= 0.3 ms)
  flexMaxDeg: 145,        // elbow fold cap (docs/TOUCH.md)
  twistCapDeg: 25,        // absolute upper-arm roll vs the frame's base pose
  swingCapDeg: 15,        // upper-arm rotationMin/Max around the analytic pose
  shoulderEngage: 0.97,   // |target - shoulder| > 0.97 x reach engages the link
  shoulderRamp: 0.25,     // smooth ramp width (fractions of reach)
  shoulderElevDeg: 20,
  shoulderProtDeg: 15,
  seedSkipM: 0.001,       // analytic effector error below which CCD is skipped
};

const qAxisAngle = (T, axis, ang) =>
  new T.Quaternion().setFromAxisAngle(axis.clone().normalize(), ang);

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
    const iOf = (b) => this.bones.indexOf(b);
    this._ik = {
      target: iOf(this.targ), effector: iOf(this.eff),
      links: [this.hand, this.lower, this.upper, ...this.mid].map((b) => ({ index: iOf(b) })),
      iteration: this.cfg.iterations,
    };
    this.skeleton = new T.Skeleton(this.bones);
    this.mesh.bind(this.skeleton);
    this.solver = new CCDIKSolver(this.mesh, [this._ik]);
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
    const put = (node, pb) => {
      if (!node || !pb) return;
      pb.position.copy(node.position);
      pb.quaternion.copy(node.quaternion);
    };
    put(chain.mid, this.mid[0]);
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

  /** Attach the effector to the proxy bone CARRYING the grab anchor, at the
   *  anchor's local offset (wrist anchor = hand origin); rebuilds the solver
   *  links from the effector's parent up to the root when it reparents. */
  setEffector(which, localArr) {
    const pb = which === 'upper' ? this.upper : which === 'lower' ? this.lower : this.hand;
    if (this.eff.parent !== pb) {
      pb.add(this.eff);
      const links = [];
      let b = this.eff.parent;
      while (b && b !== this.mesh && b !== this.root && b !== this.targ) {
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
    this.eff.position.set(localArr[0], localArr[1], localArr[2]);
    this.mesh.updateMatrixWorld(true);
  }

  /** World hinge axis: the seed's analytic hinge, else cross(upper,lower),
   *  else the anatomical pole (straight arm). */
  _hingeWorld(opts, seed) {
    const T = this.T;
    if (seed && seed.hinge) return new T.Vector3().fromArray(seed.hinge).normalize();
    this.upper.getWorldPosition(this._v);
    this.lower.getWorldPosition(this._v2);
    const u = this._v3.copy(this._v2).sub(this._v).normalize();
    this.lower.getWorldQuaternion(this._q);
    const dl = this._v4.set(0, -1, 0).applyQuaternion(this._q);
    const a = new T.Vector3().crossVectors(u, dl);
    if (a.length() < 1e-3) {
      const p = anatomicalPole([this._v2.x - this._v.x, this._v2.y - this._v.y,
                                this._v2.z - this._v.z], opts.fwd, opts.up, 'elbow');
      return new T.Vector3().fromArray(p).normalize();
    }
    return a.normalize();
  }

  /** Write the analytic seed onto the proxy chain (world quats -> locals). */
  _writeSeed(seed, parentW) {
    const T = this.T;
    let pw = parentW;
    if (this.mid.length) {
      pw = pw.clone().multiply(this.mid[0].quaternion);
    }
    const put = (pb, w) => {
      pb.quaternion.copy(pw.clone().invert().multiply(w));
      pb.updateMatrixWorld(true);
      return w;
    };
    pw = put(this.upper, seed.upper);
    put(this.lower, seed.lower);
    if (seed.hand) put(this.hand, seed.hand);
    this.mesh.updateMatrixWorld(true);
  }

  /** Solve one frame. Returns metrics or null when the chain is degenerate.
   *  opts: { chain: {mid?, upper, lower, hand}, parentWorld, targetWorld,
   *          effWhich, effLocal, fwd, up, right, baseQuats, restQuats,
   *          limits, boxes?, ew, shoulderJoint, armLen,
   *          seed?: { upper, lower, hand?, hinge } analytic world quats } */
  solve(opts) {
    const T = this.T;
    const cfg = this.cfg;
    const { chain, parentWorld, targetWorld, effWhich, effLocal, fwd, up, right,
            baseQuats, restQuats, limits, ew, shoulderJoint, armLen, seed,
            seedOnly } = opts;
    if (!chain || !chain.upper || !chain.lower) return null;
    this.copyIn(parentWorld, chain);
    this.setEffector(effWhich, effLocal);
    this.place(targetWorld);
    if (seed) this._writeSeed(seed, new T.Quaternion().setFromRotationMatrix(parentWorld));
    // refinement gate: skip CCD when the analytic pose already holds the
    // effector on target and the shoulder link is idle.
    const effB = effWhich === 'upper' ? this.upper : effWhich === 'lower' ? this.lower : this.hand;
    const effW = effB.localToWorld(new T.Vector3().fromArray(effLocal || [0, 0, 0]));
    const err = Math.hypot(effW.x - targetWorld[0], effW.y - targetWorld[1],
                           effW.z - targetWorld[2]);
    const shoulderOn = !!(this.mid.length && shoulderJoint && armLen > 0 &&
      Math.hypot(targetWorld[0] - shoulderJoint[0], targetWorld[1] - shoulderJoint[1],
                 targetWorld[2] - shoulderJoint[2]) > cfg.shoulderEngage * armLen);
    let iters = 0;
    // seedOnly (fix2 D3): the hang holds the analytic seed exactly — no CCD
    // refine, so the elbow-fold ratchet that fights hangStraightenElbow never
    // starts. The seed write above + constrain + copyOut still run.
    if ((err > cfg.seedSkipM || shoulderOn) && !seedOnly) {
      const hingeW = this._hingeWorld(opts, seed);
      const lowerIdx = this.bones.indexOf(this.lower);
      const limLink = this._ik.links.find((l) => l.index === lowerIdx) || this._ik.links[0];
      this.lower.getWorldQuaternion(this._q2);
      limLink.limitation = hingeW.clone().applyQuaternion(this._q2.invert());
      // upper-arm swing box around the analytic pose: CCD cannot leave the
      // anatomical branch (rotationMin/Max are per-component euler clamps).
      const upLink = this._ik.links.find((l) => l.index === this.bones.indexOf(this.upper));
      if (upLink) {
        const c = cfg.swingCapDeg * Math.PI / 180;
        const e = this.upper.rotation;
        upLink.rotationMin = new T.Vector3(e.x - c, e.y - c, e.z - c);
        upLink.rotationMax = new T.Vector3(e.x + c, e.y + c, e.z + c);
      }
      this.solver.update(cfg.iterations);
      this.mesh.updateMatrixWorld(true);
      iters = cfg.iterations;
    }
    const st = this._constrain(opts, this._hingeWorld(opts, seed));
    this._writeLocals(st);
    this.copyOut(chain, restQuats, limits, ew, opts.boxes);
    if (chain.upper) chain.upper.updateMatrixWorld(true);
    this.hand.getWorldPosition(this._v3);
    return { elbowFlexDeg: st.metrics.elbowFlexDeg, twistDeg: st.metrics.twistDeg,
             shoulderDeg: st.metrics.shoulderDeg, iterations: iters,
             handWorld: this._v3.toArray() };
  }

  /** Constrained world quats + metrics: flex 0..145 about the hinge, absolute
   *  twist cap vs the frame's base pose, shoulder-link ramp clamp. */
  _constrain(opts, hingeW) {
    const T = this.T;
    const cfg = this.cfg;
    const { chain, parentWorld, fwd, up, right, baseQuats, shoulderJoint, armLen,
            targetWorld, seed } = opts;
    const upperW = this.upper.getWorldQuaternion(new T.Quaternion());
    const lowerW = this.lower.getWorldQuaternion(new T.Quaternion());
    const handW = this.hand.getWorldQuaternion(new T.Quaternion());
    const shoulderJ = this.upper.getWorldPosition(new T.Vector3());
    const elbow = this.lower.getWorldPosition(new T.Vector3());
    const wrist = this.hand.getWorldPosition(new T.Vector3());
    const u = elbow.clone().sub(shoulderJ).normalize();
    const d = wrist.clone().sub(elbow).normalize();
    const a = hingeW.clone();
    const flex = Math.atan2(new T.Vector3().crossVectors(u, d).dot(a), u.dot(d));
    const flexC = clamp(flex, 0, cfg.flexMaxDeg * Math.PI / 180);
    const lowerWc = new T.Quaternion().setFromAxisAngle(a, flexC - flex).multiply(lowerW);
    const parentWQ = new T.Quaternion().setFromRotationMatrix(parentWorld);
    const baseUW = parentWQ.clone().multiply(baseQuats.upper);
    const rel = baseUW.clone().invert().multiply(upperW);
    // swing-twist decomposition of the upper arm vs the frame's base pose;
    // the twist cap is ABSOLUTE per frame (no temporal state) around the
    // frame's analytic pose — the seed's own twist is the frame's branch, so
    // capping vs the base alone would clip the seed itself (the mirrored rig
    // seeds at +-90 deg twist vs base). No seed -> cap vs the base pose.
    const axOf = (q) => {
      // short-arc branch: q and -q (the same rotation — Matrix4.decompose
      // picks either sign) must give the SAME angle/axis, or the twist
      // reference and the measured twist land on different branches.
      const w = clamp(Math.abs(q.w), -1, 1);
      const ang = 2 * Math.acos(w);
      const s = Math.sqrt(Math.max(1e-12, 1 - w * w));
      const sg = q.w < 0 ? -1 : 1;
      return { ang, ax: new T.Vector3(sg * q.x / s, sg * q.y / s, sg * q.z / s) };
    };
    const dR = axOf(rel);
    let twist = dR.ang * dR.ax.dot(u);
    let twistRef = 0;
    if (seed && seed.upper) {
      const dS = axOf(baseUW.clone().invert().multiply(seed.upper));
      twistRef = dS.ang * dS.ax.dot(u);
      if (Math.abs(twist - twistRef) > Math.PI) {
        twist += twist < twistRef ? 2 * Math.PI : -2 * Math.PI;
      }
    }
    const capR = cfg.twistCapDeg * Math.PI / 180;
    const twistC = clamp(twist, twistRef - capR, twistRef + capR);
    const relC = qAxisAngle(T, u, twistC).multiply(qAxisAngle(T, u, twist).invert()).multiply(rel);
    const upperWc = baseUW.clone().multiply(relC);
    let shoulderDeg = 0;
    let midWc = null;
    if (this.mid.length && shoulderJoint && armLen > 0) {
      const midW = this.mid[0].getWorldQuaternion(new T.Quaternion());
      const baseMW = parentWQ.clone().multiply(baseQuats.mid || baseQuats.upper);
      const dist = Math.hypot(targetWorld[0] - shoulderJoint[0],
                              targetWorld[1] - shoulderJoint[1],
                              targetWorld[2] - shoulderJoint[2]);
      const ramp = smooth01((dist / armLen - cfg.shoulderEngage) / cfg.shoulderRamp);
      const relM = baseMW.clone().invert().multiply(midW);
      const dM = axOf(relM);
      const angM = dM.ang;
      const axM = dM.ax;
      const rv = new T.Vector3(right[0], right[1], right[2]);
      const uv = new T.Vector3(up[0], up[1], up[2]);
      const eC = clamp(angM * axM.dot(rv), -cfg.shoulderElevDeg * Math.PI / 180,
                       cfg.shoulderElevDeg * Math.PI / 180);
      const pC = clamp(angM * axM.dot(uv), -cfg.shoulderProtDeg * Math.PI / 180,
                       cfg.shoulderProtDeg * Math.PI / 180);
      const relMc = qAxisAngle(T, rv, eC).multiply(qAxisAngle(T, uv, pC))
        .multiply(qAxisAngle(T, axM, angM));
      midWc = baseMW.clone().slerp(baseMW.clone().multiply(relMc), ramp);
      shoulderDeg = +(angM * ramp * 180 / Math.PI).toFixed(2);
    }
    // lower and hand keep their world orientation: the flex clamp and the
    // twist cap rotate upper and lower only; the hand rides the forearm.
    const lowerWf = lowerW;
    const handWc = handW;
    return {
      upperWc, lowerWc, handWc, midWc,
      lowerWf, parentWQ,
      metrics: {
        elbowFlexDeg: +(flexC * 180 / Math.PI).toFixed(2),
        twistDeg: +((twistC - twistRef) * 180 / Math.PI).toFixed(2),
        shoulderDeg,
      },
    };
  }

  /** Push constrained world quats back into the proxy bones as locals. */
  _writeLocals(state) {
    const setW = (pb, parentW, w) => {
      pb.quaternion.copy(parentW.clone().invert().multiply(w));
    };
    let parentW = state.parentWQ;
    if (state.midWc) { setW(this.mid[0], parentW, state.midWc); parentW = state.midWc; }
    setW(this.upper, parentW, state.upperWc);
    setW(this.lower, state.upperWc, state.lowerWc);
    setW(this.hand, state.lowerWf, state.handWc);
  }

  /** Copy solved LOCAL quats onto the normalized bones, blended by ew and
   *  capped against rest by `limits`; the hand additionally gets the euler
   *  box clamp. ew=1 with an untouched proxy writes locals back identically
   *  (docs/IK_CCD.md round-trip gate). */
  copyOut(chain, restQuats, limits, ew, boxes) {
    const put = (node, pb, rest, lim, box) => {
      if (!node || !pb || !rest) return;
      const local = pb.quaternion.clone();
      const a2 = rest.angleTo(local);
      let capped = a2 > lim ? rest.clone().slerp(local, lim / a2) : local;
      if (box) {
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
}