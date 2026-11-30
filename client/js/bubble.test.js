import { test } from 'node:test';
import assert from 'node:assert/strict';
import { placeBubble, overlapArea, BubbleTracker } from './bubble.js';

// A typical desktop window (character_config.yaml desktop.width/height).
const VIEW = { w: 420, h: 680 };
// Sample rig at scale 1.0 in that window (measured, see the bubble QA work):
// head band ~ y 150..215, face (eyes..chin) ~ 165..205, torso band ~ 215..330.
const HEAD = { x: 160, y: 150, w: 100, h: 65 };
const FACE = { x: 172, y: 165, w: 76, h: 40 };
const BODY = { x: 140, y: 215, w: 140, h: 115 };
const SHORT = { w: 340, h: 55 };      // one line
const MED = { w: 340, h: 110 };       // 3-4 lines
const LONG = { w: 340, h: 400 };      // overflowing text

const base = (over = {}) => ({
  headRect: HEAD, faceRect: FACE, bodyRect: BODY,
  view: VIEW, bubble: SHORT, ...over,
});

test('above fits: centred on the head, bottom >= gap above head top', () => {
  const p = placeBubble(base({ bubble: SHORT }));
  assert.equal(p.mode, 'above');
  assert.ok(p.y + p.h <= HEAD.y - 8 + 0.001, 'bottom clears the head top');
  assert.ok(Math.abs((p.x + p.w / 2) - (HEAD.x + HEAD.w / 2)) < 0.001, 'centred on head');
  assert.equal(p.tail.side, 'down');
  assert.equal(overlapArea({ x: p.x, y: p.y, w: p.w, h: p.h }, FACE), 0);
});

test('above does not fit -> body below the chin, never over the face', () => {
  // head pushed to the top of the window: no room above it
  const p = placeBubble(base({ headRect: { x: 160, y: 30, w: 100, h: 65 },
                               faceRect: { x: 172, y: 45, w: 76, h: 40 },
                               bubble: MED }));
  assert.equal(p.mode, 'body');
  assert.ok(p.y >= 45 + 40, 'top edge is below the chin');
  assert.equal(overlapArea({ x: p.x, y: p.y, w: p.w, h: p.h },
                            { x: 172, y: 45, w: 76, h: 40 }), 0);
  assert.equal(p.tail.side, 'up');
  assert.ok(p.y + p.h <= BODY.y + BODY.h, 'stays above the hips');
});

test('tiny window: neither above nor body fits -> top (old behaviour)', () => {
  // head at the very top (no room above), torso band cut off by the short
  // window (no room below the chin either)
  const p = placeBubble(base({
    view: { w: 200, h: 120 }, bubble: MED,
    headRect: { x: 60, y: 20, w: 80, h: 55 },
    faceRect: { x: 70, y: 35, w: 60, h: 35 },
    bodyRect: { x: 50, y: 75, w: 100, h: 255 },
  }));
  assert.equal(p.mode, 'top');
  assert.equal(p.y, 8);
  assert.ok(p.h <= 120 * 0.32 + 0.001);
});

test('clamping: head at the window edge keeps the bubble inside with margins', () => {
  for (const headX of [-60, 400]) {
    const p = placeBubble(base({ headRect: { x: headX, y: 150, w: 100, h: 65 } }));
    assert.equal(p.mode, 'above');
    assert.ok(p.x >= 8 - 0.001 && p.x + p.w <= VIEW.w - 8 + 0.001,
      `inside window with margins (headX=${headX}): ${p.x}+${p.w}`);
  }
  // narrow window forces the bubble width down, still inside
  const p = placeBubble(base({ view: { w: 150, h: 680 }, bubble: { w: 340, h: 55 } }));
  assert.equal(p.mode, 'above');
  assert.ok(p.x >= 8 - 0.001 && p.x + p.w <= 150 - 8 + 0.001);
});

test('face never overlapped across a sweep of head positions (above/body)', () => {
  for (let headY = 0; headY < 600; headY += 10) {
    const headRect = { x: 160, y: headY, w: 100, h: 65 };
    const faceRect = { x: 172, y: headY + 15, w: 76, h: 40 };
    const bodyRect = { x: 140, y: headY + 65, w: 140, h: 115 };
    const p = placeBubble(base({ headRect, faceRect, bodyRect, bubble: MED }));
    assert.ok(['above', 'body', 'top'].includes(p.mode));
    if (p.mode === 'above' || p.mode === 'body') {
      assert.equal(overlapArea({ x: p.x, y: p.y, w: p.w, h: p.h }, faceRect), 0,
        `mode=${p.mode} headY=${headY}`);
    }
    // always fully inside the canvas
    assert.ok(p.x >= 0 && p.y >= 0 && p.x + p.w <= VIEW.w && p.y + p.h <= VIEW.h,
      `inside canvas mode=${p.mode} headY=${headY}`);
  }
});

