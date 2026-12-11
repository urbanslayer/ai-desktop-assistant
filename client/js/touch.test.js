// node --test client/js/touch.js — press arbitration, hit-testing and the
// pat/poke/tickle recogniser (docs/TOUCH.md). Pure module, no three needed.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import {
  hitTest, PressTracker, TouchRecogniser, TouchPostGate, PART_PRIORITY,
  GRABBABLE,
  HOLD_MS, MOVE_SLOP, RAPID_MS, bboxSeamChanged, SeamPostPolicy,
  torsoBandAt, hoverCursorFor, CURSOR_HAND, CURSOR_DRAG, CURSOR_GRAB,
  ZONE_PARTS, isZonePart, zoneReaction, resolvePickPart, zoneHubDue,
  zonePostExtras, inZoneRect,
  UPPER_CHEST_START, LOWER_WAIST_END,
} from './touch.js';

// a plausible parts map (window CSS px), non-overlapping except hand inside
// arm; the three torso bands tile the torso rect's span (TZ2: 0.3/0.7)
const PARTS = {
  head:  [180, 40, 60, 70],
  hand_l: [236, 300, 28, 28],
  hand_r: [136, 300, 28, 28],
  arm_l: [224, 180, 40, 150],
  arm_r: [136, 180, 40, 150],
  foot_l: [216, 600, 34, 30],
  foot_r: [150, 600, 34, 30],
  torso: [140, 120, 120, 200],
  upper_chest: [140, 120, 120, 60],   // top 30% of the torso span (bust)
  lower_waist: [140, 260, 120, 60],   // bottom 30% of the torso span (groin)
  hips:  [150, 320, 100, 60],
};

test('hitTest: point inside a rect hits it; small parts win over big ones', () => {
  assert.equal(hitTest(PARTS, 210, 70), 'head');
  assert.equal(hitTest(PARTS, 150, 250), 'arm_r');      // arm rect beats the torso rect under it
  assert.equal(hitTest(PARTS, 150, 310), 'hand_r');      // hand rect overlapping the torso band wins
  assert.equal(hitTest(PARTS, 200, 450), null);          // between hips and feet = empty
  assert.equal(hitTest(PARTS, 200, 350), 'hips');
  assert.equal(hitTest(null, 1, 1), null);
  assert.equal(hitTest({ head: [0, 0, 0, 0] }, 0, 0), null);  // zero-size not hittable
  for (const p of PART_PRIORITY) assert.ok(hitTest(PARTS, ...cornerOf(p)), `must hit ${p}`);
});
function cornerOf(name) {
  const [x, y, w, h] = PARTS[name];
  return [x + w / 2, y + h / 2];
}

test('press held still >= 250 ms on a limb grabs it (move -> window drag before)', () => {
  const t = new PressTracker();
  t.down(150, 310, 0);
  assert.equal(t.setPart('hand_r'), null);
  assert.equal(t.move(151, 310, 120), null);          // tiny jitter: still pending
  assert.equal(t.move(150, 311, 240), null);          // not yet 250 ms
  assert.deepEqual(t.move(150, 311, 260),
    { type: 'grab-start', part: 'hand_r', ctrl: false });
  assert.equal(t.grabbed, 'hand_r');
  const e = t.up(900);
  assert.equal(e.kind, 'grab-release');
  assert.equal(e.holdMs, 900);
});

test('press moving > 6 px within 250 ms stays a window drag forever', () => {
  const t = new PressTracker();
  t.down(150, 310, 0);
  t.setPart('hand_r');
  assert.deepEqual(t.move(170, 310, 100), { type: 'window-drag', part: 'hand_r' });
  // hmm: window-drag marker must not be emitted as an event twice; check idempotence
  assert.equal(t.move(180, 310, 150), null);
  assert.equal(t.grabbed, null);
  const e = t.up(600);
  assert.equal(e.kind, 'drag');
});

test('Ctrl+press on a limb grabs immediately, no hold needed', () => {
  const t = new PressTracker();
  t.down(210, 70, 0, { ctrl: true });
  assert.deepEqual(t.setPart('head'), { type: 'grab-start', part: 'head', ctrl: true });
  const e = t.up(40);
  assert.equal(e.kind, 'grab-release');
  assert.equal(e.holdMs, 40);
});

test('Ctrl+press on torso is nothing special', () => {
  const t = new PressTracker();
  t.down(200, 200, 0, { ctrl: true });
  assert.equal(t.setPart('torso'), null);
  assert.equal(t.up(50).kind, 'tap');       // quick ctrl tap on torso: a poke candidate
});

test('press held still on torso/hips -> hold (no grab, no reaction)', () => {
  const t = new PressTracker();
  t.down(200, 200, 0);
  t.setPart('torso');
  assert.equal(t.move(200, 201, 300), null);   // still, but torso is not grabbable
  assert.equal(t.up(700).kind, 'hold');
});

