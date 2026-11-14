// node --test js/release.test.js   (system node, no DOM, no three)
// Covers the CPU-release logic of js/release.js: morph/texture/image freeing
// after upload, exact-once disposal semantics on persona switches, and audio
// element release after playback.
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  texturesOf, dropTextureImage, releaseCpuAfterUpload, disposeVRMScene,
  releaseVoiceElement,
} from './release.js';

// ---- tiny duck-typed three stand-ins --------------------------------------
const mkTexture = (w = 4, h = 4, kind = 'img') => ({
  isTexture: true, disposed: 0,
  image: kind === 'bitmap'
    ? { width: w, height: h, closed: 0, close() { this.closed++; } }
    : kind === 'null' ? null : { width: w, height: h, tagName: 'IMG' },
  dispose() { this.disposed++; },
});
const mkAttr = (n = 1024) => ({ count: n / 3, array: new Float32Array(n) });
const mkMesh = (name, { geo, mats }) => ({
  name, isMesh: true, geometry: geo,
  material: Array.isArray(mats) ? mats : [mats],
  children: [],
  traverse(fn) { fn(this); },
});
const mkGroup = (kids) => ({
  traverse(fn) { for (const k of kids) k.traverse(fn); },
});

// ---- texturesOf ------------------------------------------------------------
test('texturesOf finds plain map slots AND MToon/Shader uniforms', () => {
  const map = mkTexture();
  const uniform = mkTexture();
  const plain = { isMeshStandardMaterial: true, map };
  const mtoon = { uniforms: { mainTexture: { value: uniform }, shadeMul: { value: 0.5 } } };
  assert.deepEqual(texturesOf(plain), [map]);
  assert.deepEqual(texturesOf(mtoon), [uniform]);
  assert.deepEqual(texturesOf(null), []);
  assert.deepEqual(texturesOf({ color: 0xff0000 }), []);
});

// ---- dropTextureImage ------------------------------------------------------
test('dropTextureImage closes ImageBitmaps and nulls the reference', () => {
  const t = mkTexture(8, 8, 'bitmap');
  const img = t.image;
  const r = dropTextureImage(t);
  assert.equal(r.closed, true);
  assert.equal(r.bytes, 8 * 8 * 4);
  assert.equal(img.closed, 1);
  assert.equal(t.image, null, 'reference must be dropped after close()');
});

test('dropTextureImage on a plain image element just drops the reference', () => {
  const t = mkTexture(2, 2, 'img');
  const r = dropTextureImage(t);
  assert.equal(r.closed, false);
  assert.equal(r.bytes, 2 * 2 * 4);
  assert.equal(t.image, null);
});

test('dropTextureImage is safe twice (already released)', () => {
  const t = mkTexture();
  dropTextureImage(t);
  const r = dropTextureImage(t);
  assert.deepEqual(r, { bytes: 0, closed: false });
});

// ---- releaseCpuAfterUpload ---------------------------------------------------
test('a release frees morph arrays and texture images, counting bytes', () => {
  const geo = {
    morphAttributes: { position: [mkAttr(3000), mkAttr(3000)],
                       normal: [mkAttr(3000)] },
    attributes: { position: mkAttr(300) },
  };
  const tex = mkTexture(16, 16, 'bitmap');
  const mesh = mkMesh('Body', { geo, mats: { uniforms: { mainTexture: { value: tex } } } });
  const root = mkGroup([mesh]);
  const s = releaseCpuAfterUpload(root);
  assert.equal(s.morphAttrs, 3);
  assert.equal(s.morphBytes, (3000 + 3000 + 3000) * 4);
  assert.equal(s.bitmapsClosed, 1);
  assert.equal(s.imageBytes, 16 * 16 * 4);
  assert.equal(s.meshes, 1);
  // static attributes stay: position is read by bounding-volume paths
  assert.equal(geo.attributes.position.array.length, 300);
});

test('release runs exactly once: a second pass frees nothing', () => {
  const geo = { morphAttributes: { position: [mkAttr(900)] }, attributes: {},
                userData: { morphDataTexture: { image: { data: new Float32Array(4096),
                                                        width: 64, height: 1, depth: 1 } } } };
  const root = mkGroup([mkMesh('X', { geo, mats: { map: mkTexture() } })]);
  const first = releaseCpuAfterUpload(root);
  assert.ok(first.morphBytes > 0 && first.imageBytes > 0);
  assert.equal(first.packedBytes, 4096 * 4, 'packed morph texture CPU buffer must go');
  assert.equal(first.packed, 1);
  const second = releaseCpuAfterUpload(root);
  assert.equal(second.morphBytes, 0, 'morph bytes must not be double-counted');
  assert.equal(second.imageBytes, 0, 'images must not be double-counted');
  assert.equal(second.packedBytes, 0, 'packed buffer must not be double-counted');
});

