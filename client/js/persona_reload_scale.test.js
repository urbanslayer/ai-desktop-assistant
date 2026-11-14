// Persona-switch SHRINK regression (owner bug 2026-11-14, second layer).
//
// Live evidence (headless repro, capture_frames persona_switch): attach()
// tears the old body down with `vrm.dispose()` — the vendored three-vrm
// build has NO dispose() on the VRM instance — so EVERY persona switch
// threw `vrm.dispose is not a function`, the persona handler's catch ran
// `location.reload()`, and the freshly reloaded page derived the base
// window size by DIVIDING THE CURRENT WINDOW by the new persona's saved
// scale. Jahoda(1.335) -> Furina(1.0): the reload happens while the window
// is still Jahoda's (baseH = 908/1.0 = 908 instead of 680). Switching BACK
// reloads again while the window is Furina's 1.0 size: baseH = 680/1.335 =
// 509, and the visual framing (framingDistance/pixelsPerMetre scale with
// baseH x scale) renders Jahoda at 509 x 1.335 / (680 x 1.335) = 0.749 of
// her fresh-start pixel height — "she is shrunk compared to how she was
// initially; close and reopen is fine" (reopen: the window opens at
// base x saved scale BEFORE the page loads, so the division was honest).
//
// Contract tests below read the REAL client/index.html for the two bug
// sites (base-size derivation, unguarded vrm.dispose) and drive the real
// scale.js framing math through the reload + resize-after-reply sequence.
import { readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  clampScale, adoptApplied, framingDistance, pixelsPerMetre,
  feetAnchorTarget, approachScale, sizeChanged, FOOT_MARGIN_PX,
} from './scale.js';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const HTML = readFileSync(join(ROOT, 'index.html'), 'utf8');

test('the page takes the base window from /settings, never divides the current window', () => {
  const baseW = /const baseW = ([^\n]+);/.exec(HTML);
  const baseH = /const baseH = ([^\n]+);/.exec(HTML);
  assert.ok(baseW && baseH, 'baseW/baseH derivations not found in index.html');
  // The settings (the desktop's own config width/height == its window at
  // scale 1.0) must be the PRIMARY source; dividing the current window by
  // scaleTarget may survive only as the fallback.
  assert.match(baseW[1], /settings\.width/, 'baseW must read settings.width first');
  assert.match(baseH[1], /settings\.height/, 'baseH must read settings.height first');
  const wi = baseW[1].search(/settings\.width/), di = baseW[1].search(/viewW\(\)/);
  const hi = baseH[1].search(/settings\.height/), di2 = baseH[1].search(/bodyH\(\)/);
  assert.ok(di < 0 || wi < di, 'baseW: window division must be the fallback, not first');
  assert.ok(di2 < 0 || hi < di2, 'baseH: window division must be the fallback, not first');
});

test('persona swap never tears down the old body with an unguarded vrm.dispose()', () => {
  // The vendored @pixiv/three-vrm build has no dispose() on the VRM
  // instance: an unguarded call throws, the persona handler's catch reloads
  // the page, and the reload re-poisons the base size (see header).
  const calls = HTML.match(/vrm\.dispose.{0,3}/g) || [];
  assert.ok(calls.length > 0, 'attach() should still release the old model');
  for (const c of calls) {
    assert.ok(/^vrm\.dispose\s*\?\./.test(c),
      `old-body teardown must be optional-chained (found ${JSON.stringify(c)})`);
  }
});

test('the rig fit is measured ONCE per persona and cached (fitCache)', () => {
  // Attach-time bone sampling is not bit-identical (startup attach vs a
  // re-attach with the pose layer settled measured Jahoda ~2 % apart).
  // applyFraming must reuse the persona's own first measurement.
  assert.match(HTML, /const fitCache = new Map\(\)/, 'fitCache missing');
  assert.match(HTML, /attachedKey \|\| INIT_FIT_KEY/, 'fit cache must key off the persona');
  assert.match(HTML, /fitCache\.set\(ck, fitMeasure\)/, 'fit must be cached when measured');
  assert.match(HTML, /fitCache\.has\(ck\)/, 'cached fit must be reused');
  // INIT_FIT_KEY comes from /settings identity so the page-loaded persona
  // reuses ITS OWN startup measurement on switch-back
  assert.match(HTML, /settings\.persona_id/, 'INIT_FIT_KEY must use /settings persona_id');
  // the fit aspect is the BASE window, never the live canvas
  const fa = /const fitAspect = ([\s\S]*?);/.exec(HTML);
  assert.ok(fa && /baseW \/ baseH/.test(fa[1]), 'fitAspect must use the base window');
});