test('still press released just under 250 ms reads as a tap', () => {
  const t = new PressTracker();
  t.down(150, 310, 0);
  t.setPart('hand_r');
  const e = t.up(110);
  assert.equal(e.kind, 'tap');
  assert.equal(e.holdMs, 110);
});

test('back-and-forth press counts direction reversals', () => {
  const t = new PressTracker();
  t.down(160, 200, 0);
  t.setPart('torso');
  // go right 60, left 60, right 60, left 60 in 10 px steps
  let x = 160, ms = 16;
  for (const seq of [1, -1, 1, -1]) {
    for (let i = 0; i < 6; i++) { x += seq * 10; t.move(x, 200, ms); ms += 16; }
  }
  const e = t.up(ms);
  assert.equal(e.kind, 'stroke');
  assert.ok(e.reversals >= 3, `expected reversals, got ${e.reversals}`);
});

test('recogniser: a SINGLE head tap is a pat (HG1-B), every further tap pats again', () => {
  const r = new TouchRecogniser();
  assert.deepEqual(r.tap('head', 100), { kind: 'pat', part: 'head' });   // first tap pats
  assert.deepEqual(r.tap('head', 790), { kind: 'pat', part: 'head' });   // rapid repeat pats
  assert.deepEqual(r.tap('head', 5000), { kind: 'pat', part: 'head' });  // gap no longer matters
  r.expire(5000 + 710);                        // no-op: nothing pending to expire
  assert.deepEqual(r.tap('head', 20000), { kind: 'pat', part: 'head' });
  // the hub side stays debounced: same part+kind <= 1 per 1.5 s (gate test below)
});

test('recogniser: head still-hold >= 250 ms is still a head grab (unchanged)', () => {
  const t = new PressTracker();
  t.down(210, 70, 0);
  t.setPart('head');
  assert.equal(t.move(210, 71, 240), null);    // not yet 250 ms
  assert.deepEqual(t.move(210, 71, 260),
    { type: 'grab-start', part: 'head', ctrl: false });
  assert.equal(t.up(900).kind, 'grab-release');
});

test('recogniser: single click on body/arm = poke, never for the head', () => {
  const r = new TouchRecogniser();
  assert.deepEqual(r.tap('arm_r', 100), { kind: 'poke', part: 'arm_r' });
  assert.deepEqual(r.tap('torso', 300), { kind: 'poke', part: 'torso' });
  assert.deepEqual(r.tap('hips', 400), { kind: 'poke', part: 'hips' });
  assert.equal(r.tap(null, 500), null);
  assert.deepEqual(r.tap('head', 600), { kind: 'pat', part: 'head' });  // head taps pat, never poke
});

test('recogniser: strokes — head = pat, rapid torso = tickle, slow torso = nothing', () => {
  const r = new TouchRecogniser();
  assert.deepEqual(r.stroke('head', 900, 2), { kind: 'pat', part: 'head' });
  assert.deepEqual(r.stroke('head', 400, 3), { kind: 'pat', part: 'head' });
  assert.deepEqual(r.stroke('torso', RAPID_MS - 50, 3), { kind: 'tickle', part: 'torso' });
  assert.equal(r.stroke('torso', 1200, 3), null);    // slow torso stroke: undefined gesture
  assert.equal(r.stroke('arm_l', 300, 2), null);     // arm strokes: nothing defined
  assert.equal(r.stroke('torso', 300, 1), null);     // too few reversals
});

test('post gate: same part+kind 1.5 s; grab/release always; off mutes at the page', () => {
  let nowMs = 0;
  const g = new TouchPostGate({ now: () => nowMs });
  assert.equal(g.allow('head', 'pat'), true);
  assert.equal(g.allow('head', 'pat'), false);
  nowMs = 1400;
  assert.equal(g.allow('head', 'pat'), false);
  nowMs = 1600;
  assert.equal(g.allow('head', 'pat'), true);
  assert.equal(g.allow('head', 'poke'), true);       // different kind passes
  for (let i = 0; i < 5; i++) assert.equal(g.allow('hand_r', 'grab'), true);
  for (let i = 0; i < 5; i++) assert.equal(g.allow('hand_r', 'release'), true);
});

// ── non-roam desktop bbox seam (docs/TOUCH.md) ───────────────────────────
// The seam payload the page posts in NON-roam desktop mode must NOT need
// director.walk (bboxBody(cx) is walk-free by construction); these tests
// cover the pure posting policy the page drives it through.

const seamPayload = (over = {}) => ({
  x: 169, y: 0, w: 162, h: 537, hips_y: 311, feet_y: 511,
  parts: {
    head: [225, 104, 50, 54], hand_l: [286, 254, 45, 44], hand_r: [169, 254, 45, 44],
    arm_l: [274, 206, 55, 90], arm_r: [171, 206, 55, 90],
    foot_l: [239, 463, 52, 49], foot_r: [209, 463, 52, 49],
    torso: [215, 150, 70, 140], hips: [221, 279, 58, 65],
  },
  ...over,
});

