// Dancing to music — the groove generator (docs/DANCE.md round D1).
//
// PURE module: no three.js, no DOM, no clock — every function takes an
// explicit `now` in seconds (the page passes performance.now()/1000, tests
// pass whatever they like), and given the same seed + the same call order the
// output stream is deterministic. The page composes what `sample()` returns
// onto the rest pose as clamped quaternion offsets each frame (motion.js
// style, never `+=`), and drives the hips dip through the planted-feet leg IK
// so the knees bend instead of the body sinking straight-legged.
//
//   danceState({seed, bpm})            fresh state
//   setOn(state, on, bpm, now)         music is playing on HER OWN device?
//   setStatus(state, status, now)      listening/hearing/thinking/speaking/idle
//   setBusy(state, busy, now)          a gesture/keyframe/grab/sit/walk owns the body
//   sample(state, now) -> { weight, move, beat, offsets, hipsY, hipsX }
//
// Every move is a function of the beat phase, so changing the BPM only
// changes speed. A move lasts MOVE_BEATS (8 bars of 4/4), then crossfades
// over one beat into the next move; the order is shuffled without immediate
// repeats; the first move after a start is `sway` or `bob` (easy entry).
//
// Gates (docs/DANCE.md "Limits") are enforced twice: the preset amplitudes
// stay inside them, and every sample is clamped to GATES before returning,
// so a future move can never quietly exceed them.

/** Beats a single move runs before the crossfade: 8 bars of 4/4. */
export const MOVE_BEATS = 32;
/** Beats the crossfade between two moves takes (the last beat of the move). */
export const XFAGE_BEATS = 1;

/** Dance off->on / on->off fade (s). */
export const FADE_ONOFF = 1.0;
/** Dance fades to 0 under a gesture/keyframe/grab/sit/walk (s). */
export const FADE_BUSY = 0.3;
/** Intensity changes ease over this (s), never jump. */
export const FADE_INTENSITY = 0.5;
/** Full intensity while idle; ~0.35 ("gentle sway") while talking/listening. */
export const GENTLE = 0.35;
/** D3 (docs/DANCE.md "Round D3" 3): gentle mode calms the ARMS, not the
 *  body — hips/legs keep >= 70 % of the full move amplitude. */
export const GENTLE_LOWER = 0.7;

/** Fixed-tempo config bounds (docs/DANCE.md "Fixed tempo"). */
export const BPM_MIN = 70, BPM_MAX = 160;

/**
 * Per-frame limits relative to the rest pose (radians / metres). These are
 * the docs/DANCE.md gates with a small inside margin (head gate 0.25 -> 0.22)
 * so the motion.js gaze/sway layers riding on top still land inside the
 * contract envelope. `neck` never appears in offsets at all.
 * Round D2 (docs/DANCE.md "D2 limits"): hipsX ±0.06, hips roll 0.15, hipsY
 * -0.05, head roll 0.15 — the module keeps its inside margin on every one.
 */
export const GATES = {
  head:   { x: [-0.15, 0.16], y: [-0.22, 0.22], z: [-0.13, 0.13] },
  hips:   { y: [-0.24, 0.24], z: [-0.13, 0.13], x: [-0.05, 0.05] },
  spine:  { x: [-0.07, 0.07], y: [-0.07, 0.07], z: [-0.07, 0.07] },
  chest:  { x: [-0.045, 0.045], y: [-0.045, 0.045], z: [-0.045, 0.045] },
  upperArm: { x: [-0.40, 0.40], y: [-0.28, 0.28], z: [-0.28, 0.28] },
  lowerArm: { x: [-1.0, 0.3], y: [-0.3, 0.3], z: [-0.3, 0.3] },
  hipsY: [-0.05, 0],          // dip: never above rest
  hipsX: [-0.06, 0.06],       // side shift (D2: ±0.06 is the main motion)
  // D2 drive scalars (see the header): anatomical magnitudes, applied by the
  // page in world space — no per-rig Euler sign is ever baked in here.
  elbow: [-0.35, 0.9],        // elbow flexion (rad, + = fold; -0.35 = open side
                              // stops at ~115 deg world bend, docs band is 70-120)
  knee:  [0, 0.785],          // one-knee bend target (rad, <= 45 deg)
  hipsDrop: [-0.13, 0.13],    // pelvis roll toward the free hip (rad)
  armW: [0, 1],               // raised-arm IK mode weight
  armSway: [-1, 1],           // head-unit sway the raised hands ride along
  armWig: [-0.6, 0.6],      // head-unit wrist wiggle on the beat
  handOpen: [0, 1],           // open, spread fingers
  // D4 base arm layer (docs/DANCE.md "Round D4" item 1): the relaxed, always
  // bent elbow pose every NON-raised move rides (baseW = mode weight), its
  // anti-phase forearm pump (basePumpL/R, -1..1: left up while right down),
  // and the relaxed partial-fist finger target (curlW).
  baseW: [0, 1],
  basePump: [-1, 1],
  curlW: [0, 1],
};

const clamp = (v, lo, hi) => v < lo ? lo : v > hi ? hi : v;
const lerp = (a, b, t) => a + (b - a) * t;
const smooth = (t) => { t = clamp(t, 0, 1); return t * t * (3 - 2 * t); };

