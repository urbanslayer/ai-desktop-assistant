// client/js/dance_report.test.js — D3 live-summary builder (docs/DANCE.md).
// The reason string in the report must name every live busy owner, and the
// change detector must report state flips instantly while never spamming
// on the continuous weights.
import test from 'node:test';
import assert from 'node:assert/strict';
import { buildDanceReport, danceReportChanged, danceReportLine }
  from './dance_report.js';
import { danceState, setOn, setStatus, setBusyOwners, sample } from './dance.js';

test('buildDanceReport names every busy owner in the busy reason', () => {
  const st = danceState({ seed: 5 });
  setOn(st, true, 112, 0);
  for (let i = 0; i < 90; i++) sample(st, i / 60);          // on-fade done
  setBusyOwners(st, [{ name: 'gesture:wave', legs: false },
    { name: 'walk', legs: true }], 2);
  for (let i = 0; i < 10; i++) sample(st, 2 + i / 60);
  const rep = buildDanceReport(st, sample(st, 2.2));
  assert.equal(rep.busy, 'gesture:wave+walk');
  const line = danceReportLine(rep);
  assert.ok(line.includes('busy=gesture:wave+walk'), line);
  assert.equal(rep.on, true);
  assert.equal(rep.status, 'idle');
});

test('report carries the split weights and intensity target', () => {
  const st = danceState({ seed: 9 });
  setOn(st, true, 112, 0);
  setStatus(st, 'speaking', 0.05);
  let s = null;
  for (let i = 0; i < 120; i++) s = sample(st, 0.05 + i / 60);
  const rep = buildDanceReport(st, s);
  assert.equal(rep.it, 0.35);                                // gentle target
  assert.equal(rep.lo, 0.7);                                 // lower stays up
  assert.ok(rep.up <= 0.4, `upper ${rep.up}`);
  assert.ok(rep.move, 'move must be reported');
});

test('asleep page reports off with zero weights, never a stale sample', () => {
  const st = danceState({ seed: 2 });
  const rep = buildDanceReport(st, null);
  assert.equal(rep.on, false);
  assert.equal(rep.w, 0);
  assert.equal(rep.lo, 0);
  assert.equal(rep.up, 0);
  assert.equal(rep.busy, '');
});

test('danceReportChanged: flips instantly, weights only past 0.05', () => {
  const a = { on: true, status: 'idle', it: 1, w: 1, lo: 1, up: 1,
    move: 'sway', arm: null, busy: '' };
  assert.ok(danceReportChanged(null, a));
  assert.ok(!danceReportChanged(a, { ...a }));
  assert.ok(!danceReportChanged(a, { ...a, w: 1.03 }));      // drift: quiet
  assert.ok(danceReportChanged(a, { ...a, w: 0.94 }));       // fade step
  assert.ok(danceReportChanged(a, { ...a, status: 'speaking' }));
  assert.ok(danceReportChanged(a, { ...a, busy: 'gesture:wave' }));
  assert.ok(danceReportChanged(a, { ...a, move: 'bob' }));
});