test('bboxSeamChanged: <2 px jitter is not a change; >=2 px anywhere is', () => {
  assert.equal(bboxSeamChanged(seamPayload(), seamPayload()), false);
  assert.equal(bboxSeamChanged(seamPayload(), seamPayload({ hips_y: 312 })), false);
  assert.equal(bboxSeamChanged(seamPayload(), seamPayload({ hips_y: 313 })), true);
  assert.equal(bboxSeamChanged(seamPayload(), seamPayload({ w: 164 })), true);
  const moved = seamPayload();
  moved.parts.hand_l = [286, 256, 45, 44];              // +2 px in a part rect
  assert.equal(bboxSeamChanged(seamPayload(), moved), true);
  const grew = seamPayload();
  grew.parts.head = [225, 104, 51, 54];                 // +1 px: still quiet
  assert.equal(bboxSeamChanged(seamPayload(), grew), false);
});

test('bboxSeamChanged: unknown <-> known and added/removed parts are changes', () => {
  assert.equal(bboxSeamChanged(seamPayload(), seamPayload({ hips_y: null })), true);
  assert.equal(bboxSeamChanged(seamPayload({ hips_y: null }), seamPayload()), true);
  const noHead = seamPayload();
  delete noHead.parts.head;
  assert.equal(bboxSeamChanged(seamPayload(), noHead), true);   // part vanished
  assert.equal(bboxSeamChanged(noHead, seamPayload()), true);   // part appeared
  assert.equal(bboxSeamChanged(null, seamPayload()), true);
});

test('SeamPostPolicy: first post always; then only >=2 px moves or 1 s beats', () => {
  const p = new SeamPostPolicy({ minPx: 2, repostS: 1.0 });
  assert.equal(p.shouldPost(seamPayload(), 0.0), true);        // first sample
  assert.equal(p.shouldPost(seamPayload(), 0.1), false);       // idle: quiet
  assert.equal(p.shouldPost(seamPayload(), 0.9), false);
  assert.equal(p.shouldPost(seamPayload({ hips_y: 300 }), 0.95), true);  // drag: 11 px
  assert.equal(p.shouldPost(seamPayload({ hips_y: 300 }), 1.04), false); // settled again
  assert.equal(p.shouldPost(seamPayload({ hips_y: 300 }), 1.90), false); // 0.95 s: no
  assert.equal(p.shouldPost(seamPayload({ hips_y: 300 }), 2.01), true);  // 1 s heartbeat
  p.reset();
  assert.equal(p.shouldPost(seamPayload(), 5.0), true);        // persona swap re-posts
});

// ── TZ1 torso bands (docs/TOUCH.md round TZ1) ────────────────────────────

test('PART_PRIORITY: lower_waist beats the padded hips rect; bands precede torso', () => {
  const at = (n) => PART_PRIORITY.indexOf(n);
  assert.ok(at('lower_waist') < at('hips'),
    'the waist band must not be shadowed by the padded hips rect on hover');
  assert.ok(at('upper_chest') < at('torso'));
  assert.ok(at('lower_waist') < at('torso'));
  assert.ok(at('hips') < at('torso'));
  // the bands are disjoint, so their order among themselves is free
  assert.ok(at('upper_chest') >= 0 && at('lower_waist') >= 0);
});

test('hitTest: a padded hips rect overlapping the waist band loses to lower_waist', () => {
  const overlap = {
    hips: [100, 250, 100, 100],          // padded rect reaching into the band
    lower_waist: [120, 260, 60, 40],
  };
  assert.equal(hitTest(overlap, 130, 270), 'lower_waist');
  // outside the band rect the hips rect still answers
  assert.equal(hitTest(overlap, 110, 340), 'hips');
});

test('hitTest: the three torso bands resolve inside the torso span', () => {
  assert.equal(hitTest(PARTS, 200, 153), 'upper_chest');   // top 30% (bust)
  assert.equal(hitTest(PARTS, 200, 220), 'torso');         // middle 40%
  assert.equal(hitTest(PARTS, 200, 286), 'lower_waist');   // bottom 30% (groin)
  // the pelvis point below the band span still reads hips (only hips covers it)
  assert.equal(hitTest(PARTS, 200, 350), 'hips');
});

test('torsoBandAt: 0.3 and 0.7 boundaries, clamping, non-finite', () => {
  // the exported constants ARE the boundaries (TZ2)
  assert.equal(LOWER_WAIST_END, 0.3);
  assert.equal(UPPER_CHEST_START, 0.7);
  assert.equal(torsoBandAt(0), 'lower_waist');
  assert.equal(torsoBandAt(0.29), 'lower_waist');
  assert.equal(torsoBandAt(0.3), 'torso');                 // boundary: not <
  assert.equal(torsoBandAt(0.31), 'torso');
  assert.equal(torsoBandAt(0.5), 'torso');
  assert.equal(torsoBandAt(0.69), 'torso');
  assert.equal(torsoBandAt(0.7), 'torso');                 // boundary: not >
  assert.equal(torsoBandAt(0.71), 'upper_chest');
  assert.equal(torsoBandAt(1), 'upper_chest');
  assert.equal(torsoBandAt(-3), 'lower_waist');            // clamped low
  assert.equal(torsoBandAt(7), 'upper_chest');             // clamped high
  assert.equal(torsoBandAt(NaN), 'lower_waist');           // clamped to 0
  assert.equal(torsoBandAt(Infinity), 'upper_chest');      // clamped to 1
});

