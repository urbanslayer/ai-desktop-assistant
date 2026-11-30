// node --test js/voice_done.test.js   (system node, no DOM)
// The /done report of docs/READ_ALOUD.md: every voice lifecycle report must
// carry WHICH clip it is about and WHY the element stopped, so a clip that
// never played (404'd read-aloud chunk) can no longer masquerade as a
// sentence spoken to the end. Also the viewer's `voice:stop` cut.
import test from 'node:test';
import assert from 'node:assert/strict';
import { makeVoiceDoneReporter, stopVoicePlayback } from './voice_done.js';

// ---- makeVoiceDoneReporter -------------------------------------------------
test('ended and error reports name the clip and the reason', () => {
  const sent = [];
  const report = makeVoiceDoneReporter((path, body) => sent.push([path, body]));
  report('ended', 'audio/clip-1-chunk-0.wav?v=9');
  report('error', 'audio/chunk-1.wav?v=9');
  assert.deepEqual(sent, [
    ['/done', { reason: 'ended', clip: 'audio/clip-1-chunk-0.wav?v=9' }],
    ['/done', { reason: 'error', clip: 'audio/chunk-1.wav?v=9' }],
  ]);
});

test('an empty clip id reports nothing (a stopped element dies silently)', () => {
  const sent = [];
  const report = makeVoiceDoneReporter((path, body) => sent.push([path, body]));
  assert.equal(report('error', ''), false);
  assert.equal(report('ended', undefined), false);
  assert.deepEqual(sent, []);
});

test('the default reporter survives a dead fetch (python not running)', () => {
  globalThis.fetch = () => Promise.reject(new Error('offline'));
  try {
    const report = makeVoiceDoneReporter();
    assert.equal(report('ended', 'audio/x.wav'), true);  // must not throw
  } finally {
    delete globalThis.fetch;
  }
});

// ---- stopVoicePlayback -----------------------------------------------------
test('voice:stop pauses the element, frees the src and clears the clip id', () => {
  const calls = [];
  const voice = {
    paused: false,
    pause() { calls.push('pause'); this.paused = true; },
    removeAttribute() { calls.push('removeAttribute'); },
    load() { calls.push('load'); },
  };
  assert.equal(stopVoicePlayback(voice, 'audio/chunk-0.wav?v=1'), '');
  assert.deepEqual(calls, ['pause', 'removeAttribute', 'load']);
});

test('a throwing element still returns the cleared id (never the old one)', () => {
  const voice = { pause() { throw new Error('nope'); } };
  assert.equal(stopVoicePlayback(voice, 'audio/chunk-0.wav?v=1'), '');
});

// ---- the page wires it all in ---------------------------------------------
test('index.html attributes /done and handles voice:stop', async () => {
  const { readFileSync } = await import('node:fs');
  const html = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
  assert.match(html, /import \{ makeVoiceDoneReporter, stopVoicePlayback \} from '\.\/js\/voice_done\.js'/,
    'the page must import the /done reporter');
  // UX1: each terminal now also re-arms the Android page-bubble hide (6 s),
  // but the /done report itself is unchanged: reason + clip id.
  assert.match(html, /armAndroidVoiceBubbleHide\(\); reportVoiceDone\('ended', voiceClipId\)/,
    'a clip that played to the end reports reason ended with its id');
  assert.match(html, /armAndroidVoiceBubbleHide\(\); reportVoiceDone\('error', voiceClipId\)/,
    'a clip that never played must NOT report as ended');
  assert.ok(!/voice\.onended = voice\.onerror = \(\) => fetch\('\/done'/.test(html),
    'the old body-less ended==error /done must be gone');
  assert.match(html, /voiceClipId = audio;[^\n]*\n\s*voice\.src = audio;/,
    'the clip id is set BEFORE src so a failed load reports the right clip');
  assert.match(html, /cmd === 'voice:stop'/,
    'the page must handle the viewer voice:stop command (read-aloud pause)');
  assert.match(html, /voiceClipId = stopVoicePlayback\(voice\)/,
    'voice:stop must cut the element and clear the clip id');
  assert.match(html, /if \(voiceStopSeq !== stopSeq\) return;/,
    'a clip cancelled by voice:stop while prepping must not play after');
});
