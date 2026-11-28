// Unit tests for js/morphprune.js — duck-typed three/three-vrm fixtures,
// no DOM, no three. Run: cd client && /usr/bin/node --test js/
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { pruneMorphs, packedMorphBytes, shareIdenticalGeometries } from './morphprune.js';

// ── fixtures ───────────────────────────────────────────────────────────────

function attr(vals) {
  return { array: Float32Array.from(vals), count: vals.length / 3, itemSize: 3 };
}

/** Geometry with `morphs` dense morph targets (position + normal), vertices
 *  distinct per morph so arrays are identity-comparable. */
function makeGeometry(verts, morphs) {
  const g = {
    attributes: { position: { count: verts } },
    morphAttributes: { position: [], normal: [] },
    morphTargetsRelative: true,
    userData: {},
  };
  for (let m = 0; m < morphs; m++) {
    g.morphAttributes.position.push(attr(new Array(verts * 3).fill(m + 1)));
    g.morphAttributes.normal.push(attr(new Array(verts * 3).fill(-(m + 1))));
  }
  return g;
}

function makeMesh(name, geometry) {
  const n = geometry.morphAttributes.position.length;
  return {
    name, isMesh: true, isSkinnedMesh: true, geometry,
    morphTargetInfluences: new Array(n).fill(0).map((_, i) => (i + 1) / 100),
    morphTargetDictionary: Object.fromEntries(
      Array.from({ length: n }, (_, i) => [`${name}_m${i}`, i])),
    children: [],
  };
}

function makeRoot(nodes) {
  return {
    children: nodes,
    traverse(fn) {
      const walk = (o) => { fn(o); (o.children || []).forEach(walk); };
      this.children.forEach(walk);
    },
  };
}

/** three-vrm 3.4.x VRMExpression stand-in (binds getter returns the live
 *  array, like upstream) + VRMExpressionMorphTargetBind stand-in. */
function makePreset(name) {
  return {
    expressionName: name, _binds: [],
    get binds() { return this._binds; },
    addBind(b) { this._binds.push(b); },
  };
}
function makeBind(primitives, index, weight = 1) {
  return {
    primitives, index, weight,
    applyWeight(w) {
      for (const p of primitives) {
        const a = p.morphTargetInfluences;
        if (a != null && a[this.index] != null) a[this.index] += this.weight * w;
      }
    },
    clearAppliedWeight() {
      for (const p of primitives) {
        const a = p.morphTargetInfluences;
        if (a != null && a[this.index] != null) a[this.index] = 0;
      }
    },
  };
}
function makeManager(presets) {
  return { get expressions() { return this._expressions.concat(); }, _expressions: presets };
}
function makeVRM(nodes, presets) {
  return { scene: makeRoot(nodes), expressionManager: makeManager(presets) };
}

// ── packed byte math (WebGLMorphtargets: verts x attrsPerMorph x 4 floats
//    x RGBA32F, one layer per morph, wrapped at maxTextureSize) ───────────

test('packedMorphBytes matches WebGLMorphtargets sizing', () => {
  const g = makeGeometry(100, 5);   // pos+normal -> 100*2*4=800 floats wide
  assert.equal(packedMorphBytes(g, 2048), 800 * 1 * 5 * 16);
  const big = makeGeometry(4000, 2100);   // 4000*2*4=32000 > 2048
  assert.equal(packedMorphBytes(big, 2048), 2048 * Math.ceil(32000 / 2048) * 2100 * 16);
  assert.equal(packedMorphBytes(makeGeometry(10, 0)), 0);
});

// ── pruning + index remap ──────────────────────────────────────────────────

