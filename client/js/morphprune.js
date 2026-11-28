// Morph-target pruning for loaded VRMs (docs/MEMORY.md round 2).
//
// A PMX-converted VRM carries ~2100 blendshape morphs, but the page can only
// ever drive morphs that a VRM EXPRESSION binds: three-vrm's
// expressionManager holds one preset per expression (VRM0 blendShapeGroups and
// VRM1 expressions both load into it), and each preset's morphTargetBinds are
// {primitives, index, weight} — the ONLY writers of mesh.morphTargetInfluences
// at runtime (motion.js/pose.js go through em.setValue(name, w); nothing in
// the page touches raw indices; glTF animations are not used, VRMA clips
// animate presets by NAME). Every morph no bind references is dead weight:
// GLTFLoader's dense Float32Array copies on the CPU AND three's packed
// morph DataArrayTexture on the GPU (width = vertices x attrsPerMorph, one
// RGBA32F texel per component, one layer per morph — the ~930 MB Jahoda
// VRAM holder). Prune them after load, BEFORE the first render, and remap
// every bind's index to its position in the kept subset.
//
// Pure module: duck-typed against three/three-vrm objects (no imports) so
// js/morphprune.test.js runs with plain fixtures. Runs ONCE per loaded VRM,
// before scene.add + first render (WebGLMorphtargets packs on first render
// and keys its cache on the morph TARGET COUNT, so pruning after the first
// render would need a repack — before it, the pack simply never happens for
// dropped morphs).

/** The morph-attribute list three sizes its packed texture by (same
 *  precedence as WebGLMorphtargets.update: position || normal || color). */
function morphList(geometry) {
  const ma = (geometry && geometry.morphAttributes) || {};
  return ma.position || ma.normal || ma.color || [];
}

/** Byte size of three's packed morph texture for a geometry with EXACTLY
 *  `count` morph layers (CPU buffer == GPU upload size for RGBA32F). */
export function packedBytesForCount(geometry, count, maxTextureSize = 2048) {
  const ma = (geometry && geometry.morphAttributes) || {};
  const verts = geometry && geometry.attributes && geometry.attributes.position
    ? geometry.attributes.position.count : 0;
  let attrs = 0;
  if (ma.position) attrs += 1;
  if (ma.normal) attrs += 1;
  if (ma.color) attrs += 1;
  if (!count || !verts || !attrs) return 0;
  const rawWidth = verts * attrs * 4;              // floats per layer
  const max = Math.max(1, maxTextureSize | 0);
  const width = Math.min(rawWidth, max);
  const height = Math.ceil(rawWidth / width);
  return width * height * count * 16;              // 4 floats x 4 bytes
}

/** Byte size of three's packed morph texture for a geometry (CPU buffer ==
 *  GPU upload size for RGBA32F): width*height*4 floats*4 bytes*layerCount,
 *  width = vertexCount * attrsPerMorph, wrapped to maxTextureSize rows. */
export function packedMorphBytes(geometry, maxTextureSize = 2048) {
  return packedBytesForCount(geometry, morphList(geometry).length, maxTextureSize);
}

/** A VRMExpressionMorphTargetBind stand-in with the same apply semantics as
 *  three-vrm's (influences[index] += weight*w / =0). Used only when one bind
 *  must be SPLIT because its primitives got different kept indices. */
function makeMorphBind(primitives, index, weight) {
  return {
    primitives, index, weight,
    applyWeight(w) {
      for (const p of primitives) {
        const a = p && p.morphTargetInfluences;
        if (a != null && a[this.index] != null) a[this.index] += this.weight * w;
      }
    },
    clearAppliedWeight() {
      for (const p of primitives) {
        const a = p && p.morphTargetInfluences;
        if (a != null && a[this.index] != null) a[this.index] = 0;
      }
    },
  };
}

