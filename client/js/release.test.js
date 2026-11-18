// node --test js/release.test.js   (system node, no DOM, no three)
// Covers the CPU-release logic of js/release.js: morph/texture/image freeing
// after upload, exact-once disposal semantics on persona switches, and audio
// element release after playback.
import test from 'node:test';
import assert from 'node:assert/strict';
import {
  texturesOf, dropTextureImage, releaseCpuAfterUpload, disposeVRMScene,
  releaseVoiceElement, cacheBoundingVolumes, planContextRestore, avatarUrlFor,
  capTextureImages, armFetchBodyGuard,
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

// ---- bounding volumes (Fix 2) -----------------------------------------------
// Faithful mini-port of three's lazy bounds math: every read goes through
// the attribute's typed array, so an out-of-range index (the EMPTY_F32 the
// release swaps in, while attribute.count stays at its construction value)
// yields undefined -> NaN, exactly like BufferGeometry.computeBoundingBox/
// computeBoundingSphere and Mesh.getVertexPosition behave on a released mesh.
const readV3 = (attr, i) => [attr.array[i * 3], attr.array[i * 3 + 1], attr.array[i * 3 + 2]];
const boxNew = () => ({ min: [Infinity, Infinity, Infinity], max: [-Infinity, -Infinity, -Infinity] });
const boxExpand = (box, v) => {
  for (let k = 0; k < 3; k++) {
    box.min[k] = Math.min(box.min[k], v[k]);   // Math.min propagates NaN
    box.max[k] = Math.max(box.max[k], v[k]);
  }
};
const boxFinite = (b) => b && b.min.every(Number.isFinite) && b.max.every(Number.isFinite);
const sphereFinite = (s) => s && Number.isFinite(s.radius)
  && Number.isFinite(s.center[0]) && Number.isFinite(s.center[1]) && Number.isFinite(s.center[2]);
const sphereFrom = (pts) => {
  const center = [0, 0, 0];
  let radius = 0;
  for (const v of pts) {
    for (let k = 0; k < 3; k++) radius = Math.max(radius, Math.hypot(v[k] - center[k]));
  }
  return { center, radius };
};

const mkGeoB = () => {
  const g = {
    attributes: { position: { count: 2, itemSize: 3, array: new Float32Array([0, 0, 0, 1, 2, 3]) } },
    morphAttributes: { position: [{ count: 2, itemSize: 3, array: new Float32Array([10, 20, 30, -1, -2, -3]) }] },
    boundingBox: null, boundingSphere: null,
    computed: 0, sawMorphBytes: [],   // evidence: byteLength alive at compute time
  };
  g.computeBoundingBox = () => {
    g.computed++;
    g.sawMorphBytes.push(g.morphAttributes.position[0].array.byteLength);
    const box = boxNew();
    for (let i = 0; i < 2; i++) boxExpand(box, readV3(g.attributes.position, i));
    for (const m of g.morphAttributes.position)          // three folds morphs in
      for (let i = 0; i < m.count; i++) boxExpand(box, readV3(m, i));
    g.boundingBox = box;
  };
  g.computeBoundingSphere = () => {
    if (g.boundingBox === null) g.computeBoundingBox();
    const pts = [readV3(g.attributes.position, 0), readV3(g.attributes.position, 1),
                 readV3(g.morphAttributes.position[0], 0), readV3(g.morphAttributes.position[0], 1)];
    const s = sphereFrom(pts);
    g.boundingSphere = s;   // NaN propagates exactly like three's radius loop
  };
  return g;
};

const mkSkelB = (geo, name = 'Skinned') => {
  const o = {
    name, isMesh: true, isSkinnedMesh: true, geometry: geo, material: [],
    morphTargetInfluences: [0.5],   // live expression: getVertexPosition reads morphs
    boundingBox: null, boundingSphere: null, sawMorphBytes: [],
    traverse(fn) { fn(this); },
  };
  o.getVertexPosition = (i) => {   // Mesh.getVertexPosition + influence weighting
    const v = readV3(geo.attributes.position, i);
    const inf = o.morphTargetInfluences[0];
    if (inf !== 0) {
      const d = readV3(geo.morphAttributes.position[0], i);
      for (let k = 0; k < 3; k++) v[k] += d[k] * inf;
    }
    return v;
  };
  o.computeBoundingBox = () => {
    o.sawMorphBytes.push(geo.morphAttributes.position[0].array.byteLength);
    const box = boxNew();
    for (let i = 0; i < 2; i++) boxExpand(box, o.getVertexPosition(i));
    o.boundingBox = box;
  };
  o.computeBoundingSphere = () => {
    o.sawMorphBytes.push(geo.morphAttributes.position[0].array.byteLength);
    o.boundingSphere = sphereFrom([o.getVertexPosition(0), o.getVertexPosition(1)]);
  };
  return o;
};

test('a release caches bounding volumes while the arrays are alive, so cached bounds stay finite', () => {
  const geo = mkGeoB();
  const skinned = mkSkelB(geo);
  const s = releaseCpuAfterUpload(mkGroup([skinned]));
  assert.deepEqual(s.boundsCached, { geometries: 1, skinned: 1 });
  // arrays are gone ...
  assert.equal(geo.morphAttributes.position[0].array.byteLength, 0, 'morph array released');
  // ... but every cache later readers hit is populated and FINITE
  assert.ok(boxFinite(geo.boundingBox), 'geometry.boundingBox must be finite');
  assert.ok(sphereFinite(geo.boundingSphere), 'geometry.boundingSphere must be finite');
  assert.ok(boxFinite(skinned.boundingBox), 'skinned mesh boundingBox must be finite');
  assert.ok(sphereFinite(skinned.boundingSphere), 'skinned mesh boundingSphere must be finite');
  // ordering proof: every compute saw NON-EMPTY morph arrays
  assert.ok(geo.sawMorphBytes.length > 0 && geo.sawMorphBytes.every((b) => b > 0),
    'geometry bounds must be computed BEFORE the morph arrays are emptied');
  assert.ok(skinned.sawMorphBytes.length > 0 && skinned.sawMorphBytes.every((b) => b > 0),
    'skinned-mesh bounds must be computed BEFORE the morph arrays are emptied');
});

test('bounding volumes recomputed AFTER a release would be NaN (why the cache pass matters)', () => {
  const geo = mkGeoB();
  releaseCpuAfterUpload(mkGroup([mkSkelB(geo)]));
  geo.boundingBox = null;   // pretend the cache was never filled: three recomputes
  geo.computeBoundingBox();
  assert.ok(!boxFinite(geo.boundingBox), 'empty-array recompute must poison the box with NaN');
});

test('cacheBoundingVolumes computes only null caches, once per shared geometry', () => {
  const geo = mkGeoB();
  const a = mkSkelB(geo, 'a');
  const b = mkSkelB(geo, 'b');          // shares the geometry
  const root = mkGroup([a, b]);
  const s1 = cacheBoundingVolumes(root);
  assert.equal(geo.computed, 1, 'shared geometry computed exactly once');
  assert.deepEqual(s1, { geometries: 1, skinned: 2 });
  const box = a.boundingBox, sphere = a.boundingSphere;
  const s2 = cacheBoundingVolumes(root);
  assert.deepEqual(s2, { geometries: 0, skinned: 0 }, 'warm caches must not recompute');
  assert.equal(a.boundingBox, box);
  assert.equal(a.boundingSphere, sphere);
  assert.equal(geo.computed, 1);
});

test('a second release pass re-computes nothing (caches already warm)', () => {
  const root = mkGroup([mkSkelB(mkGeoB())]);
  const first = releaseCpuAfterUpload(root);
  assert.deepEqual(first.boundsCached, { geometries: 1, skinned: 1 });
  const second = releaseCpuAfterUpload(root);
  assert.deepEqual(second.boundsCached, { geometries: 0, skinned: 0 });
});

// ---- WebGL context-loss recovery (Fix 1) ------------------------------------
test('planContextRestore: the decision table', () => {
  // a released VRM is attached -> the broken scene must be REPLACED, not
  // merely re-rendered (three alone would rebuild morphs from empty arrays)
  assert.equal(planContextRestore({ vrmAttached: true, reLoadInFlight: false }),
               'reload-avatar');
  // nothing attached yet: the startup load loop keeps retrying; nothing lost
  assert.equal(planContextRestore({ vrmAttached: false, reLoadInFlight: false }), 'none');
  // Chromium may fire the restore event more than once: never two re-loads
  assert.equal(planContextRestore({ vrmAttached: true, reLoadInFlight: true }), 'none');
  assert.equal(planContextRestore({}), 'none', 'defaults: nothing attached, nothing in flight');
});

test('avatarUrlFor refetches the exact body the page is showing', () => {
  // initial load (no persona key): the plain active-avatar URL
  assert.equal(avatarUrlFor(null), 'avatar.vrm');
  assert.equal(avatarUrlFor(undefined), 'avatar.vrm');
  // a persona event body: the SAME versioned URL (cache-buster included,
  // ':' percent-encoded exactly like the persona handler builds it)
  assert.equal(avatarUrlFor('rigA:2'), 'avatar.vrm?v=rigA%3A2');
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

test('the page recovers the released avatar after a WebGL context restore', async () => {
  const { readFileSync } = await import('node:fs');
  const html = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
  assert.match(html, /addEventListener\('webglcontextlost'/,
    'the canvas must listen for webglcontextlost');
  assert.match(html, /webglcontextlost[\s\S]{0,400}?e\.preventDefault\(\)/,
    'the lost handler must preventDefault or no restore event ever fires');
  assert.match(html, /addEventListener\('webglcontextrestored'/,
    'the canvas must listen for webglcontextrestored');
  assert.match(html, /planContextRestore\(\{ vrmAttached: !!vrm, reLoadInFlight: ctxReLoading \}\)/,
    'the restore decision must come from the tested planContextRestore table');
  assert.match(html, /loadVRM\(avatarUrlFor\(attachedKey\)\)/,
    'recovery must re-load the CURRENT persona from its exact URL');
  assert.match(html, /location\.reload\(\);  \/\/ the persona switch's own recovery path/,
    'a failed re-load must fall back to location.reload()');
  assert.match(html, /getExtension\('WEBGL_lose_context'\)/,
    'the ?ctxloss= headless hook must drive WEBGL_lose_context');
});

// ---- capTextureImages (optional texture downscale, docs/MEMORY.md r2) ----

const fakeCanvases = [];
function fakeCanvasFactory(w, h) {
  const drawn = [];
  const c = {
    width: w, height: h,
    getContext: () => ({
      imageSmoothingEnabled: false,
      clearRect() {},
      drawImage(img, x, y, dw, dh) { drawn.push({ img, dw, dh }); },
    }),
    _drawn: drawn,
  };
  fakeCanvases.push(c);
  return c;
}

test('capTextureImages downscales oversized textures and closes the bitmap', () => {
  const big = mkTexture(2048, 2048, 'bitmap');
  const small = mkTexture(512, 512);
  const bmp = big.image;
  const mesh = mkMesh('body', { geo: null, mats: { map: big, uniforms: { shadowMat: { value: small } } } });
  const stats = capTextureImages(mkGroup([mesh]), 1024, fakeCanvasFactory);
  assert.equal(stats.downscaled, 1);
  assert.equal(stats.kept, 1);
  assert.equal(big.image.width, 1024);
  assert.equal(big.image.height, 1024);
  assert.equal(bmp.closed, 1);                           // old ImageBitmap freed
  assert.equal(small.image.width, 512);                 // under cap untouched
  assert.equal(stats.bytesBefore, (2048 * 2048 + 512 * 512) * 4);
  assert.equal(stats.bytesAfter, (1024 * 1024 + 512 * 512) * 4);
});

test('capTextureImages: 0 cap is a no-op, shared textures capped once', () => {
  const big = mkTexture(2048, 1024, 'bitmap');
  const m1 = mkMesh('a', { geo: null, mats: { map: big } });
  const m2 = mkMesh('b', { geo: null, mats: { map: big } });
  assert.equal(capTextureImages(mkGroup([m1, m2]), 0, fakeCanvasFactory).downscaled, 0);
  const st = capTextureImages(mkGroup([m1, m2]), 1024, fakeCanvasFactory);
  assert.equal(st.downscaled, 1);                        // shared texture: once
  assert.equal(big.image.width, 1024);
  assert.equal(big.image.height, 512);                   // aspect preserved
});

// ---- armFetchBodyGuard -----------------------------------------------------
// Duck-typed window: fetch returns a fake Response; setTimeout is real.
const mkWin = () => {
  const calls = [];
  const win = {
    fetch: (input, init) => {
      const body = { bodyUsed: false, cancelled: 0, cancel() { this.cancelled++; this.bodyUsed = true; return Promise.resolve(); } };
      const resp = { body: calls.length % 2 === 0 ? body : null, bodyUsed: false };
      calls.push({ input, init, resp, body });
      return Promise.resolve(resp);
    },
    setTimeout: (fn, ms) => setTimeout(fn, ms),
  };
  return { win, calls };
};
const tick = (ms = 30) => new Promise((r) => setTimeout(r, ms));

test('armFetchBodyGuard cancels a POST body nobody read', async () => {
  const { win, calls } = mkWin();
  assert.equal(armFetchBodyGuard(win, 5), 'armed');
  await win.fetch('/done', { method: 'POST' });
  await tick();
  assert.equal(calls[0].body.cancelled, 1);            // fire-and-forget released
  assert.equal(armFetchBodyGuard(win, 5), 'already');   // idempotent
});

test('armFetchBodyGuard leaves a GET body alone', async () => {
  const { win, calls } = mkWin();
  armFetchBodyGuard(win, 5);
  await win.fetch('/next');
  await tick();
  assert.equal(calls[0].body.cancelled, 0);
});

test('armFetchBodyGuard does not cancel a body the caller consumed first', async () => {
  const { win, calls } = mkWin();
  armFetchBodyGuard(win, 30);
  const r = await win.fetch('/say', { method: 'POST', body: '{}' });
  r.bodyUsed = true;                                    // like a real .json()
  await tick(80);
  assert.equal(calls[0].body.cancelled, 0);
});

test('armFetchBodyGuard survives a rejecting fetch and a bodiless response', async () => {
  const win = {
    fetch: () => Promise.reject(new Error('offline')),
    setTimeout: (fn, ms) => setTimeout(fn, ms),
  };
  assert.equal(armFetchBodyGuard(win, 5), 'armed');
  await win.fetch('/done', { method: 'POST' }).catch(() => {});
  await tick();                                          // no unhandled rejection
});