// ── behavioral replay of the reload + resize-after-reply ordering ──────
// A minimal transcription of the page's state around a persona event,
// using the REAL scale.js functions. The fake desktop mirrors desktop.py:
// the window is ALWAYS the settings base x the posted window scale, and
// the resize lands asynchronously AFTER the reply.
function freshPage({ settings, deskBase, deskWin }) {
  // base: settings-derived (fixed), like desktop.py's own window mapping
  const baseH = Math.max(1, Math.round(+settings.height > 0
    ? +settings.height : (deskWin.h - settings.bubble_headroom) / clampScale(settings.avatar_scale)));
  const headroom = settings.bubble_headroom;
  const p = {
    scaleTarget: clampScale(settings.avatar_scale),
    scaleShown: clampScale(settings.avatar_scale),
    windowScale: clampScale(settings.avatar_scale),
    fitDist: 2.0,              // fit-to-body distance at base window (rig constant)
    baseH,
    canvasH: deskWin.h,
    framedH: deskWin.h,
    resizePending: null,
    headroom,
  };
  p.post = (s, w) => {          // /control/avatar-scale: reply NOW, resize LATER
    p.windowScale = w;
    p.resizePending = { h: Math.round(deskBase.h * w) + headroom };
  };
  p.frame = () => {             // render loop (the parts that decide the look)
    if (sizeChanged(p.canvasH, p.canvasH, p.framedH, p.framedH)) return;
    const next = approachScale(p.scaleShown, p.scaleTarget, 0.016);
    if (next !== p.scaleShown) p.scaleShown = next;
  };
  p.paint = () => {             // the size-changed rule: re-frame before painting
    p.framedH = p.canvasH;
  };
  p.ppm = () => pixelsPerMetre(p.canvasH,
    framingDistance(p.fitDist, p.canvasH, p.baseH, p.scaleShown), 30);
  return p;
}
function landResize(p) {        // compositor resize arrives after the reply
  if (p.resizePending) { p.canvasH = p.resizePending.h; p.resizePending = null; }
  if (sizeChanged(p.canvasH, p.canvasH, p.framedH, p.framedH)) p.paint();
}
function settle(p) {            // pump frames until the window resize landed
  for (let i = 0; i < 10; i++) { landResize(p); p.frame(); }
}
// ppm normalized to the rig's fit rate: the on-screen size the owner sees
// (metres on screen = baseH x visualScale / fitDist-constant -> pixels).
function apparent(p) { return p.baseH * p.scaleShown; }

test('switch A(1.335) -> B(1.0) -> reload -> A: apparent size == fresh start', () => {
  const deskBase = { w: 420, h: 680 };
  const headroom = 160;
  const win = (s) => ({ w: deskBase.w, h: Math.round(deskBase.h * s) + headroom });
  const settings = { width: deskBase.w, height: deskBase.h,
                     bubble_headroom: headroom, avatar_scale: 1.335 };

  // fresh start with A at 1.335: window already base x 1.335 when the page loads
  const fresh = freshPage({ settings, deskBase, deskWin: win(1.335) });
  settle(fresh);
  const freshPx = apparent(fresh);

  // switch to B(1.0): page reloads (dispose failure) WHILE the window is
  // still A's; the reloaded page reads /settings (B: 1.0) and the real
  // desktop then resizes the window to base x 1.0 (after the reply).
  const b = freshPage({ settings: { ...settings, avatar_scale: 1.0 },
                        deskBase, deskWin: win(1.335) });
  b.post(1.0, 1.0);
  settle(b);
  assert.equal(b.canvasH, win(1.0).h, 'fake desktop window follows the desk base');

  // switch back to A: reload again (window currently at base x 1.0), then
  // the re-posted 1.335 resizes the window back — resize after the reply.
  const back = freshPage({ settings, deskBase, deskWin: win(1.0) });
  back.post(1.335, 1.335);
  settle(back);
  assert.equal(back.canvasH, win(1.335).h);
  assert.equal(back.windowScale, 1.335);
  // THE gate: switched-back A must render at her fresh-start size (1 %)
  assert.ok(Math.abs(back.scaleShown - 1.335) < 1e-9);
  const ratio = apparent(back) / freshPx;
  assert.ok(Math.abs(ratio - 1) <= 0.01, `switched-back size ratio ${ratio}`);
});

test('the OLD base derivation reproduces the owner shrink (documents 0.749x)', () => {
  // window / saved-scale inference after a reload: B->A reload sees the
  // 1.0 window (680 body px) and A's saved 1.335 -> baseH = 509, and the
  // framing scale becomes 509 x 1.335 instead of 680 x 1.335.
  const bodyHNow = 680, savedA = 1.335;
  const staleBaseH = Math.max(1, Math.round(bodyHNow / savedA));       // 509
  const ratio = staleBaseH * savedA / (680 * savedA);
  assert.ok(Math.abs(staleBaseH - 509) <= 1);
  assert.ok(Math.abs(ratio - 0.7489) < 0.002, String(ratio));
});

test('resize-after-reply: adoptApplied stays null, the late resize re-frames', () => {
  // reply says window == request -> nothing to adopt; the pixels only
  // become right when the async resize lands (sizeChanged -> re-frame)
  assert.equal(adoptApplied(1.335, 1.335, false), null);
  assert.equal(sizeChanged(1068, 1068, 840, 840), true);
  const d1 = framingDistance(2.0, 840, 680, 1.335);
  const d2 = framingDistance(2.0, 1068, 680, 1.335);
  const ppm1 = pixelsPerMetre(840, d1, 30), ppm2 = pixelsPerMetre(1068, d2, 30);
  assert.ok(Math.abs(ppm1 - ppm2) < 1e-6, 'ppm is resize-invariant once re-framed');
  const y1 = feetAnchorTarget(0, d1, 30, 840, FOOT_MARGIN_PX);
  const y2 = feetAnchorTarget(0, d2, 30, 1068, FOOT_MARGIN_PX);
  assert.notEqual(y1, y2);   // look-at follows the canvas, feet px stay put
});