test('cursor constants (TZ1 chunk 4)', () => {
  assert.equal(CURSOR_HAND, 'pointer');   // distinct from the drag 'move'
  assert.equal(CURSOR_DRAG, 'move');
  assert.equal(CURSOR_GRAB, 'grabbing');
});

test('hoverCursorFor: part classes, grabbing override, null reset (TZ1 chunk 4)', () => {
  // hand cursor over the grabbable zones
  assert.equal(hoverCursorFor('head', false), CURSOR_HAND);
  assert.equal(hoverCursorFor('upper_chest', false), CURSOR_HAND);
  assert.equal(hoverCursorFor('lower_waist', false), CURSOR_HAND);
  // move cursor over the middle-torso drag band
  assert.equal(hoverCursorFor('torso', false), CURSOR_DRAG);
  assert.equal(hoverCursorFor('hips', false), CURSOR_DRAG);
  // everything else (and null) resets to the browser default
  assert.equal(hoverCursorFor('hand_l', false), '');
  assert.equal(hoverCursorFor('arm_r', false), '');
  assert.equal(hoverCursorFor('foot_l', false), '');
  assert.equal(hoverCursorFor(null, false), '');
  assert.equal(hoverCursorFor(undefined, false), '');
  // a drag in progress wins over every part class
  assert.equal(hoverCursorFor('head', true), CURSOR_GRAB);
  assert.equal(hoverCursorFor('torso', true), CURSOR_GRAB);
  assert.equal(hoverCursorFor(null, true), CURSOR_GRAB);
  assert.equal(hoverCursorFor('hips', 'yes'), CURSOR_GRAB);  // truthy counts
});