/**
 * Measure (and optionally prune) the morph targets of an attached VRM.
 *
 * Keep set: every morph index referenced by any expression preset's
 * morph-target bind (visemes aa/ih/ou/ee/oh, blink*, look*, emotions, custom
 * presets — whatever the FILE registers; a persona file with zero registered
 * expressions keeps zero morphs, matching its current dead-expression
 * behaviour). Indices are REMAPPED to the kept subset: geometry arrays,
 * each mesh's morphTargetInfluences + morphTargetDictionary, and every bind.
 * A bind whose primitives no longer agree on one index is split into one
 * bind per geometry (presets accept a binds list, so application is equal).
 *
 * opts:
 *   enabled        false -> measure only (prune=0 QA runs); default true
 *   dropNormals    also delete morphAttributes.normal (halves the packed
 *                  texture; visual losslessness decided per avatar, so it is
 *                  opt-in via ?mnorm=0 until proven)
 *   maxTextureSize renderer.capabilities.maxTextureSize, for byte math only
 *
 * Returns a report incl. per-geometry keptOld lists — js code + the capture
 * harness use `geometries[i].keptOld[newIndex] === oldIndex` to prove that a
 * pruned influence vector maps back to exactly the unpruned one.
 */
/**
 * Android pane memory budget (docs/ANDROID.md A3): PMX-converted rigs ship
 * the SAME full-body geometry duplicated once per material slot; three.js
 * keys morph textures by geometry, so every duplicate carries its own packed
 * morph texture (23x the same ~10 MB). Meshes whose geometry is
 * content-identical (same attributes, index, morph targets) are re-pointed
 * at one canonical geometry so the GPU morph/attribute cost collapses to
 * one copy. Content signature (not object identity) because GLTFLoader may
 * clone attributes per primitive. Returns the number of meshes re-pointed.
 */
export function shareIdenticalGeometries(root) {
  if (!root || typeof root.traverse !== 'function') return 0;
  const hash = (arr) => {
    if (!arr || !arr.length) return '-';
    let h = 0;
    const n = arr.length;
    for (let i = 0; i < 12 && i < n; i++) h = (h * 31 + Math.round(arr[i] * 1000)) | 0;
    for (let i = Math.max(0, n - 12); i < n; i++) h = (h * 31 + Math.round(arr[i] * 1000)) | 0;
    return n + ':' + (h >>> 0);
  };
  const sigOf = (g) => {
    const attrs = Object.keys(g.attributes || {}).sort()
      .map((k) => k + '=' + hash(g.attributes[k] && g.attributes[k].array)).join(';');
    const morphs = Object.keys(g.morphAttributes || {}).sort()
      .map((k) => k + '=' + (g.morphAttributes[k] || [])
        .map((a) => hash(a && a.array)).join('+')).join(';');
    return [attrs, morphs, g.morphTargetsRelative ? 1 : 0,
      (g.index && g.index.count) || 0, hash(g.index && g.index.array)].join('#');
  };
  const bySig = new Map();
  const swaps = [];
  root.traverse((o) => {
    if (!o || !o.isMesh || !o.geometry || !o.geometry.attributes
        || !o.geometry.attributes.position) return;
    const sig = sigOf(o.geometry);
    const e = bySig.get(sig);
    if (!e) bySig.set(sig, o.geometry);
    else if (e !== o.geometry) swaps.push([o, e]);
  });
  for (const [mesh, geom] of swaps) mesh.geometry = geom;
  return swaps.length;
}

/**
 * Non-mutating estimate of the packed morph bytes a prune with `keepPreset`
 * would LEAVE (same bind collection as pruneMorphs passes 1–2, then the byte
 * math on the kept layer counts). The Android pane calls it before deciding
 * which expression families to keep (docs/ANDROID.md A3).
 */
export function estimatePackedBytes(vrm, { keepPreset = null, maxTextureSize = 2048 } = {}) {
  const scene = vrm && vrm.scene;
  if (!scene || typeof scene.traverse !== 'function') return 0;
  const presets = (vrm.expressionManager
    && (vrm.expressionManager.expressions || vrm.expressionManager._expressions)) || [];
  const keep = new Map();   // geometry -> Set of kept indices
  const touch = (g) => { if (!keep.has(g)) keep.set(g, new Set()); };
  scene.traverse((o) => { if (o && o.isMesh && o.geometry) touch(o.geometry); });
  for (const preset of presets) {
    if (keepPreset && !keepPreset(preset && preset.expressionName)) continue;
    const binds = (preset && (preset.binds || preset._binds)) || [];
    for (const b of binds) {
      if (!b || !Array.isArray(b.primitives) || !Number.isFinite(b.index)) continue;
      for (const p of b.primitives) {
        if (!p || !p.geometry) continue;
        touch(p.geometry);
        if (b.index >= 0 && b.index < morphList(p.geometry).length) keep.get(p.geometry).add(b.index);
      }
    }
  }
  let bytes = 0;
  for (const [g, kept] of keep) bytes += packedBytesForCount(g, kept.size, maxTextureSize);
  return bytes;
}