test('unbound morphs are pruned, binds remapped, kept data identical (VRM1 style)', () => {
  const g1 = makeGeometry(4, 6);
  const g2 = makeGeometry(3, 2);
  const m1 = makeMesh('face', g1);
  const m2 = makeMesh('eyes', g2);
  const pHappy = makePreset('happy');
  pHappy.addBind(makeBind([m1], 2, 1));
  const pAA = makePreset('aa');
  pAA.addBind(makeBind([m2], 0, 1));
  pAA.addBind(makeBind([m2], 1, 0.5));
  const vrm = makeVRM([m1, m2], [pHappy, pAA]);
  const keptPos1 = g1.morphAttributes.position[2];
  const keptPos20 = g2.morphAttributes.position[0];
  const keptPos21 = g2.morphAttributes.position[1];

  const stats = pruneMorphs(vrm, { maxTextureSize: 8192 });
  assert.equal(stats.enabled, true);
  assert.equal(stats.presets, 2);
  assert.equal(stats.binds, 3);
  assert.equal(stats.morphsBefore, 8);
  assert.equal(stats.morphsAfter, 3);
  assert.equal(stats.meshes, 2);

  // geometry arrays: kept subset, SAME attribute objects, in old order
  assert.deepEqual(g1.morphAttributes.position, [keptPos1]);
  assert.deepEqual(g2.morphAttributes.position, [keptPos20, keptPos21]);
  assert.equal(g1.morphAttributes.position[0].array[0], 3);   // morph idx 2 -> vals 3
  assert.equal(g2.morphAttributes.normal.length, 2);           // normals kept by default

  // influences shrink with the kept subset, old values preserved
  assert.deepEqual(m1.morphTargetInfluences, [0.03]);          // old idx 2 -> 3/100
  assert.deepEqual(m2.morphTargetInfluences, [0.01, 0.02]);    // old idx 0,1
  // dictionary: pruned + remapped
  assert.deepEqual(m1.morphTargetDictionary, { face_m2: 0 });
  assert.deepEqual(m2.morphTargetDictionary, { eyes_m0: 0, eyes_m1: 1 });

  // binds remapped
  assert.equal(pHappy.binds[0].index, 0);
  assert.equal(pAA.binds[0].index, 0);
  assert.equal(pAA.binds[1].index, 1);

  // keptOld maps new -> old for the harness round-trip check
  const geos = stats.geometries.sort((a, b) => b.before - a.before);
  assert.deepEqual(geos[0].keptOld, [2]);
  assert.deepEqual(geos[1].keptOld, [0, 1]);

  // applying a preset now writes EXACTLY the old-index influence value
  m1.morphTargetInfluences = [0];
  pHappy.binds[0].applyWeight(1);
  assert.deepEqual(m1.morphTargetInfluences, [1]);
  m2.morphTargetInfluences = [0, 0];
  for (const b of pAA.binds) b.applyWeight(1);
  assert.deepEqual(m2.morphTargetInfluences, [1, 0.5]);
});

test('VRM0-style binds behave the same; color binds untouched', () => {
  const g = makeGeometry(2, 4);
  const m = makeMesh('body', g);
  const p = makePreset('blink');
  p.addBind(makeBind([m], 3, 1));
  const colorBind = { material: {}, type: 'Color', index: 99 };   // not a morph bind
  p._binds.push(colorBind);
  const vrm = makeVRM([m], [p]);
  const stats = pruneMorphs(vrm, {});
  assert.equal(stats.binds, 1);                       // the color bind is not a morph bind
  assert.equal(m.morphTargetInfluences.length, 1);
  assert.equal(p.binds[0].index, 0);
  assert.equal(p.binds[1], colorBind);                // untouched, still there
  assert.equal(p.binds.length, 2);
});

test('geometry shared by meshes: one index space for both meshes', () => {
  const g = makeGeometry(3, 5);
  const a = makeMesh('front', g);
  const b = makeMesh('back', g);
  const p = makePreset('happy');
  p.addBind(makeBind([a], 4, 1));        // bound via mesh A only
  const p2 = makePreset('blinkLeft');
  p2.addBind(makeBind([b], 1, 1));       // bound via mesh B, same geometry
  const vrm = makeVRM([a, b], [p, p2]);
  pruneMorphs(vrm, {});
  assert.deepEqual(a.morphTargetInfluences, [0.02, 0.05]);   // old 1,4
  assert.deepEqual(b.morphTargetInfluences, [0.02, 0.05]);
  assert.deepEqual(a.morphTargetDictionary, { front_m1: 0, front_m4: 1 });
  assert.equal(p.binds[0].index, 1);
  assert.equal(p2.binds[0].index, 0);
});

