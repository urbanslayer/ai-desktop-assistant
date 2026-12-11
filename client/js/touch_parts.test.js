// Unit tests for touch_parts.js: the visible-head box/corners shared by the
// page's parts.head rect and the pick.js head capsule. Fake rig, pure maths.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  headBox, headCorners, headHatPad,
  HEAD_HALF_W, HEAD_TOP, HEAD_CHIN, HEAD_PAD,
} from './touch_parts.js';

const HL = 0.22;                       // headLen (motion.js clamp midpoint)
const HEAD = { x: 0.1, y: 1.5, z: 0.05 };
const inside = (b, p) =>
  p.x >= b.x0 && p.x <= b.x1 && p.y >= b.y0 && p.y <= b.y1
  && p.z >= b.z0 && p.z <= b.z1;

// rig with a measured rest-pose hair/hat pad (like a real VRM with hair)
const RIG = { headLen: HL, headTop: HEAD.y + HEAD_TOP * HL,
              bboxTop: HEAD.y + HEAD_TOP * HL + 0.09 };

test('point 0.9*headLen above the head bone is inside the head box', () => {
  const b = headBox(HEAD, HL, RIG);
  assert.ok(inside(b, { x: HEAD.x, y: HEAD.y + 0.9 * HL, z: HEAD.z }),
    'upper head must be head');
  // also with the fallback pad (no rig geometry): 0.62*HL + 0.08 >= 0.9*HL
  const b2 = headBox(HEAD, HL, null);
  assert.ok(inside(b2, { x: HEAD.x, y: HEAD.y + 0.9 * HL, z: HEAD.z }));
});

test('point at the hat top is inside the head box', () => {
  const b = headBox(HEAD, HL, RIG);
  const hatTop = HEAD.y + HEAD_TOP * HL + headHatPad(RIG);   // measured pad
  assert.ok(inside(b, { x: HEAD.x, y: hatTop, z: HEAD.z }),
    'hat top must be head');
  // and the fallback pad puts the top exactly at HEAD_PAD above the skull
  const b2 = headBox(HEAD, HL, {});
  assert.ok(inside(b2, { x: HEAD.x, y: HEAD.y + HEAD_TOP * HL + HEAD_PAD,
                         z: HEAD.z }));
});

test('point at shoulder level beside the neck is NOT head', () => {
  const b = headBox(HEAD, HL, RIG);
  const shoulder = { x: HEAD.x, y: HEAD.y - 0.7 * HL, z: HEAD.z };
  assert.ok(!inside(b, shoulder), 'neck/shoulder level must not be head');
  // hair sides: half-width is HEAD_HALF_W*headLen, so a point just outside
  // it in x is not head either
  const side = { x: HEAD.x + HEAD_HALF_W * HL + 0.01, y: HEAD.y, z: HEAD.z };
  assert.ok(!inside(b, side));
});

test('headBox spans chin to visible top, centred on the bone', () => {
  const b = headBox(HEAD, HL, RIG);
  assert.ok(Math.abs(b.y0 - (HEAD.y - HEAD_CHIN * HL)) < 1e-12);
  assert.ok(Math.abs(b.y1 - (HEAD.y + HEAD_TOP * HL + 0.09)) < 1e-12);
  assert.ok(Math.abs((b.x1 - b.x0) - 2 * HEAD_HALF_W * HL) < 1e-12);
  assert.ok(Math.abs((b.x0 + b.x1) / 2 - HEAD.x) < 1e-12, 'centred on bone');
});

test('headHatPad prefers the measured bboxTop-headTop, else falls back', () => {
  assert.ok(Math.abs(headHatPad(RIG) - 0.09) < 1e-12);
  assert.equal(headHatPad(null), HEAD_PAD);
  assert.equal(headHatPad({}), HEAD_PAD);
  // inverted/zero padding (procedural rigs) also falls back
  assert.equal(headHatPad({ headTop: 1, bboxTop: 1 }), HEAD_PAD);
});

test('headCorners: 8 points on the box, null-guarded', () => {
  const b = headBox(HEAD, HL, RIG);
  const pts = headCorners(HEAD, HL, RIG);
  assert.equal(pts.length, 8);
  for (const [x, y, z] of pts) {
    assert.ok(x >= b.x0 - 1e-12 && x <= b.x1 + 1e-12);
    assert.ok(y >= b.y0 - 1e-12 && y <= b.y1 + 1e-12);
    assert.ok(z >= b.z0 - 1e-12 && z <= b.z1 + 1e-12);
  }
  assert.equal(headBox(null, HL), null);
  assert.deepEqual(headCorners(null, HL), []);
});