test('shared geometry/material across meshes is released once', () => {
  const geo = { morphAttributes: { position: [mkAttr(600)] }, attributes: {} };
  const tex = mkTexture(4, 4, 'bitmap');
  const mat = { map: tex };
  const root = mkGroup([mkMesh('a', { geo, mats: mat }), mkMesh('b', { geo, mats: mat })]);
  const s = releaseCpuAfterUpload(root);
  assert.equal(s.morphBytes, 600 * 4, 'shared geometry released once');
  assert.equal(s.bitmapsClosed, 1, 'shared texture closed once');
});

// ---- disposeVRMScene (persona switch) --------------------------------------
test('a persona switch disposes shared geometry/material exactly once', () => {
  let geoDisposed = 0, matDisposed = 0;
  const geo = { dispose() { geoDisposed++; } };
  const mat = { dispose() { matDisposed++; }, map: mkTexture(4, 4, 'bitmap') };
  const root = mkGroup([mkMesh('a', { geo, mats: mat }), mkMesh('b', { geo, mats: mat })]);
  const deep = [];
  const s = disposeVRMScene(root, (r) => deep.push(r));
  assert.equal(geoDisposed, 1, 'geometry disposed exactly once');
  assert.equal(matDisposed, 1, 'material disposed exactly once');
  assert.equal(s.imagesClosed, 1);
  assert.deepEqual(deep, [root], "three's deepDispose must still run");
});

test('disposeVRMScene disposes textures and works without deepDispose', () => {
  const tex = mkTexture(4, 4, 'img');
  const mat = { dispose() {}, uniforms: { t: { value: tex } } };
  const s = disposeVRMScene(mkGroup([mkMesh('m', { geo: null, mats: mat })]), null);
  assert.equal(tex.disposed, 1);
  assert.equal(s.geometries, 0);
});

// ---- releaseVoiceElement -----------------------------------------------------
test('voice element releases its media resource after playback', () => {
  const calls = [];
  const voice = {
    currentSrc: '/clip.wav?n=1',
    removeAttribute: (k) => calls.push(['rm', k]),
    load: () => calls.push(['load']),
  };
  assert.equal(releaseVoiceElement(voice, '/clip.wav?n=1'), true);
  assert.deepEqual(calls, [['rm', 'src'], ['load']]);
});

test('voice release is skipped when the next clip already took the element', () => {
  const calls = [];
  const voice = {
    currentSrc: '/clip.wav?n=2',   // new reply already queued
    removeAttribute: (k) => calls.push(['rm', k]),
    load: () => calls.push(['load']),
  };
  assert.equal(releaseVoiceElement(voice, '/clip.wav?n=1'), false);
  assert.deepEqual(calls, [], 'must not interrupt the next reply');
});

// ---- page wiring regression guards ------------------------------------------
test('every headless chromium launch is muted (owner rule: captures are silent)', async () => {
  const { readFileSync } = await import('node:fs');
  for (const tool of ['capture_frames.py', 'wave_check.py', 'actions_check.py',
                      'listen_timing_check.py']) {
    const src = readFileSync(new URL(`../tools/${tool}`, import.meta.url), 'utf8');
    assert.match(src, /--mute-audio/, `${tool} must launch chromium with --mute-audio`);
  }
  const cap = readFileSync(new URL('../tools/capture_frames.py', import.meta.url), 'utf8');
  assert.match(cap, /assert "--mute-audio" in cmd/,
    'capture_frames.py must hard-assert the mute flag before launch');
});

test('the page schedules the release after rendered frames, not at attach', async () => {
  const { readFileSync } = await import('node:fs');
  const html = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
  assert.match(html, /releasePending = \{ vrm, after: -1 \}/,
    'attach must schedule the CPU release (armed by the render loop, not during module eval)');
  assert.match(html, /releasePending\.after = framesRendered \+ 5/,
    'the render loop must arm the release a few frames out');
  assert.match(html, /framesRendered >= releasePending\.after/,
    'the render loop must fire the pending release once frames are up');
  assert.match(html, /disposeVRMScene\(vrm\.scene, VRMUtils\.deepDispose\)/,
    'persona switch must run the full teardown, not only deepDispose');
  assert.match(html, /releaseVoiceElement\(voice, voice\.currentSrc\)/,
    'voice ended must release the media resource');
});
