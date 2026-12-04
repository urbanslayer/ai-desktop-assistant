import { test } from 'node:test';
import assert from 'node:assert/strict';
import { plausibleDuration, refineSpeechSeconds } from './voice_duration.js';

// docs/VOICE_STREAM.md VS2: a streamed WAV's header claims ~hours
const MAX_LEN_WAV_S = 0xffffffff / 48000;   // ~89478 s

test('non-finite durations never replace the estimate', () => {
  for (const d of [Infinity, -Infinity, NaN, undefined, null, 'x']) {
    assert.equal(plausibleDuration(d, 15), false, String(d));
    assert.equal(refineSpeechSeconds(15, d, 15), 15, String(d));
  }
});

test('zero / negative durations are ignored', () => {
  assert.equal(refineSpeechSeconds(15, 0, 15), 15);
  assert.equal(refineSpeechSeconds(15, -3, 15), 15);
});

test('a max-length WAV header (hours) is rejected', () => {
  assert.equal(plausibleDuration(MAX_LEN_WAV_S, 15.6), false);
  assert.equal(refineSpeechSeconds(15.6, MAX_LEN_WAV_S, 15.6), 15.6);
});

test('a finite duration within 3x of the estimate is taken', () => {
  assert.equal(refineSpeechSeconds(15, 16.2, 15), 16.2);
  assert.equal(refineSpeechSeconds(15, 45, 15), 45);      // exactly 3x
  assert.equal(refineSpeechSeconds(15, 5, 15), 5);        // exactly 1/3
});

test('outside 3x either way keeps the estimate', () => {
  assert.equal(refineSpeechSeconds(15, 45.1, 15), 15);
  assert.equal(refineSpeechSeconds(15, 4.9, 15), 15);
});

test('the comparison is against the ORIGINAL estimate, not the current value', () => {
  // a first plausible refinement (20 s) must not widen the window for the next
  assert.equal(refineSpeechSeconds(20, 50, 15), 20);
});

test('no usable estimate: any finite positive duration is believed (old file clips)', () => {
  assert.equal(refineSpeechSeconds(2, 7.5, 0), 7.5);
  assert.equal(refineSpeechSeconds(2, 7.5, undefined), 7.5);
  assert.equal(refineSpeechSeconds(2, Infinity, undefined), 2);
});