test('mesh with no kept morph loses morphs entirely (keys deleted)', () => {
  const g1 = makeGeometry(2, 3);        // bound
  const g2 = makeGeometry(2, 7);        // never bound
  const m1 = makeMesh('a', g1);
  const m2 = makeMesh('b', g2);
  const p = makePreset('aa');
  p.addBind(makeBind([m1], 1, 1));
  const vrm = makeVRM([m1, m2], [p]);
  const stats = pruneMorphs(vrm, { maxTextureSize: 8192 });
  assert.ok(!('position' in g2.morphAttributes) && !('normal' in g2.morphAttributes));
  assert.deepEqual(m2.morphTargetInfluences, []);
  assert.deepEqual(m2.morphTargetDictionary, {});
  assert.ok(stats.geometries.find((e) => e.before === 7 && e.after === 0));
  // the bound geometry still counts its share of bytes
  assert.ok(stats.packedBytesAfter > 0);
});

test('preset with zero registered expressions prunes EVERYTHING (Furina case)', () => {
  const g = makeGeometry(10, 2100);
  const m = makeMesh('all', g);
  const vrm = makeVRM([m], []);
  const stats = pruneMorphs(vrm, {});
  assert.equal(stats.morphsBefore, 2100);
  assert.equal(stats.morphsAfter, 0);
  assert.equal(stats.packedBytesAfter, 0);
  assert.ok(stats.packedBytesBefore > 1e6);
  assert.ok(!('position' in g.morphAttributes));
});

test('enabled:false measures only (prune=0 QA runs)', () => {
  const g = makeGeometry(4, 6);
  const m = makeMesh('x', g);
  const p = makePreset('happy');
  p.addBind(makeBind([m], 2, 1));
  const vrm = makeVRM([m], [p]);
  const stats = pruneMorphs(vrm, { enabled: false, maxTextureSize: 8192 });
  assert.equal(stats.morphsBefore, 6);
  assert.equal(stats.morphsAfter, 6);
  assert.equal(stats.packedBytesBefore, stats.packedBytesAfter);
  assert.equal(g.morphAttributes.position.length, 6);
  assert.equal(m.morphTargetInfluences.length, 6);
  assert.equal(p.binds[0].index, 2);
});

test('dropNormals removes the normal morph set (halves packed bytes per morph)', () => {
  const mk = () => {
    const g = makeGeometry(4, 3);
    const m = makeMesh('x', g);
    const p = makePreset('blink');
    p.addBind(makeBind([m], 1, 1));
    return pruneMorphs(makeVRM([m], [p]), { maxTextureSize: 8192 });
  };
  const keep = mk();
  const stats = mk2drop();
  function mk2drop() {
    const g = makeGeometry(4, 3);
    const m = makeMesh('x', g);
    const p = makePreset('blink');
    p.addBind(makeBind([m], 1, 1));
    const vrm = makeVRM([m], [p]);
    const st = pruneMorphs(vrm, { dropNormals: true, maxTextureSize: 8192 });
    assert.ok(!('normal' in g.morphAttributes));
    assert.equal(g.morphAttributes.position.length, 1);
    assert.equal(st.normalAttrsDropped, 3);
    return st;
  }
  // SAME kept subset (1 morph): dropping normals halves the texture exactly
  assert.equal(stats.packedBytesAfter * 2, keep.packedBytesAfter);
  assert.equal(stats.packedBytesBefore, keep.packedBytesBefore);
});

test('bind over primitives with diverging kept indices SPLITS', () => {
  const g1 = makeGeometry(2, 5);
  const g2 = makeGeometry(2, 5);
  const m1 = makeMesh('a', g1);
  const m2 = makeMesh('b', g2);
  const p = makePreset('lookUp');
  p.addBind(makeBind([m1, m2], 3, 1));        // both share old index 3
  const other = makePreset('other');
  other.addBind(makeBind([m1], 0, 1));        // extra keep ONLY on g1 -> remap diverges
  const vrm = makeVRM([m1, m2], [p, other]);
  const stats = pruneMorphs(vrm, {});
  assert.equal(stats.splits, 1);
  assert.deepEqual(g1.morphAttributes.position.length, 2);   // kept old 0,3
  assert.deepEqual(g2.morphAttributes.position.length, 1);   // kept old 3
  assert.equal(p.binds.length, 2);
  const [b1, b2] = p.binds;
  assert.equal(b1.weight, 1);
  const prim0 = b1.primitives[0], prim1 = b2.primitives[0];
  m1.morphTargetInfluences = [0, 0];
  m2.morphTargetInfluences = [0];
  for (const b of p.binds) b.applyWeight(1);
  if (prim0 === m1) {
    assert.equal(b1.index, 1);                 // old 3 -> new 1 on g1
    assert.equal(b2.index, 0);                 // old 3 -> new 0 on g2
  } else {
    assert.equal(b2.index, 1);
    assert.equal(b1.index, 0);
  }
  assert.deepEqual(m1.morphTargetInfluences, [0, 1]);
  assert.deepEqual(m2.morphTargetInfluences, [1]);
});