// ── page wiring (source scan, docs/TOUCH.md TZ1): the cursor words must
// come from the touch.js constants — no inline 'grab'/'move'/'grabbing'
// string at any style.cursor call site in index.html.
test('TZ1: index.html drives the cursor only via hoverCursorFor / CURSOR_* constants', () => {
  const src = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
  const inline = src.match(/style\.cursor\s*=\s*[^;\n]*(['"])(?:grab|move|grabbing)\1/);
  assert.equal(inline, null, `inline cursor literal found: ${inline?.[0]}`);
  // the hover path and the grab path are wired through the constants
  assert.match(src, /hoverCursorFor\(hitTest\(computeParts\(\), e\.clientX, e\.clientY\), false\)/,
    'pointermove/pointerup must compute the hover cursor via hoverCursorFor');
  assert.match(src, /style\.cursor = CURSOR_GRAB/,
    'the grab branch must set CURSOR_GRAB, not an inline string');
  assert.match(src, /import \{[^}]*hoverCursorFor[^}]*\} from '\.\/js\/touch\.js'/,
    'index.html must import hoverCursorFor from touch.js');
});

// ── TZ1 pure helpers: isZonePart / zoneReaction / resolvePickPart ────────

test('isZonePart: only upper_chest and lower_waist are reaction zones', () => {
  assert.deepEqual([...ZONE_PARTS].sort(), ['lower_waist', 'upper_chest']);
  assert.equal(isZonePart('upper_chest'), true);
  assert.equal(isZonePart('lower_waist'), true);
  for (const p of ['head', 'torso', 'hips', 'hand_l', 'hand_r', 'arm_l',
                   'arm_r', 'foot_l', 'foot_r', '', 'Torso', null, undefined]) {
    assert.equal(isZonePart(p), false, `${JSON.stringify(p)} must not be a zone`);
  }
});

test('zoneReaction: inert defaults (missing/empty/None/off/false/null) -> null', () => {
  const inert = { enabled: true, expression: null, animation: null,
                  prompt: null, speak: false, hub_event: null,
                  cooldown_ms: 2000 };
  // no config at all for the part / no zonesCfg object
  assert.deepEqual(zoneReaction({}, 'upper_chest', 'poke'), inert);
  assert.deepEqual(zoneReaction(null, 'lower_waist', 'poke'), inert);
  assert.deepEqual(zoneReaction(undefined, 'upper_chest', 'tickle'), inert);
  // every inert spelling normalises to null, for every field
  const inertValues = ['', '   ', 'None', 'NONE', 'none', 'Off', 'OFF',
    'false', 'FALSE', 'null', 'NULL', false, null, undefined];
  for (const v of inertValues) {
    const r = zoneReaction(
      { upper_chest: { expression: v, animation: v, prompt: v, hub_event: v } },
      'upper_chest', 'poke');
    assert.equal(r.expression, null, `expression ${JSON.stringify(v)}`);
    assert.equal(r.animation, null, `animation ${JSON.stringify(v)}`);
    assert.equal(r.prompt, null, `prompt ${JSON.stringify(v)}`);
    assert.equal(r.hub_event, null, `hub_event ${JSON.stringify(v)}`);
    assert.equal(r.speak, false);
  }
});

test('zoneReaction: valid strings keep their original casing (trimmed)', () => {
  const r = zoneReaction({
    lower_waist: {
      expression: 'Blush_Wide',
      animation: 'ShySway',
      prompt: '  Oh! r-really?  ',
    },
  }, 'lower_waist', 'tickle');
  assert.equal(r.expression, 'Blush_Wide');
  assert.equal(r.animation, 'ShySway');
  assert.equal(r.prompt, 'Oh! r-really?');   // trimmed, casing kept
  assert.equal(r.speak, false);
});

test('zoneReaction: speak is a bool — true plus true/on/yes strings', () => {
  const sp = (v) => zoneReaction({ upper_chest: { speak: v } },
    'upper_chest', 'poke').speak;
  assert.equal(sp(true), true);
  for (const t of ['true', 'on', 'yes', 'True', 'ON', 'YES', ' true ', 'On']) {
    assert.equal(sp(t), true, `speak ${JSON.stringify(t)} must be true`);
  }
  for (const f of [false, 'false', 'off', 'no', '', '   ', null, undefined, 0, 1]) {
    assert.equal(sp(f), false, `speak ${JSON.stringify(f)} must be false`);
  }
});

// ── R2 open reaction fields: enabled / hub_event / cooldown_ms ───────────

test('zoneReaction: enabled defaults true; false/off/no/inert spellings turn it off', () => {
  const en = (v) => zoneReaction({ upper_chest: { enabled: v } },
    'upper_chest', 'poke').enabled;
  assert.equal(en(undefined), true);            // absent -> enabled
  assert.equal(zoneReaction({}, 'upper_chest', 'poke').enabled, true);
  assert.equal(en(true), true);
  for (const t of ['true', 'on', 'yes', 'True', 'ON', ' true ']) {
    assert.equal(en(t), true, `enabled ${JSON.stringify(t)} must be true`);
  }
  for (const f of [false, 'false', 'off', 'no', 'none', 'null', '', '   ', 0]) {
    assert.equal(en(f), false, `enabled ${JSON.stringify(f)} must be false`);
  }
});

test('zoneReaction: hub_event normalises like expression (casing kept)', () => {
  const r = zoneReaction({ lower_waist: { hub_event: '  Chest_Patted  ' } },
    'lower_waist', 'poke');
  assert.equal(r.hub_event, 'Chest_Patted');
  assert.equal(zoneReaction({ lower_waist: { hub_event: 'none' } },
    'lower_waist', 'poke').hub_event, null);
});

test('zoneReaction: cooldown_ms defaults 2000; valid numbers pass through', () => {
  const cd = (v) => zoneReaction({ upper_chest: { cooldown_ms: v } },
    'upper_chest', 'poke').cooldown_ms;
  assert.equal(cd(undefined), 2000);
  assert.equal(zoneReaction({}, 'upper_chest', 'poke').cooldown_ms, 2000);
  assert.equal(cd(500), 500);
  assert.equal(cd('1200'), 1200);
  assert.equal(cd(0), 0);                       // explicit 0 is valid
  for (const bad of [null, '', '   ', 'abc', -5, NaN, Infinity]) {
    assert.equal(cd(bad), 2000, `cooldown ${JSON.stringify(bad)} -> 2000`);
  }
});

test('zoneHubDue: first touch fires; inside the window it does not; after it does', () => {
  const map = {};
  // first touch on a zone is always due and stamps the map
  assert.equal(zoneHubDue(map, 'upper_chest', 1000, 2000), true);
  assert.equal(map.upper_chest, 1000);
  // second touch INSIDE the window: not due, map untouched
  assert.equal(zoneHubDue(map, 'upper_chest', 2500, 2000), false);
  assert.equal(map.upper_chest, 1000);
  // exactly at the window edge: due again (>= cooldown), re-stamped
  assert.equal(zoneHubDue(map, 'upper_chest', 3000, 2000), true);
  assert.equal(map.upper_chest, 3000);
  // zones are independent: lower_waist has its own clock
  assert.equal(zoneHubDue(map, 'lower_waist', 3000, 2000), true);
  assert.equal(zoneHubDue(map, 'lower_waist', 3500, 2000), false);
});

test('zoneHubDue: cooldown 0 always fires; invalid cooldown falls back to 2000', () => {
  const map = {};
  // cooldown 0: every touch is due, even at the same millisecond
  assert.equal(zoneHubDue(map, 'upper_chest', 500, 0), true);
  assert.equal(zoneHubDue(map, 'upper_chest', 500, 0), true);
  assert.equal(zoneHubDue(map, 'upper_chest', 500, 0), true);
  // invalid cooldowns fall back to the zoneReaction default (2000 ms)
  for (const bad of [undefined, null, 'abc', -5, NaN, Infinity]) {
    const m = {};
    assert.equal(zoneHubDue(m, 'upper_chest', 100, bad), true,
      `cooldown ${String(bad)}: first touch due`);
    assert.equal(zoneHubDue(m, 'upper_chest', 2099, bad), false,
      `cooldown ${String(bad)}: inside 2000 ms window`);
    assert.equal(zoneHubDue(m, 'upper_chest', 2100, bad), true,
      `cooldown ${String(bad)}: at the window edge`);
  }
});

test('zoneReaction: non-zone parts return null; kind is irrelevant today', () => {
  const cfg = {
    upper_chest: { expression: 'A', animation: 'B', prompt: 'C', speak: true },
    lower_waist: { expression: 'D', animation: 'E', prompt: 'F', speak: false },
  };
  for (const kind of ['poke', 'pat', 'tickle']) {
    assert.equal(zoneReaction(cfg, 'torso', kind), null);
    assert.equal(zoneReaction(cfg, 'hips', kind), null);
    assert.equal(zoneReaction(cfg, 'head', kind), null);
    assert.equal(zoneReaction(cfg, null, kind), null);
    assert.equal(zoneReaction(cfg, undefined, kind), null);
    // zone parts resolve the same config for every kind
    assert.deepEqual(zoneReaction(cfg, 'upper_chest', kind),
      { enabled: true, expression: 'A', animation: 'B', prompt: 'C',
        speak: true, hub_event: null, cooldown_ms: 2000 });
    assert.deepEqual(zoneReaction(cfg, 'lower_waist', kind),
      { enabled: true, expression: 'D', animation: 'E', prompt: 'F',
        speak: false, hub_event: null, cooldown_ms: 2000 });
  }
});

test('resolvePickPart: torso+band remaps to the band; other hits pass through', () => {
  // torso ray hits carry the axial band — that IS the part to act on
  assert.equal(resolvePickPart({ part: 'torso', band: 'upper_chest' }, null, 0, 0),
    'upper_chest');
  assert.equal(resolvePickPart({ part: 'torso', band: 'lower_waist' }, null, 0, 0),
    'lower_waist');
  assert.equal(resolvePickPart({ part: 'torso', band: 'torso' }, null, 0, 0),
    'torso');
  // a torso hit without a band (defensive) stays 'torso'
  assert.equal(resolvePickPart({ part: 'torso' }, null, 0, 0), 'torso');
  // non-torso ray hits pass through untouched, band or no band
  assert.equal(resolvePickPart({ part: 'head' }, null, 0, 0), 'head');
  assert.equal(resolvePickPart({ part: 'hand_l', band: undefined }, null, 0, 0),
    'hand_l');
  assert.equal(resolvePickPart({ part: 'hips', band: 'torso' }, null, 0, 0),
    'hips');   // band only remaps torso hits
});

test('resolvePickPart: no ray hit falls back to the 2D hitTest', () => {
  assert.equal(resolvePickPart(null, PARTS, 210, 70), 'head');
  assert.equal(resolvePickPart(undefined, PARTS, 200, 153), 'upper_chest');
  assert.equal(resolvePickPart(null, PARTS, 200, 286), 'lower_waist');
  assert.equal(resolvePickPart(null, PARTS, 5, 5), null);   // empty space
  assert.equal(resolvePickPart(null, null, 5, 5), null);    // no rects either
});

// ── R3 post rule: enabled zones always post with speak; disabled never ────

test('zonePostExtras: non-zone parts post unconditionally, no speak key', () => {
  // zr null = a non-zone part: the pre-R3 unconditional post (TZ1)
  assert.deepEqual(zonePostExtras(null, false, 'tap'), {});
  assert.deepEqual(zonePostExtras(null, false, 'stroke', 3), { strokes: 3 });
  // ...and speak never rides them, however hubDue looks
  assert.deepEqual(zonePostExtras(null, true, 'tap'), {});
});

test('zonePostExtras: an ENABLED zone ALWAYS posts, carrying speak', () => {
  const zr = (over = {}) => zoneReaction({ upper_chest: over },
    'upper_chest', 'poke');
  // speak false: still posts — speak no longer gates the post (R3)
  assert.deepEqual(zonePostExtras(zr({ speak: false }), false, 'tap'),
    { speak: false });
  // speak true rides too
  assert.deepEqual(zonePostExtras(zr({ speak: true }), false, 'tap'),
    { speak: true });
  // hub_event folds in ONLY when the cooldown is due
  const withEvent = zr({ speak: false, hub_event: 'Chest_Patted' });
  assert.deepEqual(zonePostExtras(withEvent, false, 'tap'), { speak: false });
  assert.deepEqual(zonePostExtras(withEvent, true, 'tap'),
    { speak: false, hub_event: 'Chest_Patted' });
  // strokes ride a zone stroke too (defensive: the recogniser never strokes
  // a zone today, but the rule must not drop the count if it ever does)
  assert.deepEqual(zonePostExtras(zr(), false, 'stroke', 2),
    { speak: false, strokes: 2 });
});

test('zonePostExtras: a DISABLED zone never posts -> null', () => {
  const zr = zoneReaction({ upper_chest: { enabled: false,
                                           hub_event: 'Chest_Patted' } },
    'upper_chest', 'poke');
  assert.equal(zr.enabled, false);
  assert.equal(zonePostExtras(zr, false, 'tap'), null);
  assert.equal(zonePostExtras(zr, true, 'tap'), null);      // even when due
  assert.equal(zonePostExtras(zr, true, 'stroke', 2), null);
});

test('R3: a still hold >= 250 ms on a zone ends as press-end kind hold', () => {
  // zones are NOT in GRABBABLE (touch.js): the hold never grabs, and the
  // press ends as a plain 'hold' — no recogniser event, no post.
  assert.equal(GRABBABLE.has('upper_chest'), false);
  assert.equal(GRABBABLE.has('lower_waist'), false);
  const t = new PressTracker();
  t.down(200, 150, 0);
  t.setPart('upper_chest');
  assert.equal(t.move(201, 150, 100), null);     // tiny jitter: still deciding
  assert.equal(t.move(200, 150, 260), null);     // still past HOLD_MS: no grab
  const end = t.up(300);
  assert.equal(end.type, 'press-end');
  assert.equal(end.kind, 'hold');
  assert.equal(end.part, 'upper_chest');
  // a quick zone tap IS a tap -> the recogniser reads it as a poke
  const t2 = new PressTracker();
  t2.down(200, 290, 0);
  t2.setPart('lower_waist');
  const tapEnd = t2.up(120);
  assert.equal(tapEnd.kind, 'tap');
  const ev = new TouchRecogniser().tap(tapEnd.part, 120);
  assert.deepEqual(ev, { kind: 'poke', part: 'lower_waist' });
});

test('R3: index.html posts via zonePostExtras — no speak gate left', () => {
  const src = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
  // the pure helper drives the post decision ...
  assert.match(src, /zonePostExtras\(zr, hubDue, end\.kind, end\.reversals\)/);
  assert.match(src, /import \{[^}]*zonePostExtras[^}]*\} from '\.\/js\/touch\.js'/,
    'index.html must import zonePostExtras from touch.js');
  // ... and the old R2 gate (enabled && (speak || hubDue)) is gone
  assert.equal(src.match(/zr\.enabled && \(zr\.speak \|\| hubDue\)/), null,
    'the speak gate must no longer decide whether a zone posts');
  // the cooldown stamp restore survives the refactor
  assert.match(src, /zoneHubRestore\(_zoneHubLast, ev\.part, prevHub\)/);
});

