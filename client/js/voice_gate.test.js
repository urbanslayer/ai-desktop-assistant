// node --test js/voice_gate.js coverage: the startup-greeting audio gate —
// the clock watch (advancing vs frozen vs stalled) and the single
// audioPlaybackReady answer behind /next?r=1 and the per-clip play gate.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  createAudioClockWatch, audioPlaybackReady, CLOCK_ADVANCING_WINDOW_MS,
} from './voice_gate.js';

const readyBits = (over = {}) => ({
  attached: true, frames: 5, ctxState: 'running', advancing: true, ...over,
});

test('clock watch: advancing only while samples keep growing', () => {
  const w = createAudioClockWatch();
  assert.equal(w.advancing(0), false, 'never sampled -> not advancing');
  w.sample(0.0, 100);
  assert.equal(w.advancing(100), true);
  w.sample(0.5, 600);
  assert.equal(w.advancing(600), true);
  // frozen clock (suspended context / cold sink): the 0.5 sample goes stale
  assert.equal(w.advancing(600 + CLOCK_ADVANCING_WINDOW_MS + 1), false,
    'a clock that stopped advancing must read as stopped');
  // it resumes the moment real samples come back
  w.sample(0.6, 5000);
  assert.equal(w.advancing(5000), true);
});

test('clock watch: a clock that never moves (state flips but sink is cold) stays false', () => {
  const w = createAudioClockWatch();
  w.sample(0.0, 100);   // first read, currentTime still 0
  for (let t = 200; t <= 5000; t += 100) w.sample(0.0, t);
  assert.equal(w.advancing(5000), false, 'currentTime 0 forever = no output');
});

test('clock watch: NaN/undefined samples do not fake an advance', () => {
  const w = createAudioClockWatch();
  w.sample(undefined, 100);
  w.sample(Number.NaN, 200);
  assert.equal(w.advancing(200), false);
});

test('audioPlaybackReady needs ALL of: body attached, frames painted, context running, clock advancing', () => {
  assert.equal(audioPlaybackReady(readyBits()), true);
  assert.equal(audioPlaybackReady(readyBits({ attached: false })), false);
  assert.equal(audioPlaybackReady(readyBits({ frames: 1 })), false, 'first frames not proven yet');
  assert.equal(audioPlaybackReady(readyBits({ ctxState: 'suspended' })), false);
  assert.equal(audioPlaybackReady(readyBits({ advancing: false })), false,
    'running but frozen clock = the startup dead-air window exactly');
});