test('long text in above mode: capped at the available space (caller scrolls)', () => {
  const p = placeBubble(base({ bubble: LONG }));
  assert.equal(p.mode, 'above');
  assert.ok(p.h <= p.maxH + 0.001);
  assert.ok(p.maxH <= HEAD.y - 8 - 8 + 0.001);
});

test('force: infeasible mode reports none (feeds the page fallback chain)', () => {
  const p = placeBubble(base({ headRect: { x: 160, y: 20, w: 100, h: 65 }, force: 'above' }));
  assert.equal(p.mode, 'none');
});

test('top-left/bottom-right rect shapes both accepted', () => {
  const a = placeBubble(base({ headRect: { top: 150, bottom: 215, left: 160, right: 260 },
                               faceRect: { top: 165, bottom: 205, left: 172, right: 248 },
                               bodyRect: { top: 215, bottom: 330, left: 140, right: 280 } }));
  const b = placeBubble(base());
  assert.deepEqual(a, b);
});

// ── BubbleTracker: hysteresis + low-pass ──────────────────────────────
const modes = (above, body) => ({ modes: { ...(above ? { above } : {}), ...(body ? { body } : {}) } });
const A = { mode: 'above', x: 40, y: 60, w: 340, h: 55 };
const B = { mode: 'body', x: 40, y: 230, w: 340, h: 55 };

test('hysteresis: an infeasible mode is abandoned at once, but the re-appearance of a better mode waits out the hold (no flip-flop)', () => {
  const t = new BubbleTracker({ holdS: 0.5 });
  assert.equal(t.decide(modes(A, B), 0).mode, 'above');
  assert.equal(t.decide(modes(null, B), 0.2).mode, 'body', 'above gone -> body immediately');
  assert.equal(t.decide(modes(A, B), 0.3).mode, 'body', 'above back too soon: hold body');
  assert.equal(t.decide(modes(A, B), 0.8).mode, 'above', 'switch once the hold elapsed');
});

test('low-pass: position eases toward the target and snaps within 0.5 px', () => {
  const t = new BubbleTracker({ alpha: 0.3 });
  assert.equal(t.decide(modes(A), 0).y, 60);
  const p1 = t.decide(modes({ ...A, y: 160 }), 0.1);
  assert.ok(p1.y > 60 && p1.y < 160, `eased, not jumped: ${p1.y}`);
  let y = p1.y;
  for (let i = 0; i < 60; i++) y = t.decide(modes({ ...A, y: 160 }), 1 + i * 0.1).y;
  assert.equal(y, 160, 'snapped to the target');
});

test('ty carries the exact target so the page can clamp the lag off the face', () => {
  const t = new BubbleTracker({ alpha: 0.3 });
  t.decide(modes(B), 0);
  const p = t.decide(modes({ ...B, y: 300 }), 0.1);   // chin dropped
  assert.equal(p.ty, 300);
  assert.ok(p.y < p.ty, 'eased value lags above the target');
  assert.ok(Math.max(p.y, p.ty) === 300, 'page clamp max(y,ty) keeps it below the chin');
});

test('top fallback slides beside the face in wide strips (no face overlap)', () => {
  // roam strip: full window width, tiny head near the vertical top
  const p = placeBubble(base({
    view: { w: 1920, h: 277 }, bubble: MED,
    headRect: { x: 950, y: 14, w: 20, h: 44 },
    faceRect: { x: 952, y: 20, w: 16, h: 38 },
    bodyRect: { x: 944, y: 58, w: 32, h: 20 },
  }));
  assert.equal(p.mode, 'top');
  assert.equal(overlapArea({ x: p.x, y: p.y, w: p.w, h: p.h },
                           { x: 952, y: 20, w: 16, h: 38 }), 0,
    `top bubble still on face at x=${p.x}`);
  assert.ok(p.x >= 8 && p.x + p.w <= 1920 - 8, 'stays inside the window');
});

// ── band-capped scroll pacing (scrollTopFor / speechSeconds) ─────────
import { scrollTopFor, speechSeconds } from './bubble.js';

test('scrollTopFor: text that fits never scrolls', () => {
  for (const t of [0, 0.5, 5, 60]) {
    assert.equal(scrollTopFor({ overflowH: 0, elapsedS: t, speechS: 10 }), 0);
    assert.equal(scrollTopFor({ overflowH: -5, elapsedS: t, speechS: 10 }), 0);
  }
});