// ── R6: the page's pick must agree with the desk's zone rects ────────────
// The desk arbiter (riko/touch_desk.py interactive_at/zone_at) lets a
// groin press through on the posted lower_waist rect; the page used to
// resolve it to 'hips' (the pelvis/upper-leg capsules win the raycast),
// so the zone never fired. inZoneRect + the resolvePickPart zone override
// make both sides agree.

test('inZoneRect: inclusive containment on the two zone rects only', () => {
  assert.equal(inZoneRect(PARTS, 200, 286), 'lower_waist');   // inside
  assert.equal(inZoneRect(PARTS, 200, 153), 'upper_chest');   // inside
  assert.equal(inZoneRect(PARTS, 200, 220), null);            // torso band: no zone
  assert.equal(inZoneRect(PARTS, 200, 350), null);            // hips rect: not a zone
  assert.equal(inZoneRect(PARTS, 5, 5), null);                // empty space
  assert.equal(inZoneRect(null, 200, 286), null);             // no parts
  assert.equal(inZoneRect(undefined, 200, 286), null);
  assert.equal(inZoneRect({}, 200, 286), null);               // no rects
  // zero-size rect is not hittable (same rule as hitTest)
  assert.equal(inZoneRect({ lower_waist: [0, 0, 0, 0] }, 0, 0), null);
  // junk rect shapes are skipped, never thrown
  assert.equal(inZoneRect({ lower_waist: [1, 2] }, 1, 2), null);
});