/** Small seeded PRNG (mulberry32) — deterministic given the seed. */
function mulberry32(seed) {
  let a = (seed >>> 0) || 1;
  return function () {
    a |= 0; a = (a + 0x6D2B79F5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const TAU = Math.PI * 2;
/** 0..1..0 dip over one beat (knee-bounce shape: bottom on the beat). */
const dip = (beat) => 0.5 - 0.5 * Math.cos(TAU * beat);

// ── preset moves ──────────────────────────────────────────────
// Each move maps an absolute beat value to bone offsets (radians, VRM
// normalized names — the bones motion.js exposes), plus hipsY (dip, metres,
// <= 0) and hipsX (side shift). Amplitudes live well inside GATES: this is a
// groove, not a show — feet planted, no travel, no jumps.
//
// Round D2 adds three FLAT SCALAR drives every move may set. They are
// anatomical magnitudes with NO rig-relative sign baked in — the page
// resolves each one in WORLD space against the measured rig (see
// client/js/dance_stage.js), so VRM 0.x mirrored rigs need no special case:
//   elbowL / elbowR  elbow flexion about the anatomical hinge (rad, + =
//                    fold). Every move moves the forearms: >= 0.25 rad
//                    peak-to-peak of WORLD elbow angle per bar.
//   kneeL / kneeR    one-knee bend target (rad of knee flexion for the
//                    planted leg; the page folds it with a capped heel
//                    lift, see legs.js extraFlexDeg). At the bend plateau
//                    (value >= 15 deg) the other knee must stay <= 8 deg —
//                    guaranteed here because hipsY (which bends BOTH legs
//                    through the planted solve) is suppressed while the
//                    event ramps up.
//   hipsDrop         pelvis roll toward the free hip (rad; + = the
//                    character-RIGHT hip drops — the page rotates the hips
//                    about the measured forward, so the sign is rig-safe).
// And one IK mode per move: armMode ('hands_up_sway') with
// armW (mode weight), armSway (-1..1, the raised hands ride the body sway
// together), armWigY/Z (head-unit wrist wiggle on the beat), handOpen
// (open, spread fingers). Gentle mode zeroes armW/handOpen — big whole-arm
// gestures are full-intensity-only and fall back to the forearm ride.

/** One-knee bend plateau (rad, ~24 deg: inside the 15-45 deg doc window and
 *  under the 3 cm heel-lift cap on real leg proportions). */
const KNEE_BEND = 0.42;

/** Ramp shape inside a knee-event window: up over `up` beats, hold until
 *  `down`, ramp out over `up` more, 0 after. */
const kneeShape = (u, up, down) => u < up ? smooth(u / up)
  : u < down ? 1
  : u < down + up ? smooth(1 - (u - down) / up) : 0;

/**
 * One-knee drive (every move except hands_up_sway): DANCE.md "Round D3" 3
 * — a bend or bounce EVERY beat or two — a bend event in EVERY 2-beat
 * window (~16 per 32-beat slot), alternating sides window to window.
 * (D2 kept a rest window between events — that is what left whole bars
 * with a still knee once the per-bar gate looked at it.) Returns
 * [kneeL, kneeR, shape].
 */
function kneeSparse(b) {
  const j = Math.floor(b / 2);
  const bendRight = j % 2 === 0;              // alternate the bent side
  // hold ends early on purpose: dipSuppress kills the hipsY dip while a
  // bend is alive, and the D2 head-Y-travel gate needs ~half the window
  // dip-capable (1.35-wide holds under every-2-beat events starved it).
  const a = KNEE_BEND * kneeShape(b - j * 2, 0.35, 0.85);
  return bendRight ? [0, a, kneeShape(b - j * 2, 0.35, 0.85)]
    : [a, 0, kneeShape(b - j * 2, 0.35, 0.85)];
}

/** Dip suppression while a knee event is alive: the planted solve bends
 *  BOTH legs for any hipsY dip, so the "other knee <= 8 deg" gate needs the
 *  dip gone before the bent knee crosses 15 deg (shape 0.30). */
const dipSuppress = (shape) => 1 - smooth(clamp(shape / 0.3, 0, 1));

/** sway — weight shift side to side every two beats, opposite head tilt,
 *  with one knee dip per shift: DANCE.md's visibility gate (head moves
 *  >= 2 % of standing height peak-to-peak per bar at intensity 1.0) must
 *  hold for EVERY move, and a pure roll/shift tilts the column sideways —
 *  it barely moves the head in Y. The dip is what makes even `sway` read as
 *  dancing from the front. D2: bigger shift (the owner asked for side to
 *  side, not just up and down), forearms riding slow alternated flexion,
 *  and a one-knee bend every other shift. */
function swayPose(b) {
  const s = Math.sin(TAU * b / 2);           // full cycle every 2 beats
  const [kl, kr, ksh] = kneeSparse(b);
  return {
    hips: { z: 0.10 * s }, hipsX: 0.05 * s,
    hipsDrop: 0.04 * s,                      // free hip easy with the shift
    spine: { z: 0.03 * s },
    head: { z: -0.06 * s, y: -0.04 * s },    // counter-tilt, eases into the shift
    leftUpperArm: { x: 0.04 * s }, rightUpperArm: { x: -0.04 * s },
    elbowL: 0.30 * Math.max(0, s), elbowR: 0.30 * Math.max(0, -s),
    kneeL: kl, kneeR: kr,
    hipsY: -0.034 * dip(b / 2) * dipSuppress(ksh),
  };
}

/** bob — knees bounce on every beat (the page bends them via the leg IK),
 *  forearms fold with each bounce. */
function bobPose(b) {
  const d = dip(b);
  const [kl, kr, ksh] = kneeSparse(b);
  return {
    hips: { x: 0.03 * d },                   // small forward lean with the knees
    spine: { x: 0.045 * d },
    chest: { x: -0.03 * d },                 // keep the head's horizon
    head: { x: -0.02 * d },
    hipsX: 0.040 * Math.sin(TAU * b / 4),    // D3: real side sway (>= 0.035)
    elbowL: 0.30 * d, elbowR: 0.30 * d,      // forearms fold with the bounce
    kneeL: kl, kneeR: kr,
    hipsY: -0.038 * d * dipSuppress(ksh),
  };
}

/** shoulder_bounce — shoulders/upper arms pop alternately, hands loose,
 *  forearms flick on the same alternation. */
function shoulderBouncePose(b) {
  const s = Math.sin(TAU * b);               // alternates every beat
  const [kl, kr, ksh] = kneeSparse(b);
  return {
    leftUpperArm: { z: -0.16 * Math.max(0, s), x: 0.05 * s },
    rightUpperArm: { z: -0.16 * Math.max(0, -s), x: -0.05 * s },
    spine: { z: 0.025 * s }, chest: { z: 0.025 * -s },
    hips: { z: 0.04 * s },
    hipsX: 0.045 * Math.sin(TAU * b / 2),     // D3: side sway off the pop beat
    head: { z: -0.03 * s, x: -0.03 * dip(b) },
    elbowL: 0.30 * Math.max(0, s), elbowR: 0.30 * Math.max(0, -s),
    kneeL: kl, kneeR: kr,
    hipsY: -0.035 * dip(b) * dipSuppress(ksh), // head travels >= 2% of height
  };
}

/** hip_twist — small hips yaw on the half-bar with a quadrature weight
 *  shift (roll + side lean), arms swing opposite. The roll/shift is what
 *  makes the HEAD travel (a pure yaw turns a column whose head sits on the
 *  axis — visible face turn, almost no head movement). */
function hipTwistPose(b) {
  const s = Math.sin(TAU * b / 2), c = Math.cos(TAU * b / 2);
  const [kl, kr, ksh] = kneeSparse(b);
  return {
    hips: { y: 0.20 * s, z: 0.07 * c }, hipsX: 0.040 * s,  // D3 sway floor
    hipsDrop: 0.05 * s,
    spine: { y: -0.05 * s },
    head: { y: -0.08 * s, z: -0.04 * c },    // looks slightly against the twist
    leftUpperArm: { x: -0.10 * s }, rightUpperArm: { x: -0.10 * s },
    elbowL: 0.30 * Math.max(0, s), elbowR: 0.30 * Math.max(0, -s),
    kneeL: kl, kneeR: kr,
    hipsY: -0.030 * dip(b) * dipSuppress(ksh), // beat bounce (visibility gate)
  };
}

/** arm_pump — bent forearms, small alternating pumps, light bob. The D2
 *  hinge flexion rides on top of the pump so the WORLD elbow angle swings
 *  even where the euler pump alone is modest. */
function armPumpPose(b) {
  const s = Math.sin(TAU * b);               // left on the beat, right between
  const [kl, kr, ksh] = kneeSparse(b);
  return {
    leftUpperArm: { x: -0.12 - 0.08 * Math.max(0, s) },
    rightUpperArm: { x: -0.12 - 0.08 * Math.max(0, -s) },
    // D4: the base arm layer already folds the elbow ~73-89 deg and pumps
    // the forearms anti-phase on the beat; these eulers are a SMALL extra
    // ride on top (they were written against the straight rest hang in D1 —
    // -0.55 base + the base fold would breach the D4 70-110 deg world band).
    leftLowerArm: { x: -0.04 - 0.02 * Math.max(0, s) },
    rightLowerArm: { x: -0.04 - 0.02 * Math.max(0, -s) },
    spine: { x: -0.02 * s },
    hips: { x: 0.02 * dip(b) }, hipsX: 0.045 * Math.sin(TAU * b / 2),  // D3
    head: { x: -0.03 * dip(b), y: 0.04 * Math.sin(TAU * b / 4) },
    elbowL: 0.30 * Math.max(0, s), elbowR: 0.30 * Math.max(0, -s),
    kneeL: kl, kneeR: kr,
    hipsY: -0.035 * dip(b) * dipSuppress(ksh), // light bob (head >= 2% travel too)
  };
}

/** head_nod — nods on the beat over a slow sway (the "gentle" vocabulary). */
function headNodPose(b) {
  const s = Math.sin(TAU * b);
  const [kl, kr, ksh] = kneeSparse(b);
  return {
    head: { x: 0.09 * s, y: 0.05 * Math.sin(TAU * b / 4) },
    hips: { z: 0.06 * Math.sin(TAU * b / 2) },
    hipsX: 0.040 * Math.sin(TAU * b / 2),     // D3: side sway floor
    hipsDrop: 0.04 * Math.sin(TAU * b / 2),
    spine: { z: 0.02 * Math.sin(TAU * b / 2) },
    leftUpperArm: { x: 0.05 * s }, rightUpperArm: { x: -0.05 * s },
    elbowL: 0.30 * Math.max(0, s), elbowR: 0.30 * Math.max(0, -s),
    kneeL: kl, kneeR: kr,
    hipsY: -0.030 * dip(b) * dipSuppress(ksh), // knee bounce under the nod (visibility gate)
  };
}

/** hands_up_sway (D2, the owner's reference clip): both arms out with the
 *  elbows folded ~90-100 deg, forearms up, OPEN SPREAD hands at chin height
 *  1-1.5 head-widths beside the head — the page drives that through rig-
 *  adaptive world IK (armMode). The body does the MAIN side-to-side sway:
 *  one side per 2 beats (hipsX 0.05 m + a pelvis drop toward the free hip),
 *  and the knee OPPOSITE the lean bends on every lean ("only one knee"),
 *  hands and hips swaying together. The D2 head-Y visibility floor rides
 *  the lean drop + the eased weight-transfer bounce below (D4.1) — never a
 *  one-frame head drop. */
function handsUpSwayPose(b) {
  const s = Math.sin(TAU * b / 4);           // lean: one side per 2 beats
  const j = Math.floor(b / 2), u = b - j * 2;
  const bendRight = j % 2 === 0;             // knee opposite the lean
  const shape = kneeShape(u, 0.35, 1.65);    // bend through the whole lean
  const knee = KNEE_BEND * shape;
  // D4.1 (docs "D4.1 follow-up", owner clip: head/hat DROPPED in one frame):
  // the old transfer = (1 - shape) * dipSuppress(shape) collapsed into the
  // knee out-ramp's tail on ~2-frame ramps — 3.6 cm deep, measured up to
  // 3.36 cm of head step per 60 Hz frame on Jahoda (gate max(3x median,
  // 0.6 cm). The dip may only live while NO knee is driven >= 15 deg (the
  // capture's one-knee pair gate reads the crouch as a quiet-knee bend;
  // that zone is u in ~[1.81, 2.19] either side of a lean switch). Now the
  // bounce eases as sin^2 across a 0.56-beat window centred on the switch,
  // u in [1.72, 2.28] (0.27 s at the 112 bpm harness tempo): value AND
  // slope are zero at both edges (C1, the same smooth family as the knee
  // ramps), the head step peaks at A*pi/W/60 ~= 0.56 cm/frame (inside the
  // 0.6 gate; measured 0.58 in js/dance_d41.test.js), the crouch landing on
  // the two pair-gate boundary frames is <= 0.8 mm, and the DEPTH stays
  // 3.2 cm because this bounce IS the move's head-Y visibility travel (the
  // D2 >= 2 %-of-height floor; a shallower 0.026 bounce measured only 1.6-
  // 1.84 %). hipsDrop 0.10 -> the 0.13 gate max adds lean-phase head-Y to
  // the same bar. Verified: js/dance_d41.test.js head-jump + travel floor.
  const p = (u >= 1.5 ? u - 1.72 : u + 0.28) / 0.56;   // 0..1 window phase
  const bump = (p >= 0 && p <= 1) ? Math.sin(Math.PI * p) : 0;
  const transfer = bump * bump;
  return {
    armMode: 'hands_up_sway', armW: 1, handOpen: 1,
    armSway: s,                              // hands sway WITH the hips
    armWigY: 0.16 * Math.sin(TAU * b + 1.1), // wrist wiggle on the beat —
    armWigZ: 0.16 * Math.sin(TAU * b),       // keeps world elbow travel
                                             // >= 0.25 rad in EVERY bar
    elbowL: 0.13 * (1 - Math.cos(TAU * b)),   // flex-ONLY alternating swing:
    elbowR: 0.13 * (1 + Math.cos(TAU * b)),   // 0..0.26 rad, p2p .26/bar
                                              // Symmetric ±sin drove the arm
                                              // into EXTENSION below the
                                              // shoulder line on real rigs
                                              // (hand-below-shoulder docs gate)
    kneeL: bendRight ? 0 : knee, kneeR: bendRight ? knee : 0,
    hipsX: 0.058 * s,                         // full width the D2 gate allows
    hips: { z: 0.04 * s },
    hipsDrop: 0.13 * s,                      // free hip drops to the free leg
    spine: { z: 0.03 * s },
    head: { z: -0.05 * s, y: -0.03 * s },    // easy counter-lean into the shift
    hipsY: -0.032 * transfer,                // transfer bounce (visibility)
  };
}

/** arm_wave (D2 backlog): the second whole-arm move never landed distinct
 *  from hands_up_sway on real rigs (arms straight up overhead), so it is out
 *  of the rotation — pose fn kept unreachable for the backlog round. */
function armWavePose(b) {
  const w = Math.sin(TAU * b / 2);           // one wave side per beat
  const s = Math.sin(TAU * b / 4);           // slow body lean per bar
  const [kl, kr, ksh] = kneeSparse(b);
  return {
    armMode: 'arm_wave', armW: 1, handOpen: 1,
    armSway: 0.5 * s,
    armWigY: 0.5 * w,                        // alternating raise/sink (head units)
    armWigZ: 0.10 * Math.sin(TAU * b),
    elbowL: 0.13 * (1 - w), elbowR: 0.13 * (1 + w),  // flex-only alternation
                                              // (extension sinks real-rig
                                              // hands below the shoulder)
    kneeL: kl, kneeR: kr,
    hipsX: 0.04 * s,
    hips: { z: 0.05 * s },
    hipsDrop: 0.05 * s,
    spine: { z: 0.03 * s },
    head: { z: -0.04 * s, y: 0.04 * Math.sin(TAU * b / 8) },
    hipsY: -0.032 * dip(b) * dipSuppress(ksh),
  };
}

/** name -> pose fn. The first entry must stay `sway` (entry-move pick).
 *  arm_wave is D2 backlog (see armWavePose): out of the table, out of the
 *  rotation, out of the scheduler. */
export const MOVES = {
  sway: swayPose,
  bob: bobPose,
  shoulder_bounce: shoulderBouncePose,
  hip_twist: hipTwistPose,
  arm_pump: armPumpPose,
  head_nod: headNodPose,
  hands_up_sway: handsUpSwayPose,
};
export const MOVE_NAMES = Object.keys(MOVES);
/** Moves whose look is a full-intensity raised-arm IK gesture (docs/DANCE.md
 *  D2: gentle mode falls back to the forearm ride). hands_up_sway is the D2
 *  whole-arm move; a second whole-arm move is backlog. */
export const ARM_MODE_MOVES = ['hands_up_sway'];

/**
 * D4 (docs/DANCE.md "Round D4" item 1): decorate one move-pose with the
 * RELAXED BENT-ARM BASE LAYER drives. Every move that does not own the arms
 * (everything except hands_up_sway, and gentle mode via gentleScale) rides
 * the page-side base arm pose: elbows folded ~73-89 deg, upper arms near
 * the body, hands between hips-top and lower chest, forearms pumping
 * up/down ANTI-PHASE on the beat (owner: "when her left is up, the right is
 * down, but only a bit"), and a relaxed partial fist (curlW). Pure function
 * of the beat like the moves themselves; hands_up_sway stays 0 so the
 * scheduler crossfade blends straight between the two arm owners.
 */
function decorateArmBase(g, bVal) {
  if (ARM_MODE_MOVES.includes(g.armMode)) {
    g.baseW = 0; g.curlW = 0; g.basePumpL = 0; g.basePumpR = 0;
  } else {
    g.baseW = 1; g.curlW = 1;
    g.basePumpL = Math.sin(TAU * bVal);
    g.basePumpR = -Math.sin(TAU * bVal);
  }
  return g;
}

// ── pose algebra (plain dicts; every bone optional, every axis optional) ──
//
// D2 scalar drives ride through the algebra exactly like hipsY/hipsX do
// (they are anatomical magnitudes the page resolves in world space).
// SCALARS get lerped/scaled/clamped; the one STRING key (armMode) survives
// a crossfade by picking the side the blend has reached.

/** Scalar drive keys in a pose dict (flat numbers next to the Euler bones). */
export const DRIVE_SCALARS = ['hipsY', 'hipsX', 'elbowL', 'elbowR', 'kneeL',
  'kneeR', 'hipsDrop', 'armW', 'armSway', 'armWigY', 'armWigZ', 'handOpen',
  'baseW', 'basePumpL', 'basePumpR', 'curlW'];
const SCALAR_GATES = {
  hipsY: GATES.hipsY, hipsX: GATES.hipsX,
  elbowL: GATES.elbow, elbowR: GATES.elbow,
  kneeL: GATES.knee, kneeR: GATES.knee,
  hipsDrop: GATES.hipsDrop, armW: GATES.armW, armSway: GATES.armSway,
  armWigY: GATES.armWig, armWigZ: GATES.armWig, handOpen: GATES.handOpen,
  baseW: GATES.baseW, curlW: GATES.curlW,
  basePumpL: GATES.basePump, basePumpR: GATES.basePump,
};

function poseScale(p, k, armK = k) {
  const out = {};
  for (const [bone, rot] of Object.entries(p)) {
    if (typeof rot === 'string') { out[bone] = rot; continue; }
    if (typeof rot !== 'object' || !rot) continue;
    const arm = /UpperArm|LowerArm/.test(bone);
    const kk = arm ? armK : k;
    const o = {};
    for (const ax of ['x', 'y', 'z']) {
      if (Number.isFinite(rot[ax])) o[ax] = rot[ax] * kk;
    }
    out[bone] = o;
  }
  for (const sk of DRIVE_SCALARS) {
    if (Number.isFinite(p[sk])) out[sk] = p[sk] * k;
  }
  return out;
}

function poseLerp(a, b, t) {
  if (t <= 0) return a;
  if (t >= 1) return b;
  const out = {};
  const bones = new Set([...Object.keys(a), ...Object.keys(b)]);
  for (const bone of bones) {
    if (DRIVE_SCALARS.includes(bone)) {
      const av = a[bone] || 0, bv = b[bone] || 0;
      if (av || bv) out[bone] = lerp(av, bv, t);
      continue;
    }
    const pa = a[bone], pb = b[bone];
    if (typeof pa === 'string' || typeof pb === 'string') {
      const v = t < 0.5 ? pa : pb;
      if (typeof v === 'string') out[bone] = v;
      continue;
    }
    const oa = pa || {}, ob = pb || {};
    const o = {};
    for (const ax of ['x', 'y', 'z']) {
      const v = lerp(oa[ax] || 0, ob[ax] || 0, t);
      if (v) o[ax] = v;
    }
    if (Object.keys(o).length) out[bone] = o;
  }
  return out;
}

/** Clamp one pose dict to GATES (belt and suspenders; tests gate-assert). */
function poseClamp(p) {
  const out = {};
  for (const [bone, rot] of Object.entries(p)) {
    if (SCALAR_GATES[bone]) {
      const lim = SCALAR_GATES[bone];
      out[bone] = clamp(Number(rot) || 0, lim[0], lim[1]);
      continue;
    }
    if (typeof rot === 'string') { out[bone] = rot; continue; }
    if (typeof rot !== 'object' || !rot) continue;
    const gate = bone === 'head' ? GATES.head
      : bone === 'hips' ? GATES.hips
      : bone === 'spine' ? GATES.spine
      : bone === 'chest' ? GATES.chest
      : /UpperArm/.test(bone) ? GATES.upperArm
      : /LowerArm/.test(bone) ? GATES.lowerArm
      : null;
    if (!gate) continue;                      // neck and friends: never danced
    const o = {};
    for (const ax of ['x', 'y', 'z']) {
      if (!Number.isFinite(rot[ax])) continue;
      const lim = gate[ax];
      const v = lim ? clamp(rot[ax], lim[0], lim[1]) : rot[ax];
      if (v) o[ax] = v;
    }
    if (Object.keys(o).length) out[bone] = o;
  }
  return out;
}

/** Scalars the gentle variant keeps, scaled (<= 40 % of full per docs);
 *  armW/handOpen are NOT in the list — whole-arm gestures are full-only. */
const GENTLE_SCALED = ['elbowL', 'elbowR', 'kneeL', 'kneeR', 'hipsDrop',
  'armSway', 'armWigY', 'armWigZ'];

/** D3 busy SPLIT (docs/DANCE.md change 2): which half of the groove each
 *  output key belongs to. LOWER = hips/legs (only leg owners fade it);
 *  UPPER = arms/hands/head extras (every owner fades it). */
const LOWER_BONES = new Set(['hips', 'spine']);
const UPPER_BONE_RE = /^(left|right)(UpperArm|LowerArm)$/;
const LOWER_SCALARS = ['hipsY', 'hipsX', 'hipsDrop', 'kneeL', 'kneeR'];
const UPPER_SCALARS = ['elbowL', 'elbowR', 'armW', 'armSway', 'armWigY',
  'armWigZ', 'handOpen'];

/**
 * The "gentle sway" version of the current groove (status listening/hearing/
 * thinking/speaking): same vocabulary at 0.35 amplitude and HALF the temporal
 * frequency (bounces read as slow sways), arms nearly still (x0.09). Pure
 * functions of the beat (every move is periodic), so there is never a phase
 * jump. Keeps gentle head travel <= 40 % of full mode by construction. The
 * raised-arm IK mode and open hands drop out entirely (the forearm flexion
 * ride survives as the fallback, docs/DANCE.md D2).
 */
function gentleScale(slow, full) {
  const out = {};
  for (const [bone, rot] of Object.entries(slow)) {
    if (typeof rot !== 'object' || !rot) continue;
    const o = {};
    for (const ax of ['x', 'y', 'z']) {
      if (Number.isFinite(rot[ax])) o[ax] = rot[ax] * GENTLE;
    }
    out[bone] = o;
  }
  for (const side of ['left', 'right']) {
    for (const part of ['UpperArm', 'LowerArm']) {
      const bone = `${side}${part}`;
      const src = full[bone];
      if (!src) continue;
      const o = {};
      for (const ax of ['x', 'y', 'z']) {
        if (Number.isFinite(src[ax])) o[ax] = src[ax] * GENTLE * 0.25;
      }
      out[bone] = o;
    }
  }
  for (const sk of ['hipsY', 'hipsX', ...GENTLE_SCALED]) {
    if (Number.isFinite(slow[sk])) out[sk] = slow[sk] * GENTLE;
  }
  // The raised-arm IK path chord-clamps its target at the 70-120 deg world
  // elbow gate, so FULL-mode world travel saturates (drive 0.5 rad lands
  // ~0.33 in the world) while the gentle forearm-ride fallback maps ~1:1.
  // Scale the gentle elbow drive a bit under GENTLE so the MEASURED world
  // ratio stays under the docs 40 % cap.
  for (const sk of ['elbowL', 'elbowR']) {
    if (Number.isFinite(slow[sk])) out[sk] = slow[sk] * GENTLE * 0.6;
  }
  // D3 (docs/DANCE.md change 3): gentle calms the ARMS, not the body.
  // Every LOWER key above landed at GENTLE (0.35); lift the hips/legs half
  // back to GENTLE_LOWER (0.7) of full so talking never stops the groove.
  const lift = GENTLE_LOWER / GENTLE;
  for (const bone of ['hips', 'spine']) {
    const rot = out[bone];
    if (!rot) continue;
    for (const ax of ['x', 'y', 'z']) {
      if (Number.isFinite(rot[ax])) rot[ax] *= lift;
    }
  }
  // kneeL/kneeR ride DIRECTLY at GENTLE_LOWER instead of the 0.35->0.7
  // lift: the lift would also double the DIP SUPPRESSION windows (dips die
  // while a bend is alive) and gentle head travel would sit above the D3
  // ratio window.
  for (const sk of ['hipsY', 'hipsX', 'hipsDrop']) {
    if (Number.isFinite(out[sk])) out[sk] *= lift;
  }
  for (const sk of ['kneeL', 'kneeR']) {
    if (Number.isFinite(out[sk])) out[sk] = out[sk] / GENTLE * GENTLE_LOWER;
  }
  // D4 (docs "Round D4" item 1): the relaxed bent-arm base layer IS the
  // gentle fallback arm pose ("and in gentle mode" — owner: hands never
  // straight). baseW/partial-fist are the pose, not an amplitude, so they
  // stay at full; the pump is arm MOTION and calms to GENTLE (<= 40 %).
  // On a raised move (armW drops out here) this is what the arms blend INTO
  // as speaking intensity fades hands_up_sway down to the base layer.
  out.baseW = 1;
  out.curlW = 1;
  out.basePumpL = (Number(slow.basePumpL) || 0) * GENTLE;
  out.basePumpR = (Number(slow.basePumpR) || 0) * GENTLE;
  return out;
}

// ── envelopes: piecewise-linear ramps toward a target (rate = 1/duration) ──

function env(target, dur) { return { v: target === undefined ? 0 : target, target: target || 0, dur }; }

function envStep(e, now) {
  if (!Number.isFinite(now)) return;
  const last = Number.isFinite(e.at) ? e.at : now;
  const dt = clamp(now - last, 0, 0.25);      // clamp: never warp after a paused tab
  e.at = Math.max(now, last);
  const step = e.dur > 0 ? dt / e.dur : 1;
  if (e.v < e.target) e.v = Math.min(e.target, e.v + step);
  else if (e.v > e.target) e.v = Math.max(e.target, e.v - step);
}

// ── public API ────────────────────────────────────────────────

/**
 * Fresh dance state. `seed` makes the move shuffle deterministic (tests);
 * the page passes a per-load random seed. `bpm` is the fixed tempo preset.
 */
export function danceState({ seed = 1, bpm = 112 } = {}) {
  const st = {
    seed: (seed >>> 0) || 1,
    prng: mulberry32((seed >>> 0) || 1),
    bpm: clamp(Number(bpm) || 112, BPM_MIN, BPM_MAX),
    on: false,
    busy: false,             // any owner (legacy view: body OR arms)
    busyReason: '',          // D3: '+'-joined names of the live owners
    status: 'idle',
    music: env(0, FADE_ONOFF),
    busyEnv: env(1, FADE_BUSY),      // legacy combined view (min of the two)
    busyBody: env(1, FADE_BUSY),     // D3: legs/hips owner (walk, sit, ...)
    busyArms: env(1, FADE_BUSY),     // D3: arms-only owner (gesture, talk, ...)
    intens: env(1, FADE_INTENSITY),
    beat: 0,
    lastNow: null,
    move: 'sway',
    nextMove: 'bob',
    moveStart: 0,
    slot: 0,                 // move slots played since this dance entered
    handsUpDue: 1,           // D3: fire within ~30 s of entering idle (1 slot)
    lastHandsUpSlot: -2,     // slot the last hands_up_sway played on
    moveBag: null,           // D2 round-robin shuffle bag (pickNext refills)
    moveBagGentle: null,     // ...and its spoken-slots-only twin
    forceMove: null,       // harness/QA pin (setMove); null = normal rotation
    stopped: true,       // fully faded out: the next setOn(true) re-enters
  };
  return st;
}

/**
 * Music is playing on her own player (`on`), at `bpm`. The first sample of a
 * fresh dance (fully stopped before) always re-enters on `sway` or `bob`.
 */
export function setOn(state, on, bpm, now) {
  // bpm <= 0 / junk = "no tempo in this command" (a bare tray toggle) —
  // keep the current tempo; any REAL number is clamped, never trusted raw.
  if (Number.isFinite(+bpm) && +bpm > 0) state.bpm = clamp(+bpm, BPM_MIN, BPM_MAX);
  on = !!on;
  if (on === state.on) return state;
  state.on = on;
  state.music.target = on ? 1 : 0;
  if (on && state.stopped) {                   // fresh entry: sway or bob
    state.beat = 0;
    state.moveStart = 0;
    state.slot = 0;
    state.handsUpDue = 1;    // D3: first hands_up_sway within ~30 s (slot 1)
    state.lastHandsUpSlot = -2;
    state.moveBag = null;    // fresh shuffle bag per dance entry
    state.moveBagGentle = null;
    state.move = state.prng() < 0.5 ? 'sway' : 'bob';
    state.nextMove = pickNext(state, state.move);
    // a harness/QA pin (setMove) survives the on-ramp label roll
    if (state.forceMove && MOVES[state.forceMove]) {
      state.move = state.nextMove = state.forceMove;
    }
  }
  void now;
  return state;
}

/** `listening|hearing|thinking|speaking` -> gentle sway; `idle` -> full.
 *  D3 (docs/DANCE.md "Round D3" 5): when a gentle period ENDS, the
 *  cadenced hands_up_sway gets pulled in — it must show up within ~30 s of
 *  returning to idle (one slot), never wait out the old due date. The D2
 *  no-immediate-repeat rule holds: the pull-in can never schedule hands_up
 *  onto the slot right after a hands_up already played. */
export function setStatus(state, status, now) {
  const was = state.status;
  state.status = String(status || 'idle');
  state.intens.target = state.status === 'idle' ? 1 : GENTLE;
  if (state.status === 'idle' && was !== 'idle' && state.on && !state.forceMove) {
    state.handsUpDue = Math.min(state.handsUpDue,
      Math.max(state.slot + 1, state.lastHandsUpSlot + 2));
  }
  void now;
  return state;
}

/**
 * HARNESS/QA ONLY (capture `?dancemove=`): pin the groove to one move —
 * no rotation, no crossfade, same envelopes. With `null` (or an unknown
 * name) the normal shuffle resumes. Production never calls this.
 */
export function setMove(state, name, now) {
  state.forceMove = MOVES[name] ? String(name) : null;
  if (state.forceMove) {
    state.move = state.forceMove;
    state.nextMove = state.forceMove;
  }
  void now;
  return state;
}

/**
 * The busy REASON string for a live owner list (docs/DANCE.md "Round D3"
 * 1): the page builds `[{name, legs}]` descriptors from its live layers
 * (director gesture, keyframe/VRMA clip, grab, sit, walk, touch reaction)
 * and this names every one that currently owns her body, so the report
 * says WHY the dance is faded. Joined with '+' (never empty when owners).
 */
export function busyReason(owners) {
  return (owners || []).map((o) => String((o && o.name) || 'owner')).join('+');
}

/**
 * D3 SPLIT busy: report the live owners (or a plain boolean, pre-D3 style —
 * a bare `true` owns the WHOLE body, exactly like pre-D3). Each owner says
 * whether it keys the LEGS (`legs: true`: walk, sit, leg grab, keyframe or
 * VRMA clip that keys hips/legs) — leg owners fade the LOWER body, every
 * owner fades the ARMS (docs/DANCE.md "Round D3" 2: an arm-only owner must
 * leave the hips/legs groove at full). `state.busyEnv` keeps the legacy
 * combined view (0 while ANY owner lives) so `weight` behaves as before.
 */
export function setBusyOwners(state, owners, now) {
  const list = Array.isArray(owners) ? owners : null;
  const anyBody = list ? list.length > 0 : !!owners;
  const legs = list ? list.some((o) => !!o && !!o.legs) : anyBody;
  state.busy = anyBody;
  state.busyReason = list && anyBody ? busyReason(list) : '';
  state.busyEnv.target = anyBody ? 0 : 1;
  state.busyBody.target = legs ? 0 : 1;
  state.busyArms.target = anyBody ? 0 : 1;
  void now;
  return state;
}

/** A gesture/keyframe/VRMA clip/grab/sit/walk owns the body: fade to 0.
 *  (boolean legacy form: owns EVERYTHING; pass an owners array for the
 *  D3 arms-vs-legs split — see setBusyOwners.) */
export function setBusy(state, busy, now, owners = undefined) {
  if (Array.isArray(busy) || (owners !== undefined && busy !== null && typeof busy === 'object')) {
    return setBusyOwners(state, Array.isArray(busy) ? busy : owners, now);
  }
  return setBusyOwners(state, !!busy, now);
}

function pickNext(state, exclude) {
  // D2: while she talks (gentle intensity) whole-arm moves are not offered
  // at all — docs: big moves are "full intensity only" — the due date
  // carries to the next full slot. Speaking slots then go entirely to the
  // small-move rotation: only ~5 spoken slots fit a 10-min window, one per
  // small move at most, and a cadence stealing them starved moves out of
  // the sim's gentle-coverage gate ("every move at full AND at gentle").
  // Gentle rotations draw a SEPARATE bag so they cover every small move in
  // ≤7 spoken slots, independent of what the idle rotation consumed.
  const gentle = state.status !== 'idle';
  if (gentle) return bagConsume(state, exclude, true);
  // D2 cadence: hands_up_sway is the signature move — it fires on a due
  // slot ("every 2nd-3rd move slot"), never twice in a row (the due date
  // always lands at least two slots ahead of the last play), and only via
  // its due slot between dues — the shuffle can't water it down.
  if (state.slot + 1 >= state.handsUpDue) {
    // No bag draw here: a cadence that BURNS the bag head resonated with
    // the refill period (6 names, due every 2-3 slots) and ate the SAME
    // small move out of every rotation (arm_pump: popped 3x, played 0x).
    // The cadence slot simply takes the turn; the bag keeps its fairness.
    return 'hands_up_sway';
  }
  // D2: round-robin SHUFFLE BAG over the other moves. The cadence takes
  // every 2nd-3rd slot; iid picks over the rest systematically starved a
  // whole move for long stretches (10-min sim coverage gate). A bag plays
  // every move once per rotation before any repeats — immediate repeats
  // are impossible.
  return bagConsume(state, exclude, false);
}

/** Pop the next bag entry (never `exclude` when another exists); refills
 *  the bag when empty. Never returns null: the bag always has 6 names.
 *  `gentle` picks draw the spoken-only rotation bag (state.moveBagGentle). */
function bagConsume(state, exclude, gentle) {
  const key = gentle ? 'moveBagGentle' : 'moveBag';
  if (!state[key] || state[key].length === 0) {
    const bag = MOVE_NAMES.filter((n) => n !== 'hands_up_sway');
    for (let i = bag.length - 1; i > 0; i--) {
      const j = Math.floor(state.prng() * (i + 1));
      const t = bag[i]; bag[i] = bag[j]; bag[j] = t;
    }
    state[key] = bag;
  }
  let k = state[key].findIndex((n) => n !== exclude);
  if (k < 0) k = 0;
  return state[key].splice(k, 1)[0];
}

/**
 * The groove frame for `now`: everything is already scaled by the combined
 * weight (on/off fade x busy fade x eased intensity) and clamped to GATES.
 * When the weight is 0 the offsets are EXACTLY zero — that is what makes
 * "returns to rest within 1.5 s of on:false" exact (the page writes the pure
 * rest pose, no residue, no per-frame accumulation possible).
 */
export function sample(state, now) {
  envStep(state.music, now);
  envStep(state.busyEnv, now);
  envStep(state.busyBody, now);
  envStep(state.busyArms, now);
  envStep(state.intens, now);

  const moving = state.on || state.music.v > 0;
  if (moving && state.lastNow != null) {
    const dt = clamp(now - state.lastNow, 0, 0.25);
    if (dt > 0 && state.music.v > 0) state.beat += dt * (state.bpm / 60);
  }
  state.lastNow = Number.isFinite(now) ? now : state.lastNow;
  if (!state.on && state.music.v <= 0) state.stopped = true;

  const wOn = Math.max(0, state.music.v) * Math.max(0, state.busyEnv.v);
  // D3: the two halves fade independently — the groove is alive while
  // EITHER half still has weight (an arm-only owner never sleeps it).
  const wBody = Math.max(0, state.music.v) * Math.max(0, state.busyBody.v);
  const wArm = Math.max(0, state.music.v) * Math.max(0, state.busyArms.v);

  // move schedule + one-beat crossfade. Every move pose is a pure function
  // of the (absolute) beat phase — all periods divide 32 — so evaluation is
  // continuous across rotations without any phase bookkeeping.
  const forced = state.forceMove && MOVES[state.forceMove] ? state.forceMove : null;
  const rel = state.beat - state.moveStart;
  if (!forced && rel >= MOVE_BEATS) {         // crossfade finished: rotate
    state.move = state.nextMove;
    state.moveStart += MOVE_BEATS;
    state.slot += 1;
    if (state.move === 'hands_up_sway') {    // reschedule 2-3 slots ahead
      state.lastHandsUpSlot = state.slot;
      state.handsUpDue = state.slot + 2 + (state.prng() < 0.5 ? 0 : 1);
    }
    state.nextMove = pickNext(state, state.move);
  }
  const relNow = state.beat - state.moveStart;
  const fadeT = !forced && relNow >= MOVE_BEATS - XFAGE_BEATS
    ? smooth((relNow - (MOVE_BEATS - XFAGE_BEATS)) / XFAGE_BEATS) : 0;
  const grooveAt = (bVal) => {
    if (forced) return decorateArmBase(MOVES[forced](bVal), bVal);
    if (fadeT <= 0) return decorateArmBase(MOVES[state.move](bVal), bVal);
    const a = decorateArmBase(MOVES[state.move](bVal), bVal);
    const c = decorateArmBase(MOVES[state.nextMove](bVal), bVal);
    const mix = poseLerp(a, c, fadeT);
    // D3: through a move switch the knees take the UNION of both moves —
    // a bend either side planned must survive the blend (the plain lerp
    // halved an outgoing bend the incoming move did not share; the D3
    // per-bar harness gate caught nearly-still-knee bars right on the
    // switch). Both moves bend ONE knee at a time on the same 2-beat
    // parity, so the union still never bends both legs at once.
    mix.kneeL = Math.max(a.kneeL || 0, c.kneeL || 0);
    mix.kneeR = Math.max(a.kneeR || 0, c.kneeR || 0);
    return mix;
  };
  let pose = grooveAt(state.beat);

  // intensity: blend the same groove toward its gentle sway (arms nearly
  // still, half frequency) as the eased intensity drops 1.0 -> 0.35
  const gentleMix = smooth((1 - state.intens.v) / (1 - GENTLE));
  // D3: the knee grid stays at FULL tempo while gentle (the half-tempo
  // b/2 groove bends a knee only every 4 real beats — per-bar gate bars
  // with 0.3 deg of travel). Union the full-phase bends at gentle level;
  // the knee-lift path normalizes GENTLE -> GENTLE_LOWER.
  const kneeFullL = pose.kneeL || 0, kneeFullR = pose.kneeR || 0;
  // D3 (docs change 3, owner "her hips/legs should always move"): the LOWER
  // half keeps the FULL-tempo groove while gentle — only the amplitude
  // calms, to GENTLE_LOWER. The half-tempo b/2 groove was the harness gate
  // failure: it doubles every sway period, so a 4-beat gate bar can sample
  // only half a cycle and per-bar hip travel collapsed to the amplitude
  // itself (measured 0.0284 m vs the 0.035 m floor on the speaking bars),
  // while knee bends landed 4 real beats apart (unioned back above).
  // Riding the whole LOWER set (pelvis/spine rotations + hipsY/hipsX/
  // hipsDrop) at full tempo ALSO preserves each move's phase relationships
  // — grading only hipsX separately made the gentle head swing 195 % of
  // full in sway, because that move's net head travel comes from the hips
  // roll and the root sway partially cancelling each other.
  const lowerRot = (r) => (r && typeof r === 'object')
    ? { x: r.x || 0, y: r.y || 0, z: r.z || 0 } : null;
  const lowerFull = {
    hips: lowerRot(pose.hips), spine: lowerRot(pose.spine),
    hipsY: pose.hipsY || 0, hipsX: pose.hipsX || 0, hipsDrop: pose.hipsDrop || 0,
  };
  if (gentleMix > 0) {
    const g = gentleScale(grooveAt(state.beat / 2), pose);
    // D3: the half-tempo gentle groove does NOT drive knees (its bends
    // land 4 real beats apart and on the opposite parity, which would
    // double-bend both legs against the one-knee rule when unioned with
    // the full grid); knees ride the full-tempo events at gentle level.
    g.kneeL = 0;
    g.kneeR = 0;
    pose = gentleMix >= 1 ? g : poseLerp(pose, g, gentleMix);
    // g's knees are zeroed, so gentleScale's knee-lift no longer applies
    // to this path — scale the union straight to the gentle lower level.
    pose.kneeL = Math.max(pose.kneeL || 0, kneeFullL * GENTLE_LOWER);
    pose.kneeR = Math.max(pose.kneeR || 0, kneeFullR * GENTLE_LOWER);
    // The lower rotations/scalars ride the full-tempo groove at GENTLE_LOWER
    // (replacing gentleScale's lifted half-tempo copies entirely).
    const kL = (1 - gentleMix) + GENTLE_LOWER * gentleMix;
    for (const key of ['hipsY', 'hipsX', 'hipsDrop']) {
      pose[key] = lowerFull[key] * kL;
    }
    for (const bone of ['hips', 'spine']) {
      const src = lowerFull[bone];
      const o = {};
      if (src) {
        for (const ax of ['x', 'y', 'z']) {
          if (Number.isFinite(src[ax]) && src[ax] !== 0) o[ax] = src[ax] * kL;
        }
      }
      // Always overwrite: an empty object means "this move has no lower
      // rotation here" and must not keep the half-tempo gentle copy.
      pose[bone] = o;
    }
  }

  if (Math.max(wBody, wArm) <= 1e-6) {
    return { weight: 0, weightLower: 0, weightUpper: 0, move: state.move,
      beat: state.beat, offsets: {}, busyReason: state.busyReason,
      hipsY: 0, hipsX: 0, elbowFlex: { left: 0, right: 0 },
      kneeFlex: { left: 0, right: 0 }, hipsDrop: 0, armMode: null, armW: 0,
      armSway: 0, armWig: { y: 0, z: 0 }, handOpen: 0,
      baseW: 0, basePump: { left: 0, right: 0 }, curlW: 0 };
  }
  pose = poseClamp(pose);
  // reported weight = the effective amplitude scale actually worn this frame
  // (on/off fade x busy fade x eased intensity — the intensity lives inside
  // the blended pose, this number keeps it visible for QA/tests)
  const weight = wOn * ((1 - gentleMix) + GENTLE * gentleMix);
  // D3 split weights: each half rides its OWN busy owner (legs owners hit
  // LOWER, any owner hits UPPER) and its own gentle term (arms -> gentle
  // ride, hips/legs stay >= GENTLE_LOWER). wBody/wArm computed up top.
  const weightLower = wBody * ((1 - gentleMix) + GENTLE_LOWER * gentleMix);
  const weightUpper = wArm * ((1 - gentleMix) + GENTLE * gentleMix);
  const offsets = {};
  for (const [bone, rot] of Object.entries(pose)) {
    if (DRIVE_SCALARS.includes(bone) || typeof rot === 'string') continue;
    const k = LOWER_BONES.has(bone) ? wBody
      : (UPPER_BONE_RE.test(bone) || bone === 'head' || bone === 'chest')
        ? wArm : wOn;
    const o = {};
    for (const ax of ['x', 'y', 'z']) {
      if (Number.isFinite(rot[ax])) o[ax] = rot[ax] * k;
    }
    if (Object.keys(o).length) offsets[bone] = o;
  }
  return {
    weight,
    weightLower,
    weightUpper,
    busyReason: state.busyReason,
    move: state.move,
    beat: state.beat,
    offsets,
    hipsY: (pose.hipsY || 0) * wBody,
    hipsX: (pose.hipsX || 0) * wBody,
    // D2 world-space drives (see the moves comment): the page resolves
    // every one of them against the MEASURED rig, never a rig Euler sign.
    elbowFlex: { left: (pose.elbowL || 0) * wArm, right: (pose.elbowR || 0) * wArm },
    kneeFlex: { left: (pose.kneeL || 0) * wBody, right: (pose.kneeR || 0) * wBody },
    hipsDrop: (pose.hipsDrop || 0) * wBody,
    armMode: ARM_MODE_MOVES.includes(pose.armMode) ? pose.armMode : null,
    armW: (pose.armW || 0) * wArm,
    armSway: (pose.armSway || 0) * wArm,
    armWig: { y: (pose.armWigY || 0) * wArm, z: (pose.armWigZ || 0) * wArm },
    handOpen: (pose.handOpen || 0) * wArm,
    // D4 base arm layer (see decorateArmBase): the page folds the elbows,
    // bands the hands hips->lower-chest and pumps them anti-phase with
    // these, and drives the partial-fist finger target from curlW.
    baseW: (pose.baseW || 0) * wArm,
    basePump: { left: (pose.basePumpL || 0) * wArm,
      right: (pose.basePumpR || 0) * wArm },
    curlW: (pose.curlW || 0) * wArm,
  };
}
