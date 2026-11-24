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

/** Fixed-tempo config bounds (docs/DANCE.md "Fixed tempo"). */
export const BPM_MIN = 70, BPM_MAX = 160;

/**
 * Per-frame limits relative to the rest pose (radians / metres). These are
 * the docs/DANCE.md gates with a small inside margin (head gate 0.25 -> 0.22)
 * so the motion.js gaze/sway layers riding on top still land inside the
 * contract envelope. `neck` never appears in offsets at all.
 */
export const GATES = {
  head:   { x: [-0.15, 0.16], y: [-0.22, 0.22], z: [-0.11, 0.11] },
  hips:   { y: [-0.24, 0.24], z: [-0.11, 0.11], x: [-0.05, 0.05] },
  spine:  { x: [-0.07, 0.07], y: [-0.07, 0.07], z: [-0.07, 0.07] },
  chest:  { x: [-0.045, 0.045], y: [-0.045, 0.045], z: [-0.045, 0.045] },
  upperArm: { x: [-0.40, 0.40], y: [-0.28, 0.28], z: [-0.28, 0.28] },
  lowerArm: { x: [-1.0, 0.3], y: [-0.3, 0.3], z: [-0.3, 0.3] },
  hipsY: [-0.04, 0],          // dip: never above rest
  hipsX: [-0.03, 0.03],       // side shift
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

/** sway — weight shift side to side every two beats, opposite head tilt,
 *  with one knee dip per shift: DANCE.md's visibility gate (head moves
 *  >= 2 % of standing height peak-to-peak per bar at intensity 1.0) must
 *  hold for EVERY move, and a pure roll/shift tilts the column sideways —
 *  it barely moves the head in Y. The dip (inside the -0.04 m hipsY gate)
 *  is what makes even `sway` read as dancing from the front. */
function swayPose(b) {
  const s = Math.sin(TAU * b / 2);           // full cycle every 2 beats
  return {
    hips: { z: 0.10 * s }, hipsX: 0.022 * s,
    spine: { z: 0.03 * s },
    head: { z: -0.06 * s, y: -0.04 * s },    // counter-tilt, eases into the shift
    leftUpperArm: { x: 0.04 * s }, rightUpperArm: { x: -0.04 * s },
    hipsY: -0.034 * dip(b / 2),              // dip lands after each weight shift
  };
}

/** bob — knees bounce on every beat (the page bends them via the leg IK). */
function bobPose(b) {
  const d = dip(b);
  return {
    hips: { x: 0.03 * d },                   // small forward lean with the knees
    spine: { x: 0.045 * d },
    chest: { x: -0.03 * d },                 // keep the head's horizon
    head: { x: -0.02 * d },
    hipsY: -0.038 * d,
  };
}

/** shoulder_bounce — shoulders/upper arms pop alternately, hands loose. */
function shoulderBouncePose(b) {
  const s = Math.sin(TAU * b);               // alternates every beat
  return {
    leftUpperArm: { z: -0.16 * Math.max(0, s), x: 0.05 * s },
    rightUpperArm: { z: -0.16 * Math.max(0, -s), x: -0.05 * s },
    spine: { z: 0.025 * s }, chest: { z: 0.025 * -s },
    hips: { z: 0.04 * s },
    head: { z: -0.03 * s, x: -0.03 * dip(b) },
    hipsY: -0.035 * dip(b),                  // head travels >= 2% of height
  };
}

/** hip_twist — small hips yaw on the half-bar with a quadrature weight
 *  shift (roll + side lean), arms swing opposite. The roll/shift is what
 *  makes the HEAD travel (a pure yaw turns a column whose head sits on the
 *  axis — visible face turn, almost no head movement). */
function hipTwistPose(b) {
  const s = Math.sin(TAU * b / 2), c = Math.cos(TAU * b / 2);
  return {
    hips: { y: 0.20 * s, z: 0.07 * c }, hipsX: 0.018 * s,
    spine: { y: -0.05 * s },
    head: { y: -0.08 * s, z: -0.04 * c },    // looks slightly against the twist
    leftUpperArm: { x: -0.10 * s }, rightUpperArm: { x: -0.10 * s },
    hipsY: -0.030 * dip(b),                  // beat bounce (visibility gate)
  };
}

/** arm_pump — bent forearms, small alternating pumps, light bob. */
function armPumpPose(b) {
  const s = Math.sin(TAU * b);               // left on the beat, right between
  return {
    leftUpperArm: { x: -0.12 - 0.08 * Math.max(0, s) },
    rightUpperArm: { x: -0.12 - 0.08 * Math.max(0, -s) },
    leftLowerArm: { x: -0.55 - 0.20 * Math.max(0, s) },
    rightLowerArm: { x: -0.55 - 0.20 * Math.max(0, -s) },
    spine: { x: -0.02 * s },
    hips: { x: 0.02 * dip(b) },
    head: { x: -0.03 * dip(b), y: 0.04 * Math.sin(TAU * b / 4) },
    hipsY: -0.035 * dip(b),                  // light bob (head >= 2% travel too)
  };
}

/** head_nod — nods on the beat over a slow sway (the "gentle" vocabulary). */
function headNodPose(b) {
  const s = Math.sin(TAU * b);
  return {
    head: { x: 0.09 * s, y: 0.05 * Math.sin(TAU * b / 4) },
    hips: { z: 0.06 * Math.sin(TAU * b / 2) },
    hipsX: 0.012 * Math.sin(TAU * b / 2),
    spine: { z: 0.02 * Math.sin(TAU * b / 2) },
    leftUpperArm: { x: 0.05 * s }, rightUpperArm: { x: -0.05 * s },
    hipsY: -0.030 * dip(b),                  // knee bounce under the nod (visibility gate)
  };
}

/** name -> pose fn. The first entry must stay `sway` (entry-move pick). */
export const MOVES = {
  sway: swayPose,
  bob: bobPose,
  shoulder_bounce: shoulderBouncePose,
  hip_twist: hipTwistPose,
  arm_pump: armPumpPose,
  head_nod: headNodPose,
};
export const MOVE_NAMES = Object.keys(MOVES);

// ── pose algebra (plain dicts; every bone optional, every axis optional) ──

function poseScale(p, k, armK = k) {
  const out = {};
  for (const [bone, rot] of Object.entries(p)) {
    if (typeof rot !== 'object' || !rot) continue;
    const arm = /UpperArm|LowerArm/.test(bone);
    const kk = arm ? armK : k;
    const o = {};
    for (const ax of ['x', 'y', 'z']) {
      if (Number.isFinite(rot[ax])) o[ax] = rot[ax] * kk;
    }
    out[bone] = o;
  }
  if (Number.isFinite(p.hipsY)) out.hipsY = p.hipsY * k;
  if (Number.isFinite(p.hipsX)) out.hipsX = p.hipsX * k;
  return out;
}

function poseLerp(a, b, t) {
  if (t <= 0) return a;
  if (t >= 1) return b;
  const out = {};
  const bones = new Set([...Object.keys(a), ...Object.keys(b)]);
  for (const bone of bones) {
    if (bone === 'hipsY' || bone === 'hipsX') {
      const av = a[bone] || 0, bv = b[bone] || 0;
      if (av || bv) out[bone] = lerp(av, bv, t);
      continue;
    }
    const pa = a[bone] || {}, pb = b[bone] || {};
    const o = {};
    for (const ax of ['x', 'y', 'z']) {
      const v = lerp(pa[ax] || 0, pb[ax] || 0, t);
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
    if (bone === 'hipsY') { out.hipsY = clamp(rot, GATES.hipsY[0], GATES.hipsY[1]); continue; }
    if (bone === 'hipsX') { out.hipsX = clamp(rot, GATES.hipsX[0], GATES.hipsX[1]); continue; }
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

/**
 * The "gentle sway" version of the current groove (status listening/hearing/
 * thinking/speaking): same vocabulary at 0.35 amplitude and HALF the temporal
 * frequency (bounces read as slow sways), arms nearly still (x0.09). Pure
 * functions of the beat (every move is periodic), so there is never a phase
 * jump. Keeps gentle head travel <= 40 % of full mode by construction.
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
  if (Number.isFinite(slow.hipsY)) out.hipsY = slow.hipsY * GENTLE;
  if (Number.isFinite(slow.hipsX)) out.hipsX = slow.hipsX * GENTLE;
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
    busy: false,
    status: 'idle',
    music: env(0, FADE_ONOFF),
    busyEnv: env(1, FADE_BUSY),
    intens: env(1, FADE_INTENSITY),
    beat: 0,
    lastNow: null,
    move: 'sway',
    nextMove: 'bob',
    moveStart: 0,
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

/** `listening|hearing|thinking|speaking` -> gentle sway; `idle` -> full. */
export function setStatus(state, status, now) {
  state.status = String(status || 'idle');
  state.intens.target = state.status === 'idle' ? 1 : GENTLE;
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

/** A gesture/keyframe/VRMA clip/grab/sit/walk owns the body: fade to 0. */
export function setBusy(state, busy, now) {
  state.busy = !!busy;
  state.busyEnv.target = state.busy ? 0 : 1;
  void now;
  return state;
}

function pickNext(state, exclude) {
  const names = MOVE_NAMES.filter((n) => n !== exclude);
  return names[Math.floor(state.prng() * names.length) % names.length];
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
  envStep(state.intens, now);

  const moving = state.on || state.music.v > 0;
  if (moving && state.lastNow != null) {
    const dt = clamp(now - state.lastNow, 0, 0.25);
    if (dt > 0 && state.music.v > 0) state.beat += dt * (state.bpm / 60);
  }
  state.lastNow = Number.isFinite(now) ? now : state.lastNow;
  if (!state.on && state.music.v <= 0) state.stopped = true;

  const wOn = Math.max(0, state.music.v) * Math.max(0, state.busyEnv.v);

  // move schedule + one-beat crossfade. Every move pose is a pure function
  // of the (absolute) beat phase — all periods divide 32 — so evaluation is
  // continuous across rotations without any phase bookkeeping.
  const forced = state.forceMove && MOVES[state.forceMove] ? state.forceMove : null;
  const rel = state.beat - state.moveStart;
  if (!forced && rel >= MOVE_BEATS) {         // crossfade finished: rotate
    state.move = state.nextMove;
    state.moveStart += MOVE_BEATS;
    state.nextMove = pickNext(state, state.move);
  }
  const relNow = state.beat - state.moveStart;
  const fadeT = !forced && relNow >= MOVE_BEATS - XFAGE_BEATS
    ? smooth((relNow - (MOVE_BEATS - XFAGE_BEATS)) / XFAGE_BEATS) : 0;
  const grooveAt = (bVal) => forced
    ? MOVES[forced](bVal)
    : fadeT > 0
      ? poseLerp(MOVES[state.move](bVal), MOVES[state.nextMove](bVal), fadeT)
      : MOVES[state.move](bVal);
  let pose = grooveAt(state.beat);

  // intensity: blend the same groove toward its gentle sway (arms nearly
  // still, half frequency) as the eased intensity drops 1.0 -> 0.35
  const gentleMix = smooth((1 - state.intens.v) / (1 - GENTLE));
  if (gentleMix > 0) {
    const g = gentleScale(grooveAt(state.beat / 2), pose);
    pose = gentleMix >= 1 ? g : poseLerp(pose, g, gentleMix);
  }

  if (wOn <= 1e-6) {
    return { weight: 0, move: state.move, beat: state.beat, offsets: {}, hipsY: 0, hipsX: 0 };
  }
  pose = poseClamp(pose);
  // reported weight = the effective amplitude scale actually worn this frame
  // (on/off fade x busy fade x eased intensity — the intensity lives inside
  // the blended pose, this number keeps it visible for QA/tests)
  const weight = wOn * ((1 - gentleMix) + GENTLE * gentleMix);
  const offsets = {};
  for (const [bone, rot] of Object.entries(pose)) {
    if (bone === 'hipsY' || bone === 'hipsX') continue;
    const o = {};
    for (const ax of ['x', 'y', 'z']) {
      if (Number.isFinite(rot[ax])) o[ax] = rot[ax] * wOn;
    }
    if (Object.keys(o).length) offsets[bone] = o;
  }
  return {
    weight,
    move: state.move,
    beat: state.beat,
    offsets,
    hipsY: (pose.hipsY || 0) * wOn,
    hipsX: (pose.hipsX || 0) * wOn,
  };
}