test('out-of-range bind index stays a no-op', () => {
  const g = makeGeometry(2, 2);
  const m = makeMesh('x', g);
  const p = makePreset('ghost');
  p.addBind(makeBind([m], 7, 1));            // loader-time invalid index
  const good = makePreset('aa');
  good.addBind(makeBind([m], 1, 1));
  const vrm = makeVRM([m], [p, good]);
  pruneMorphs(vrm, {});
  assert.equal(p.binds[0].index, -1);
  m.morphTargetInfluences = [0];
  p.binds[0].applyWeight(1);
  assert.deepEqual(m.morphTargetInfluences, [0]);   // still a no-op, as before
  assert.equal(good.binds[0].index, 0);
});

test('pruneMorphs survives an expression-less / scene-less input', () => {
  assert.equal(pruneMorphs(null).morphsBefore, 0);
  assert.equal(pruneMorphs({}).morphsBefore, 0);
});

test('shareIdenticalGeometries re-points content-identical duplicates (Android dedupe)', () => {
  const gA = makeGeometry(4, 3);
  const gB = makeGeometry(4, 3);          // identical CONTENT, different object
  const gC = makeGeometry(4, 2);          // different morph count
  const mA = makeMesh('body_a', gA);
  const mB = makeMesh('body_b', gB);
  const mC = makeMesh('body_c', gC);
  const root = makeRoot([mA, mB, mC]);
  const n = shareIdenticalGeometries(root);
  assert.equal(n, 1);
  assert.equal(mB.geometry, gA);
  assert.equal(mA.geometry, gA);
  assert.equal(mC.geometry, gC);          // not identical -> untouched
  assert.equal(shareIdenticalGeometries(null), 0);
});

test('keepPreset drops whole expression families (Android pane budget)', () => {
  const g = makeGeometry(4, 4);
  const m = makeMesh('face', g);
  const pAA = makePreset('aa');
  pAA.addBind(makeBind([m], 0, 1));
  const pBlink = makePreset('blink');
  pBlink.addBind(makeBind([m], 1, 1));
  const pAngry = makePreset('angry');
  pAngry.addBind(makeBind([m], 2, 1));
  const pSad = makePreset('sad');
  pSad.addBind(makeBind([m], 3, 1));
  const vrm = makeVRM([m], [pAA, pBlink, pAngry, pSad]);
  const keptAA = g.morphAttributes.position[0];
  const keptBlink = g.morphAttributes.position[1];

  const stats = pruneMorphs(vrm, {
    maxTextureSize: 8192,
    keepPreset: (n) => /^(aa|ih|ou|ee|oh|blink|blink_lid|happy)$/i.test(String(n || '')),
  });
  assert.equal(stats.binds, 2);            // angry/sad binds dropped
  assert.equal(stats.morphsAfter, 2);
  assert.deepEqual(g.morphAttributes.position, [keptAA, keptBlink]);
  assert.equal(pAA.binds[0].index, 0);
  assert.equal(pBlink.binds[0].index, 1);
  // dropped presets remap to -1 => setting them is a silent no-op, no crash
  assert.equal(pAngry.binds[0].index, -1);
  m.morphTargetInfluences = [0, 0];
  pAngry.binds[0].applyWeight(1);
  assert.deepEqual(m.morphTargetInfluences, [0, 0]);
  // no filter => every bound preset kept (desktop path unchanged)
  const vrm2 = (() => {
    const g2 = makeGeometry(4, 4);
    const m2 = makeMesh('face', g2);
    const a = makePreset('aa'); a.addBind(makeBind([m2], 0, 1));
    const b = makePreset('angry'); b.addBind(makeBind([m2], 1, 1));
    return { scene: makeRoot([m2]), expressionManager: { expressions: [a, b] } };
  })();
  assert.equal(pruneMorphs(vrm2, { maxTextureSize: 8192 }).morphsAfter, 2);
});

// ── Android adaptive expressions (docs/ANDROID.md A3, owner review 28 Nov) ─

import { estimatePackedBytes, androidKeepPreset, ANDROID_EXPR_BUDGET_BYTES,
         ANDROID_MIN_PRESET } from './morphprune.js';