test('inZoneRect: inclusive edges — right/bottom edge counts', () => {
  const [rx, ry, rw, rh] = PARTS.lower_waist;   // [140, 260, 120, 60]
  assert.equal(inZoneRect(PARTS, rx, ry), 'lower_waist');             // corner
  assert.equal(inZoneRect(PARTS, rx + rw, ry + rh / 2), 'lower_waist'); // right edge
  assert.equal(inZoneRect(PARTS, rx + rw / 2, ry + rh), 'lower_waist'); // bottom edge
  assert.equal(inZoneRect(PARTS, rx + rw + 1, ry + rh / 2), null);    // 1 px past
  assert.equal(inZoneRect(PARTS, rx + rw / 2, ry + rh + 1), null);
});

test('inZoneRect: both rects contain the point -> upper_chest (documented order)', () => {
  const overlap = {
    upper_chest: [100, 100, 80, 80],
    lower_waist: [140, 140, 80, 80],   // overlaps upper_chest at 140..180
  };
  assert.equal(inZoneRect(overlap, 150, 150), 'upper_chest');
});

test('R6: hips ray inside the lower_waist rect resolves to lower_waist', () => {
  // the live bug: the pelvis/upper-leg capsules ('hips') won over the rects
  assert.equal(resolvePickPart({ part: 'hips' }, PARTS, 200, 286), 'lower_waist');
  // a band on the hips hit changes nothing — the zone test is band-free
  assert.equal(resolvePickPart({ part: 'hips', band: 'torso' }, PARTS, 200, 286),
    'lower_waist');
});