/**
 * Android expression decision (docs/ANDROID.md A3, owner review 28 Nov):
 * keep ALL expression presets when the packed morph texture they leave fits
 * the 48 MB budget; otherwise fall back to the lip-sync minimum
 * (visemes + blink + happy). Pure so js/morphprune.test.js can pin it.
 */
export const ANDROID_EXPR_BUDGET_BYTES = 48 * 1024 * 1024;
export const ANDROID_MIN_PRESET = /^(aa|ih|ou|ee|oh|blink|blink_lid|blink_l|blink_r|happy)$/i;
export function androidKeepPreset(allPresetsBytes, budget = ANDROID_EXPR_BUDGET_BYTES) {
  return allPresetsBytes <= budget
    ? { mode: 'all', keepPreset: () => true }
    : { mode: 'minimal', keepPreset: (n) => ANDROID_MIN_PRESET.test(String(n || '')) };
}

export function pruneMorphs(vrm, opts = {}) {
  const {
    enabled = true, dropNormals = false, maxTextureSize = 2048, keepPreset = null,
  } = opts;
  const stats = {
    enabled, dropNormals, presets: 0, binds: 0, meshes: 0,
    morphsBefore: 0, morphsAfter: 0, normalAttrsDropped: 0,
    packedBytesBefore: 0, packedBytesAfter: 0,
    geometries: [],   // {vertices, keptOld, before, after, bytesBefore, bytesAfter}
    splits: 0,
  };
  const scene = vrm && vrm.scene;
  if (!scene || typeof scene.traverse !== 'function') return stats;

  // Pass 1: what do the expressions actually bind? (manager.expressions is a
  // getter copy in three-vrm 3.4.x; _expressions is the same array.)
  const presets = (vrm.expressionManager
    && (vrm.expressionManager.expressions || vrm.expressionManager._expressions)) || [];
  const bindsByPreset = [];
  for (const preset of presets) {
    const binds = (preset && (preset.binds || preset._binds)) || [];
    let morphBinds = binds.filter((b) => b && Array.isArray(b.primitives)
                                       && Number.isFinite(b.index));
    // Android pane (docs/ANDROID.md A3): keepPreset drops whole expression
    // families (everything except visemes/blink) so the packed morph
    // texture — this device's dominant GPU cost — shrinks further. The
    // dropped expressions become silent no-ops on that page only.
    if (keepPreset && !keepPreset(preset && preset.expressionName)) morphBinds = [];
    bindsByPreset.push({ preset, morphBinds, all: binds });
    stats.presets++;
    stats.binds += morphBinds.length;
  }

  // Pass 2: group scene meshes by geometry; collect kept indices per geometry.
  const geos = [];                       // unique geometries, traverse order
  const geoInfo = new Map();             // geometry -> {meshes, kept:Set}
  const seenMeshes = new Set();
  const addMesh = (mesh) => {
    if (!mesh || seenMeshes.has(mesh)) return;
    const g = mesh.geometry;
    if (!g || !g.morphAttributes
        || (!Array.isArray(mesh.morphTargetInfluences) && morphList(g).length === 0)) {
      return;
    }
    seenMeshes.add(mesh);
    let info = geoInfo.get(g);
    if (!info) {
      info = { meshes: [], kept: new Set(), index: geos.length };
      geos.push(g);
      geoInfo.set(g, info);
    }
    info.meshes.push(mesh);
  };
  scene.traverse(addMesh);
  // bind primitives outside the scene graph still decide their geometry's set
  for (const { morphBinds } of bindsByPreset) {
    for (const b of morphBinds) for (const p of b.primitives) addMesh(p);
  }
  for (const { morphBinds } of bindsByPreset) {
    for (const b of morphBinds) {
      for (const p of b.primitives) {
        const info = geoInfo.get(p.geometry);
        if (info && b.index >= 0 && b.index < morphList(p.geometry).length) {
          info.kept.add(b.index);
        }
      }
    }
  }

  // Pass 3: rebuild each geometry + its meshes.
  for (const g of geos) {
    const info = geoInfo.get(g);
    const list = morphList(g);
    const oldCount = list.length;
    const oldToNew = new Map();
    const keptOld = [...info.kept].sort((a, b) => a - b);
    keptOld.forEach((old, newIdx) => oldToNew.set(old, newIdx));
    const entry = {
      vertices: (g.attributes && g.attributes.position && g.attributes.position.count) || 0,
      keptOld, before: oldCount, after: keptOld.length,
      bytesBefore: packedMorphBytes(g, maxTextureSize),
      bytesAfter: 0,
    };
    stats.morphsBefore += oldCount;
    stats.packedBytesBefore += entry.bytesBefore;
    if (oldCount > 0 && enabled) {
      // DELETE attributes that go empty (three gates on `!== undefined`:
      // a [] would still build a 0-layer DataArrayTexture) and drop the
      // 'normal' key entirely when asked (halves the packed texture).
      for (const name of Object.keys(g.morphAttributes)) {
        const arr = g.morphAttributes[name];
        if (name === 'normal' && dropNormals) {
          stats.normalAttrsDropped += arr.length;
          delete g.morphAttributes.normal;
          continue;
        }
        if (!Array.isArray(arr)) continue;
        if (keptOld.length === 0) delete g.morphAttributes[name];
        else g.morphAttributes[name] = keptOld.map((i) => arr[i])
          .filter((a) => a !== undefined);
      }
      for (const mesh of info.meshes) {
        if (Array.isArray(mesh.morphTargetInfluences)) {
          const oldInf = mesh.morphTargetInfluences;
          mesh.morphTargetInfluences = keptOld.map((i) => (oldInf[i] != null ? oldInf[i] : 0));
        }
        if (mesh.morphTargetDictionary) {
          const dict = {};
          for (const [name, idx] of Object.entries(mesh.morphTargetDictionary)) {
            if (oldToNew.has(idx)) dict[name] = oldToNew.get(idx);
          }
          mesh.morphTargetDictionary = dict;
        }
      }
    }
    entry.bytesAfter = enabled ? packedMorphBytes(g, maxTextureSize) : entry.bytesBefore;
    entry.after = enabled ? entry.after : oldCount;   // measure-only: reality
    stats.morphsAfter += entry.after;
    stats.packedBytesAfter += entry.bytesAfter;
    entry.oldToNew = Object.fromEntries(oldToNew);
    stats.geometries.push(entry);
    info.oldToNew = oldToNew;
  }

  // Pass 4: remap the binds. All primitives of a bind usually share one
  // geometry (one index space) -> assign in place. When they disagree after
  // remapping, split the bind into per-geometry binds with equal semantics.
  if (enabled) {
    for (const { preset, all } of bindsByPreset) {
      const groups = new Map();
      let changed = false;
      // iterate ALL morph binds (also keepPreset-dropped ones): every bind
      // must end up remapped or -1, never pointing at a stale old index.
      for (const b of all) {
        if (!b || !Array.isArray(b.primitives) || !Number.isFinite(b.index)) continue;
        const byGeo = new Map();
        for (const p of b.primitives) {
          const info = geoInfo.get(p.geometry);
          const ni = info && info.oldToNew ? info.oldToNew.get(b.index) : undefined;
          const key = info ? info.index : -1;
          if (!byGeo.has(key)) {
            byGeo.set(key, { primitives: [], index: ni === undefined ? -1 : ni });
          }
          byGeo.get(key).primitives.push(p);
        }
        const gs = [...byGeo.values()];
        groups.set(b, gs);
        if (!gs.length || gs.length > 1 || gs[0].index !== b.index) changed = true;
      }
      if (!changed) continue;
      // keep the preset's ORIGINAL bind order (three-vrm applies binds in
      // order): morph binds are replaced in place by their (possibly split)
      // groups, non-morph binds ride along untouched.
      const merged = [];
      for (const b of all) {
        if (!groups.has(b)) { merged.push(b); continue; }
        const gs = groups.get(b);
        if (gs.length === 1) {
          b.index = gs[0].index;
          merged.push(b);
        } else {
          stats.splits++;
          for (const grp of gs) merged.push(makeMorphBind(grp.primitives, grp.index, b.weight));
        }
      }
      const target = Array.isArray(preset.binds) ? preset.binds : preset._binds;
      target.length = 0;
      target.push(...merged);
    }
  }
  stats.meshes = seenMeshes.size;
  stats._geos = geos;   // identity for QA round-trips; STRIP before JSON
  return stats;
}
