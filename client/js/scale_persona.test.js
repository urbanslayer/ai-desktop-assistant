// Persona-switch scale contract (owner bug 2026-11-13): zoom one persona,
// switch, switch back — every persona must end at ITS saved zoom with the
// window matching it. Two page-side halves:
//
//  1. adoptApplied(): the desktop answer is authoritative. When the
//     monitor-fit clamp sizes the window below the requested final scale
//     (the 160 px bubble band lowered that ceiling), the page must ADOPT
//     the applied window scale instead of rendering the model at a scale
//     the window cannot show — that divergence is what looked like "model
//     right, window smaller, zoom-in blocked".
//  2. the switch bookkeeping: a scroll gesture in flight must not fit the
//     window AFTER the switch, and switching back must re-post the saved
//     scale even when the number happens to equal the current target
//     (the window may not match it — that guard skip is half the bug).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  SCALE_MIN, SCALE_MAX, clampScale, stepScale, GestureTracker,
  adoptApplied, WHEEL_NOTCH,
} from './scale.js';

test('adoptApplied: gesture posts never adopt (visual glide owns them)', () => {
  assert.equal(adoptApplied(1.45, 1.29, true), null);
});

test('adoptApplied: window below request -> adopt the applied scale', () => {
  // owner monitor: saved 1.45 (pre-band), fit cap 1.335 -> model must
  // come down to what the window actually shows
  const a = adoptApplied(1.45, 1.335, false);
  assert.ok(Math.abs(a - 1.335) < 1e-9, String(a));
});

test('adoptApplied: window at/above request -> no change (null)', () => {
  assert.equal(adoptApplied(1.0, 1.0, false), null);
  assert.equal(adoptApplied(1.0, 1.3, false), null);
  // equality within float noise is no change either
  assert.equal(adoptApplied(1.2941176470588236, 1.2941176470588236, false), null);
});

test('adoptApplied: junk / non-positive applied window -> no change', () => {
  for (const junk of [undefined, null, NaN, 'x', 0, -1, {}]) {
    assert.equal(adoptApplied(1.4, junk, false), null, String(junk));
  }
});

test('owner sequence through the page state machine: no divergence, no contamination', () => {
  // Minimal transcription of the page's scale bookkeeping (index.html):
  // wheel clamp by pageMax, gesture machine, end-of-gesture fit, the
  // persona-switch flush + re-post, and adoptApplied on every non-gesture
  // reply. The fake desktop mirrors desktop.py: the window clamps to
  // `cap`, and the persisted file records what was APPLIED.
  const CAP = 1.2941176470588236;          // 1080p-style fit cap with the band
  const CAPR = Math.round(CAP * 1000) / 1000;   // postScale() rounds to 3 dp
  const p = {
    scaleTarget: 1.0, scaleShown: 1.0, windowScale: 1.0, windowAsk: 1.0,
    pageMax: SCALE_MAX,
  };
  const tracker = new GestureTracker();
  const saved = { a: 1.0, b: 1.0 };
  let active = 'a';
  let gestureOwner = null;                 // desktop-side stamp: pid at gesture time

  function desktopPost(scale, win, gesture) {
    const appliedWin = Math.min(win, CAP);
    if (gesture) gestureOwner = active;
    else {
      const owner = gestureOwner ?? active;
      gestureOwner = null;
      saved[owner] = Math.min(scale, appliedWin);   // persist what APPLIED
    }
    return { ok: true, window: appliedWin, max: CAP };
  }
  function postScale(value, win, gesture) {
    p.windowAsk = win;
    const res = desktopPost(Math.round(value * 1000) / 1000,
                            Math.round(win * 1000) / 1000, gesture);
    if (Number.isFinite(+res.max)) p.pageMax = Math.min(SCALE_MAX, +res.max);
    if (res.ok && Number.isFinite(+res.window)) {
      p.windowScale = +res.window;
      const adopt = adoptApplied(value, p.windowScale, gesture);
      if (adopt !== null) { p.scaleTarget = adopt; p.scaleShown = adopt; }
    }
  }
  function wheel(now, deltaY) {
    p.scaleTarget = Math.min(p.pageMax, stepScale(p.scaleTarget, deltaY));
    const grow = tracker.wheel(now, p.scaleTarget, p.windowAsk);
    if (grow !== null) postScale(p.scaleTarget, grow, true);
  }
  function personaSwitch(pid, savedScale) {
    // flush an in-flight gesture BEFORE the switch lands on the new persona
    if (tracker.active) { postScale(p.scaleTarget, p.scaleTarget, false); tracker.reset(); }
    active = pid;
    p.scaleTarget = savedScale; p.scaleShown = savedScale;
    tracker.reset();
    postScale(savedScale, savedScale, false);       // ALWAYS post, not only on change
  }

  // 1. zoom persona A up (wheel until the monitor stops us) and let the
  //    gesture fit land
  for (let i = 0; i < 20; i++) wheel(i * 100, -WHEEL_NOTCH);
  const fit = tracker.tick(5000, p.scaleTarget);
  assert.ok(fit !== null);
  postScale(fit, fit, false);
  assert.equal(p.windowScale, CAPR);                        // grown to the cap
  assert.equal(p.scaleShown, p.windowScale);                // model matches window
  assert.equal(saved.a, CAPR);                              // persisted = applied
  assert.equal(saved.b, 1.0);                                // B untouched

  // 2. switch to B (saved 1.0): model AND window come down to exactly 1.0
  personaSwitch('b', clampScale(saved.b));
  assert.equal(p.windowScale, 1.0);
  assert.equal(p.scaleShown, 1.0);
  assert.equal(saved.b, 1.0);
  assert.equal(saved.a, CAPR);                              // A keeps its zoom

  // 3. switch back to A: her saved zoom, window to match, and the wheel
  //    still works in BOTH directions through the allowed range
  personaSwitch('a', clampScale(saved.a));
  assert.equal(p.scaleShown, CAPR);
  assert.equal(p.windowScale, CAPR);
  wheel(6000, WHEEL_NOTCH);                                  // zoom out works
  assert.ok(p.scaleTarget < CAP);
  wheel(6100, -WHEEL_NOTCH * 50);                            // zoom in: stops at cap, not below
  assert.ok(CAP - p.scaleTarget < 1e-6, String(p.scaleTarget));  // wheel target rides pageMax
  const fit2 = tracker.tick(7000, p.scaleTarget);
  postScale(fit2, fit2, false);
  assert.equal(p.scaleShown, CAPR);
  assert.equal(saved.a, CAPR);
  assert.equal(saved.b, 1.0);

  // 4. a scroll STILL in flight when the switch happens: the old persona
  //    keeps its newest zoom, the new persona gets exactly its saved size
  wheel(8000, WHEEL_NOTCH * 3);                              // mid-gesture zoom out
  personaSwitch('b', clampScale(saved.b));
  assert.equal(saved.b, 1.0);                                // no A-value leaked into B
  assert.ok(saved.a < CAPR);                                  // A's newest zoom persisted
  assert.equal(p.windowScale, 1.0);
  assert.equal(tracker.tick(99000, p.scaleTarget), null);    // nothing fits after the switch
});