test('scrollTopFor: starts at the top and holds for holdS', () => {
  // the whole beginning of a long reply is readable during the hold
  assert.equal(scrollTopFor({ overflowH: 400, elapsedS: 0, speechS: 10 }), 0);
  assert.equal(scrollTopFor({ overflowH: 400, elapsedS: 0.99, speechS: 10 }), 0);
  assert.equal(scrollTopFor({ overflowH: 400, elapsedS: -1, speechS: 10 }), 0);
});

test('scrollTopFor: last line in view exactly when the speech ends', () => {
  assert.equal(scrollTopFor({ overflowH: 400, elapsedS: 10, speechS: 10 }), 400);
  assert.equal(scrollTopFor({ overflowH: 400, elapsedS: 900, speechS: 10 }), 400,
               'clamped after the end (bubble outlives the speech by bubble_seconds)');
});

test('scrollTopFor: constant pace — halfway through the speech, halfway down', () => {
  const mid = scrollTopFor({ overflowH: 400, elapsedS: 5.5, speechS: 10 });
  // hold 1 s, scroll 1..10 s: at t=5.5 p = 4.5/9 = 0.5
  assert.ok(Math.abs(mid - 200) < 1e-9, `mid=${mid}`);
  // monotonic non-decreasing sampled at every 100 ms
  let prev = -1;
  for (let t = 0; t <= 12; t += 0.1) {
    const st = scrollTopFor({ overflowH: 400, elapsedS: t, speechS: 10 });
    assert.ok(st >= prev - 1e-9, `t=${t}: ${st} < ${prev}`);
    prev = st;
  }
});

test('scrollTopFor: degenerate speech durations still complete', () => {
  // speech shorter than the hold: still scrolls once, bounded, never NaN
  const st = scrollTopFor({ overflowH: 100, elapsedS: 5, speechS: 0.3 });
  assert.equal(st, 100);
  assert.equal(scrollTopFor({ overflowH: 100, elapsedS: 0.5, speechS: 0.3 }), 0);
  assert.ok(Number.isFinite(scrollTopFor({ overflowH: 100, elapsedS: NaN, speechS: 3 })));
});

test('speechSeconds: the reply seconds win when present', () => {
  assert.equal(speechSeconds(7.5, 'x'.repeat(1000)), 7.5);
});

test('speechSeconds: reading-pace fallback (15 cps) with a floor', () => {
  assert.equal(speechSeconds(0, 'x'.repeat(300)), 20);      // 300/15
  assert.equal(speechSeconds(undefined, 'short'), 2);        // minS floor
  assert.equal(speechSeconds('junk', ''), 2);
  assert.equal(speechSeconds(null, null), 2);
});

// ── UX1: Android kiosk bubble lifetime (docs/ANDROID.md "Bubble"; mirrors
// the app's BubbleTiming.kt — if these numbers ever drift apart, one of the
// two shows the reply for the wrong length) ──────────────────────────────
import { ANDROID_BUBBLE, androidTextOnlySeconds, androidSayFlashSeconds, sayShowsText } from './bubble.js';

test('android lifetime mirrors BubbleTiming.kt (6s / 4s+60ms/char / 20s cap)', () => {
  assert.equal(ANDROID_BUBBLE.afterVoiceS, 6);
  assert.equal(ANDROID_BUBBLE.textBaseS, 4);
  assert.equal(ANDROID_BUBBLE.textPerCharS, 0.06);
  assert.equal(ANDROID_BUBBLE.textMaxS, 20);
  assert.equal(androidTextOnlySeconds('Hello'), 4 + 0.06 * 5);
  assert.equal(androidTextOnlySeconds(''), 4);
  assert.equal(androidTextOnlySeconds('x'.repeat(500)), 20);   // capped
  assert.equal(androidTextOnlySeconds('x'.repeat(266)), 4 + 0.06 * 266); // just under cap
  assert.ok(androidTextOnlySeconds('x'.repeat(267)) === 20);
});

test('say flash: audio = seconds + after-voice (terminal re-arms exact 6s)', () => {
  assert.equal(androidSayFlashSeconds({ text: 'hi', seconds: 3.2 }), 3.2 + 6);
  // seconds==0 (or absent) is the app's clip-less text-only push:
  assert.equal(androidSayFlashSeconds({ text: 'hi', seconds: 0 }), 4 + 0.06 * 2);
  assert.equal(androidSayFlashSeconds({ text: 'hi' }), 4.12);
});

test('show_text=false is the only way to silence the page bubble', () => {
  assert.equal(sayShowsText({ text: 'hi' }), true);
  assert.equal(sayShowsText({ text: 'hi', show_text: true }), true);
  assert.equal(sayShowsText({ text: 'hi', show_text: false }), false);
  assert.equal(sayShowsText({}), true);
});