/** One face mesh, one bind per named preset, indices 0..names.length-1. */
function makeExprVRM(verts, morphs, names) {
  const g = makeGeometry(verts, morphs);
  const m = makeMesh('face', g);
  const presets = names.map((n, i) => {
    const p = makePreset(n);
    p.addBind(makeBind([m], i, 1));
    return p;
  });
  return { vrm: makeVRM([m], presets), g };
}

const ALL_EXPR = ['aa', 'ih', 'ou', 'ee', 'oh', 'blink', 'blink_l', 'blink_r',
                  'happy', 'angry', 'sad', 'relaxed', 'surprised'];

test('estimatePackedBytes measures the kept subset without mutating', () => {
  const { vrm, g } = makeExprVRM(100, 20, ALL_EXPR);   // 13 presets, 20 morphs
  const before = packedMorphBytes(g);                  // all 20 layers
  const all = estimatePackedBytes(vrm, { maxTextureSize: 8192 });
  // 13 bound morphs on a 100-vert pos+normal geo: 800 floats wide, 1 layer tall
  assert.equal(all, 800 * 13 * 16);
  assert.ok(all < before, 'the estimate is the bound subset, not the raw morph set');
  const min = estimatePackedBytes(vrm, {
    maxTextureSize: 8192, keepPreset: (n) => ANDROID_MIN_PRESET.test(String(n)),
  });
  // visemes + blink + happy = 9 of the 13 presets
  assert.equal(min, 800 * 9 * 16);
  // measurement changed nothing (a second identical pass proves it):
  assert.equal(estimatePackedBytes(vrm, { maxTextureSize: 8192 }), all);
  assert.equal(packedMorphBytes(g), before);
});

test('androidKeepPreset: all presets when the estimate fits 48 MB', () => {
  const d = androidKeepPreset(ANDROID_EXPR_BUDGET_BYTES);      // exactly on budget
  assert.equal(d.mode, 'all');
  for (const n of ['aa', 'blink', 'happy', 'angry', 'sad', 'relaxed', 'surprised']) {
    assert.ok(d.keepPreset(n), n + ' kept in all-mode');
  }
});

test('androidKeepPreset: falls back to visemes+blink+happy over budget', () => {
  const d = androidKeepPreset(ANDROID_EXPR_BUDGET_BYTES + 1);
  assert.equal(d.mode, 'minimal');
  for (const n of ['aa', 'ih', 'ou', 'ee', 'oh', 'blink', 'blink_lid', 'happy']) {
    assert.ok(d.keepPreset(n), n + ' survives the fallback');
  }
  for (const n of ['angry', 'sad', 'relaxed', 'surprised', 'neutral', '']) {
    assert.ok(!d.keepPreset(n), n + ' dropped in minimal-mode');
  }
  assert.ok(!d.keepPreset(undefined));
});

test('a small rig keeps every expression, a Jahoda-sized rig does not', () => {
  // 13 presets on a 15k-vertex pos+normal rig (asuka/Mochi class):
  const small = makeExprVRM(15000, 40, ALL_EXPR);
  const smallAll = estimatePackedBytes(small.vrm, { maxTextureSize: 2048 });
  assert.ok(smallAll <= ANDROID_EXPR_BUDGET_BYTES, `small rig fits: ${smallAll}`);
  assert.equal(androidKeepPreset(smallAll).mode, 'all');
  // a 150k-vertex rig with 13 presets (Jahoda class: on the device her
  // all-preset packed texture busts this budget several times over)
  const big = makeExprVRM(150000, 300, ALL_EXPR);
  const bigAll = estimatePackedBytes(big.vrm, { maxTextureSize: 2048 });
  assert.ok(bigAll > ANDROID_EXPR_BUDGET_BYTES, `big rig busts: ${bigAll}`);
  assert.equal(androidKeepPreset(bigAll).mode, 'minimal');
});

test('the decision flows into pruneMorphs end to end', () => {
  const { vrm } = makeExprVRM(100, 20, ALL_EXPR);
  const all = estimatePackedBytes(vrm, { maxTextureSize: 8192 });
  const { mode, keepPreset } = androidKeepPreset(all);
  assert.equal(mode, 'all');
  const stats = pruneMorphs(vrm, { maxTextureSize: 8192, keepPreset });
  assert.equal(stats.morphsAfter, ALL_EXPR.length);   // every bound preset kept
});