test('R6: hips ray outside every zone rect stays hips (thigh below the rect)', () => {
  assert.equal(resolvePickPart({ part: 'hips' }, PARTS, 200, 350), 'hips');
});

test('R6: hips ray inside lower_waist AND an overlapping hand_l rect -> lower_waist', () => {
  // regression for using hitTest here: hand_l [236,300,28,28] overlaps the
  // lower_waist rect and would win hitTest (PART_PRIORITY), but the zone
  // rects are what the desk arbitrates on
  assert.equal(hitTest(PARTS, 240, 310), 'hand_l');
  assert.equal(resolvePickPart({ part: 'hips' }, PARTS, 240, 310), 'lower_waist');
});

test('R6: torso ray band inside a zone rect acts on the zone', () => {
  assert.equal(resolvePickPart({ part: 'torso', band: 'torso' }, PARTS, 200, 286),
    'lower_waist');
  assert.equal(resolvePickPart({ part: 'torso', band: 'torso' }, PARTS, 200, 153),
    'upper_chest');
});

test('R6: torso band outside every zone rect keeps the band (unchanged)', () => {
  // (200, 350) is inside the hips rect, outside both zone rects
  assert.equal(resolvePickPart({ part: 'torso', band: 'lower_waist' }, PARTS, 200, 350),
    'lower_waist');
  assert.equal(resolvePickPart({ part: 'torso', band: 'upper_chest' }, PARTS, 200, 350),
    'upper_chest');
});

test('R6: hips ray with parts null / lacking lower_waist stays hips', () => {
  assert.equal(resolvePickPart({ part: 'hips' }, null, 200, 286), 'hips');
  const noZone = { hips: [150, 320, 100, 60], torso: [140, 120, 120, 200] };
  assert.equal(resolvePickPart({ part: 'hips' }, noZone, 200, 286), 'hips');
});

test('R6: limb rays are untouched by the zone rects', () => {
  assert.equal(resolvePickPart({ part: 'head' }, PARTS, 200, 153), 'head');
  assert.equal(resolvePickPart({ part: 'hand_l' }, PARTS, 240, 310), 'hand_l');
  assert.equal(resolvePickPart({ part: 'foot_r' }, PARTS, 160, 610), 'foot_r');
});

test('R6: no ray -> hitTest unchanged (zones still answer via PART_PRIORITY)', () => {
  assert.equal(resolvePickPart(null, PARTS, 200, 286), 'lower_waist');
  assert.equal(resolvePickPart(null, PARTS, 200, 153), 'upper_chest');
  assert.equal(resolvePickPart(null, PARTS, 200, 350), 'hips');
});

test('R6: index.html resolves picks via resolvePickPart — no ad-hoc hips remap', () => {
  const src = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
  // both pick call sites go through the pure helper ...
  assert.match(src, /resolvePickPart\(_hitRay, _hp, e\.clientX, e\.clientY\)/,
    'pointerdown must resolve via resolvePickPart');
  assert.match(src, /resolvePickPart\(ray, computeParts\(\), x, y\)/,
    'window.rikoPick must resolve via resolvePickPart');
  // ... and neither site remaps 'hips' ad hoc around it
  assert.equal(src.match(/_hit\s*===\s*'hips'|'hips'\s*===\s*_hit/), null,
    'no ad-hoc _hit === hips remap');
  assert.equal(src.match(/rayPart\s*===\s*'hips'|ray\.part\s*===\s*'hips'/), null,
    'no ad-hoc ray-part hips remap');
  // rikoPick exposes the raw capsule part and the ray+rect via
  assert.match(src, /rayPart: ray\?\.part \?\? null/);
  assert.match(src, /'ray\+rect'/);
  // the pointerdown CAPTURE log carries the raw ray part
  assert.match(src, /ray=\$\{_hitRay\?\.part \?\? '-'\}/);
});
