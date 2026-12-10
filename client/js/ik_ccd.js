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
  seedCapDeg: 45,          // max rotation of the upper arm AWAY FROM THE SEED
                           // per solve (absolute, vs the seed — not temporal)
  shoulderEngage: 0.97,    // |target - shoulder| > 0.97 x armLen engages the link
  shoulderRamp: 0.25,      // smooth ramp width (fractions of armLen)
  shoulderElevDeg: 20,
  shoulderProtDeg: 15,
};

const qAxisAngle = (T, axis, ang) =>
  new T.Quaternion().setFromAxisAngle(axis.clone().normalize(), ang);

const effB0 = (effWhich, rig, effLocal) => {
  const b = effWhich === 'upper' ? rig.upper : effWhich === 'lower' ? rig.lower : rig.hand;
  return b.localToWorld(new rig.T.Vector3().fromArray(effLocal || [0, 0, 0]))
    .toArray().map((v) => v.toFixed(2));
};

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
   *  is -x, and +rotation about -x swings the forearm toward +z. STATELESS:
   *  the axis is recomputed from the current frame's arm every call (the
   *  per-frame analytic seed keeps upperDir on the anatomical side, so the
   *  sign never needs frame-to-frame continuity state). */
  hingeLimitation(fwd, a) {
    this.lower.getWorldQuaternion(this._q2);
    return a.clone().applyQuaternion(this._q2.invert());
  }

  /** World hinge axis for the current frame. Degenerate case (upper arm
   *  parallel to forward, |cross| < 1e-3): fall back to the SEED's hinge
   *  plane — cross of the seed's upper/lower bone directions — so the hinge
   *  stays defined without any temporal state. */
  _hingeAxis(fwd, seed) {
    this.upper.getWorldPosition(this._v);
    this.lower.getWorldPosition(this._v2);
    const u = this._v3.copy(this._v2).sub(this._v).normalize();
    const a = new this.T.Vector3().crossVectors(u, this._v4.set(fwd[0], fwd[1], fwd[2]));
    let seedA = null;
    if (seed && seed.upper && seed.lower) {
      const su = new this.T.Vector3(0, -1, 0).applyQuaternion(seed.upper);
      const sl = new this.T.Vector3(0, -1, 0).applyQuaternion(seed.lower);
      seedA = new this.T.Vector3().crossVectors(su, sl);
    }
    if (a.length() < 1e-3) {
      if (seedA && seedA.length() > 1e-6) a.copy(seedA);
      else a.set(1, 0, 0);
    } else if (seedA && seedA.length() > 1e-6 && a.dot(seedA) < 0) {
      // sign-continuous hinge: anchor the branch to the seed's hinge plane
      // (a per-frame INPUT) so u crossing the forward plane cannot flip the
      // flex-clamp direction mid-path.
      a.negate();
    }
    return a.normalize();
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
      if (this.cfg.trace) console.log('  tr afterSeed: effB=', effB0(effWhich, this, effLocal));
    }
    // elbow hinge via the CCD limitation (positive = flexion). links order is
    // [hand, lower, upper, (mid)] — the lowerArm link is always index 1.
    const hingeA = this._hingeAxis(fwd, opts.seed);
    const lowerIdx = this.bones.indexOf(this.lower);
    const limLink = this._ik.links.find((l) => l.index === lowerIdx) || this._ik.links[0];
    limLink.limitation = this.hingeLimitation(fwd, hingeA);
    // Elbow-side post-pass: rotate upper+lower about the shoulder->effector
    // axis until the elbow's forward component is gone. Run before AND after
    // the CCD re-converges (the update undoes a single early pass).
    const postPass = () => {
      const S = this.upper.getWorldPosition(new T.Vector3());
      const E = this.lower.getWorldPosition(new T.Vector3());
      const effB = effWhich === 'upper' ? this.upper
        : effWhich === 'lower' ? this.lower : this.hand;
      const W = effB.localToWorld(new T.Vector3().fromArray(effLocal || [0, 0, 0]));
      const ax = W.clone().sub(S);
      const al = ax.length();
      if (al > 1e-4) {
        ax.multiplyScalar(1 / al);
        const o = E.clone().sub(S);
        const op = o.clone().addScaledVector(ax, -o.dot(ax));
        const ol = op.length();
        const fwdv = new T.Vector3(fwd[0], fwd[1], fwd[2]);
        let ef = op.dot(fwdv);
        for (let k = 0; k < 6 && ef > 0.005 && ol > 1e-3; k++) {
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
          const E2 = this.lower.getWorldPosition(new T.Vector3());
          const o2 = E2.clone().sub(S);
          op.copy(o2.addScaledVector(ax, -o2.dot(ax)));
          ef = op.dot(fwdv);
        }
      }
    };
    postPass();
    if (this.cfg.trace) console.log('  tr afterSeed+post: effB=', effB0(effWhich, this, effLocal));
    this.solver.update(1.0);
    this.mesh.updateMatrixWorld(true);
    let state = this._constrain(opts, hingeA);
    if (this.cfg.trace) console.log('  tr afterConstrain1: effB=', effB0(effWhich, this, effLocal));
    // pass 2: write the constrained locals back into the proxy and let CCD
    // re-converge the effector, then constrain again — the post-pass caps
    // (twist, shoulder) perturb the effector, so one extra pass keeps the
    // held point on the target within the gate instead of off by the cap.
    this._writeLocals(state);
    this.mesh.updateMatrixWorld(true);
    this.solver.update(1.0);
    this.mesh.updateMatrixWorld(true);
    if (this.cfg.trace) console.log('  tr afterUpd2: effB=', effB0(effWhich, this, effLocal));
    this.solver.update(1.0);
    this.mesh.updateMatrixWorld(true);
    if (this.cfg.trace) console.log('  tr afterUpd3: effB=', effB0(effWhich, this, effLocal), 'target', targetWorld.map((v) => v.toFixed(2)));
    // SEED CAP (absolute, per solve, vs the SEED — never vs last frame): the
    // upper arm may not rotate more than seedCapDeg away from the analytic
    // seed. Keeps the solved chain on the twist-locked anatomical branch even
    // when a fast target path makes the seed's own twist branch jump.
    if (opts.seed && opts.seed.upper && effWhich === 'hand') {
      const uw = this.upper.getWorldQuaternion(new T.Quaternion());
      const dAng = uw.angleTo(opts.seed.upper);
      const capA = cfg.seedCapDeg * Math.PI / 180;
      if (dAng > capA && dAng > 1e-9) {
        const tw = uw.clone().slerp(opts.seed.upper, capA / dAng);
        const pw = this.upper.parent
          ? this.upper.parent.getWorldQuaternion(new T.Quaternion())
          : new T.Quaternion().setFromRotationMatrix(parentWorld);
        this.upper.quaternion.copy(pw.invert().multiply(tw));
        this.upper.updateMatrixWorld(true);
        this.mesh.updateMatrixWorld(true);
      }
      const lw = this.lower.getWorldQuaternion(new T.Quaternion());
      const dL = lw.angleTo(opts.seed.lower);
      if (dL > capA && dL > 1e-9) {
        const tl = lw.clone().slerp(opts.seed.lower, capA / dL);
        const pw2 = this.upper.getWorldQuaternion(new T.Quaternion());
        this.lower.quaternion.copy(pw2.invert().multiply(tl));
        this.lower.updateMatrixWorld(true);
        this.mesh.updateMatrixWorld(true);
      }
    }
    let hingeF = this._hingeAxis(fwd, opts.seed);   // hinge on the final solved arm
    // Anchor grabs keep the held point fixed under this rotation (the anchor
    // lies on the shoulder->effector line); wrist grabs re-converge via the
    // final update instead, so the extra pass is anchor-only.
    if (effWhich !== 'hand') postPass();
    state = this._constrain(opts, hingeF);
    // Elbow branch: CCD can land on the forward-elbow branch while the
    // analytic seed/pole keeps the backward one (26 px at the wrist on
    // riko.vrm). Flip the hinge limitation and re-converge — the wrist stays
    // on target through the convergence and the roll is untouched.
    {
      const S = this.upper.getWorldPosition(new T.Vector3());
      const E = this.lower.getWorldPosition(new T.Vector3());
      const ef = E.clone().sub(S).dot(new T.Vector3(fwd[0], fwd[1], fwd[2]));
      const ebW = (effWhich === 'upper' ? this.upper : effWhich === 'lower' ? this.lower : this.hand)
        .localToWorld(new T.Vector3().fromArray(effLocal || [0, 0, 0]));
      const eW = Math.hypot(ebW.x - targetWorld[0], ebW.y - targetWorld[1], ebW.z - targetWorld[2]);
      if (effWhich === 'hand' && ef > 0.02 && eW > 5e-2) {
        limLink.limitation = this.hingeLimitation(fwd, hingeA.clone().negate());
        hingeF = hingeA.clone().negate();
        for (let k = 0; k < 20; k++) this.solver.update(1.0);
        this.mesh.updateMatrixWorld(true);
        state = this._constrain(opts, hingeF);
        this._writeLocals(state);
        this.mesh.updateMatrixWorld(true);
        if (this.cfg.trace) console.log('  tr sideflip ef', ef.toFixed(3));
      }
    }
    // Anchor grabs: the final constrain's caps (twist/flex/shoulder) move the
    // held point off the target — the anchor sits far from the wrist, so a
    // few capped degrees are centimetres at the held point. Re-converge the
    // effector after the last constrain (until the held point is on target)
    // so the copied-out pose keeps the held point within the gate.
    if (effWhich !== 'hand') {
      // Re-converge the effector after the last constrain: the caps move the
      // held point off the target (the anchor sits far from the wrist, so a
      // few capped degrees are centimetres there). Update-only passes.
      for (let k = 0; k < 4; k++) {
        this.solver.update(1.0);
        this.mesh.updateMatrixWorld(true);
        const eb = (effWhich === 'upper' ? this.upper : effWhich === 'lower' ? this.lower : this.hand)
          .localToWorld(new T.Vector3().fromArray(effLocal || [0, 0, 0]));
        const e = Math.hypot(eb.x - targetWorld[0], eb.y - targetWorld[1],
                             eb.z - targetWorld[2]);
        if (this.cfg.trace) console.log('  tr reconver k', k, 'e', e.toFixed(4));
        if (e < 1e-3) break;
      }
    }
    // Twist-bound rescue (wrist grabs): when the upper-arm twist sits at its
    // cap the hinge plane cannot open further, so the elbow flex is the only
    // free degree left. Sweep it 1-D (5 deg steps, 60 deg span) around the
    // capped orientation and keep the best.
    if (effWhich === 'hand') {
      const errOf = () => {
        const eb = this.hand.localToWorld(new T.Vector3());
        return Math.hypot(eb.x - targetWorld[0], eb.y - targetWorld[1], eb.z - targetWorld[2]);
      };
      const e0 = errOf();
      const sat = state.metrics && state.metrics.iterations >= (cfg.maxIterations || 40);
      if (e0 > 5e-2 && sat) {
        // Unwind the upper-arm twist back to the seed branch first: the solve
        // drifts the twist to its cap and the cap then holds it there, which
        // rotates the whole forearm plane off the analytic one (the dominant
        // wrist error on riko.vrm).
        {
          const parentW = this.upper.parent
            ? this.upper.parent.getWorldQuaternion(new T.Quaternion())
            : new T.Quaternion().setFromRotationMatrix(parentWorld);
          const baseUW = parentW.clone().multiply(opts.baseQuats.upper);
          const uU0 = this.upper.getWorldQuaternion(new T.Quaternion());
          const rel = baseUW.clone().invert().multiply(uU0);
          const { angle, axis } = axisAngleOf(T, rel);
          const u = new T.Vector3(0, -1, 0).applyQuaternion(uU0);
          let twist = angle * axis.dot(u);
          let twistRef = 0;
          if (opts.seed && opts.seed.upper) {
            const relS = baseUW.clone().invert().multiply(opts.seed.upper);
            const dS = axisAngleOf(T, relS);
            twistRef = dS.angle * dS.axis.dot(u);
            if (Math.abs(twist - twistRef) > Math.PI) twist += twist < twistRef ? 2 * Math.PI : -2 * Math.PI;
          }
          if (Math.abs(twist - twistRef) > 0.5) {
            const relC = new T.Quaternion().setFromAxisAngle(u, twistRef)
              .multiply(new T.Quaternion().setFromAxisAngle(u, twist).invert().multiply(rel));
            this.upper.quaternion.copy(parentW.clone().invert().multiply(baseUW.clone().multiply(relC)));
            this.upper.updateMatrixWorld(true);
            this.mesh.updateMatrixWorld(true);
            // re-converge flex/roll at the unwound twist before sweeping
            for (let k = 0; k < 10; k++) this.solver.update(1.0);
            this.mesh.updateMatrixWorld(true);
          }
        }
        const base = this.lower.getWorldQuaternion(new T.Quaternion());
        const uU = this.upper.getWorldQuaternion(new T.Quaternion());
        const uL0 = this.lower.getWorldQuaternion(new T.Quaternion());
        const du0 = new T.Vector3(0, -1, 0).applyQuaternion(uU);
        const dl0 = new T.Vector3(0, -1, 0).applyQuaternion(uL0);
        const flex0 = Math.atan2(new T.Vector3().crossVectors(du0, dl0).dot(hingeF), du0.dot(dl0));
        // never sweep past the flex gate — the clamp would undo the sweep
        const spanDeg = Math.min(60, cfg.flexMaxDeg - flex0 * 180 / Math.PI);
        const spanNeg = Math.min(60, flex0 * 180 / Math.PI);
        // The stall is out-of-plane too: roll the upper arm around the
        // shoulder-target axis to bring the hinge plane onto the target,
        // then re-sweep the flex inside the new plane.
        const S = this.upper.getWorldPosition(new T.Vector3());
        const dAxis = new T.Vector3(targetWorld[0] - S.x, targetWorld[1] - S.y, targetWorld[2] - S.z).normalize();
        let bestQ = null, bestE = e0, bestU = null;
        for (let roll = -30; roll <= 30; roll += 5) {
          const uW = qAxisAngle(T, dAxis, roll * Math.PI / 180).multiply(uU);
          this.upper.quaternion.copy(uU.clone().invert().multiply(uW));
          this.upper.updateMatrixWorld(true);
          for (let deg = -spanNeg; deg <= spanDeg; deg += 5) {
            const loW = qAxisAngle(T, hingeF, deg * Math.PI / 180).multiply(base);
            this.lower.quaternion.copy(uW.clone().invert().multiply(loW));
            this.lower.updateMatrixWorld(true);
            this.mesh.updateMatrixWorld(true);
            const e = errOf();
            if (e < bestE) { bestE = e; bestQ = loW; bestU = uW; }
          }
        }
        if (bestQ) {
          this.upper.quaternion.copy(uU.clone().invert().multiply(bestU));
          this.upper.updateMatrixWorld(true);
          this.lower.quaternion.copy(bestU.clone().invert().multiply(bestQ));
          this.lower.updateMatrixWorld(true);
          this.mesh.updateMatrixWorld(true);
        }
        if (this.cfg.trace) console.log('  tr flexrescue e', e0.toFixed(4), '->', bestE.toFixed(4));
      }
    }
    // Flex clamp: the written pose never hyperextends past the gate.
    {
      const uU = this.upper.getWorldQuaternion(new T.Quaternion());
      const uL = this.lower.getWorldQuaternion(new T.Quaternion());
      const du = new T.Vector3(0, -1, 0).applyQuaternion(uU);
      const dl = new T.Vector3(0, -1, 0).applyQuaternion(uL);
      const flex = Math.atan2(new T.Vector3().crossVectors(du, dl).dot(hingeF), du.dot(dl));
      const flexC = Math.min(flex, cfg.flexMaxDeg * Math.PI / 180);
      if (flexC !== flex) {
        const loWc = qAxisAngle(T, hingeF, flexC - flex).multiply(uL);
        this.lower.quaternion.copy(uU.clone().invert().multiply(loWc));
        this.lower.updateMatrixWorld(true);
        this.mesh.updateMatrixWorld(true);
      }
    }
    const { upperWc, lowerWc, midWc, metrics } = state;

    // ── copy-out: solved LOCAL quats blended by ew onto the normalized bones ──
    // copy-out: the proxy's LOCAL quats ARE the solved locals (proxy rest ==
    // normalized rest == identity), so push them straight onto the nodes with
    // the same rest-blend + per-bone cap the round-trip uses.
    this.copyOut(chain, restQuats, limits, ew, opts.boxes);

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
    let twist = angle * axis.dot(u);
    // Branch anchor + cap reference = the per-frame analytic SEED (a frame
    // INPUT, never hidden state). The short-arc decomposition flips sign when
    // the upper arm's rotation vs the frame base crosses 180 deg; on fast
    // target paths that flip snapped the bone ~85 deg. Unwrap the twist
    // against the seed's own twist and cap the twist around it, so the
    // applied twist is a continuous function of the frame's inputs.
    let twistRef = 0;
    if (opts.seed && opts.seed.upper) {
      const relS = baseUW.clone().invert().multiply(opts.seed.upper);
      const dS = axisAngleOf(T, relS);
      twistRef = dS.angle * dS.axis.dot(u);
      if (Math.abs(twist - twistRef) > Math.PI) {
        twist += twist < twistRef ? 2 * Math.PI : -2 * Math.PI;
      }
    }
    // Twist cap around the seed branch (a per-frame input pose): the live
    // base moves with the previous clamped write, so an absolute-vs-base cap
    // chatters across its boundary frame to frame. The deviation from the
    // seed's twist is what the twist gate reads (<= twistCapDeg).
    const capR = cfg.twistCapDeg * Math.PI / 180;
    const twistC = clamp(twist, twistRef - capR, twistRef + capR);
    const qTw = new T.Quaternion().setFromAxisAngle(u, twist);
    const relC = new T.Quaternion().setFromAxisAngle(u, twistC)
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

    return {
      upperWc, lowerWc, handWf, midWc,
      lowerWf, parentWQ,
      metrics: {
        elbowFlexDeg: +(flexC * 180 / Math.PI).toFixed(2),
        // applied twist = the absolutely-clamped one; raw is kept for QA only
        twistDeg: +((twistC - twistRef) * 180 / Math.PI).toFixed(2),
        twistRawDeg: +(twist * 180 / Math.PI).toFixed(2),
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