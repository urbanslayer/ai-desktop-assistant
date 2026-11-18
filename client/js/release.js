// CPU-side memory release for loaded VRMs (docs/MEMORY.md backlog 16).
//
// Measurements (client/tools/capture_frames.py --memory) showed the page's
// JS heap is dominated by ONE thing: morph-target CPU copies. A PMX-converted
// VRM (Furina: 2100 morph attributes) arrives as GLTF *sparse* accessors, and
// GLTFLoader expands every morph to a DENSE Float32Array: ~595 MB of
// Float32Array backing stores (renderer [anon:partition_alloc]) for a 34.6 MB
// file. Every persona switch adds another copy. The GPU gets its morph data
// through WebGLMorphtargets, which packs all attributes of a geometry into one
// DataArrayTexture on the FIRST render of that geometry; after that upload
// three never reads `morphAttributes[*].array` again for this scene graph —
// the shader samples the packed texture, and only a morphTargetsCount CHANGE
// would rebuild it, which static VRMs never do at runtime. Same story for
// decoded texture images: once a texture is uploaded, `texture.image` is only
// re-read when needsUpdate is raised, which a VRM never does after load.
// The ONE thing that would re-read all of this is a real WebGL context
// loss/restore (GPU reset, suspend/resume — QtWebEngine runs the GPU
// in-process with Mesa): three would rebuild the morph textures from the
// EMPTY arrays and re-upload every texture from its dropped (null) image, so
// the released scene renders broken after a restore. index.html therefore
// listens for 'webglcontextlost'/'webglcontextrestored' and recovers by
// re-loading + re-attaching the CURRENT persona through the normal
// load/attach path (decision table: planContextRestore below).
//
// Pure module: duck-typed against three objects (no imports), so the node
// tests (release.test.js) run without DOM or three.

const EMPTY_F32 = typeof Float32Array !== 'undefined' ? new Float32Array(0) : null;

/** Every texture a material references — enumerable own properties (map,
 *  normalMap, …) AND the uniforms table: three-vrm's MToonMaterial is a
 *  ShaderMaterial whose textures live in `uniforms.*.value`, invisible to a
 *  plain key scan of the material. */
export function texturesOf(material) {
  const out = [];
  if (!material) return out;
  for (const key of Object.keys(material)) {
    const v = material[key];
    if (v && v.isTexture) out.push(v);
  }
  const u = material.uniforms;
  if (u && typeof u === 'object') {
    for (const key of Object.keys(u)) {
      const v = u[key] && u[key].value;
      if (v && v.isTexture) out.push(v);
    }
  }
  return out;
}

/** Drop a texture's CPU-side image: close() an ImageBitmap (frees its backing
 *  store immediately, without waiting for GC) and null the reference. Returns
 *  the decoded RGBA size freed (0 when nothing was there). Safe AFTER upload:
 *  three re-reads texture.image only on a needsUpdate raise or after a WebGL
 *  context restore — and the page never lets a restored-but-released scene
 *  stand: the webglcontextrestored handler re-loads fresh textures first. */
export function dropTextureImage(texture) {
  const img = texture && texture.image;
  if (!img) return { bytes: 0, closed: false };
  const bytes = ((img.width || 0) * (img.height || 0) * 4) | 0;
  if (typeof img.close === 'function') { img.close(); texture.image = null; return { bytes, closed: true }; }
  texture.image = null;
  return { bytes, closed: false };
}

/**
 * Fill EVERY bounding-volume cache three may later read, BEFORE the morph
 * arrays are emptied (call first; this is what makes the release safe for
 * bounding-box readers):
 *
 * * `geometry.boundingBox` / `geometry.boundingSphere`: three computes them
 *   lazily (frustum culling, Box3.setFromObject — used by motion.js measure()
 *   for camera framing) and BufferGeometry.computeBoundingBox/
 *   computeBoundingSphere fold in `morphAttributes.position` — reading
 *   `morphAttribute.getX(i)`/`fromBufferAttribute` up to the attribute's
 *   stale `count` over the EMPTY array gives undefined -> the whole cached
 *   box/sphere becomes NaN, permanently (the cache is trusted once set);
 * * the OBJECT-level `boundingBox` / `boundingSphere` of SkinnedMeshes
 *   (VRM meshes): SkinnedMesh.computeBoundingSphere walks every vertex
 *   through Mesh.getVertexPosition, which applies morphs weighted by
 *   morphTargetInfluences — with a live expression (any non-zero influence)
 *   the same empty-array read poisons the cache; frustum culling and
 *   SkinnedMesh.raycast read this object-level cache, not the geometry's.
 *
 * The first rendered frames already warm the caches of every VISIBLE mesh,
 * so in practice this only catches meshes that were hidden when the release
 * fired — but those must be computed while the arrays are still alive, and
 * shared geometries must be computed BEFORE any mesh released their arrays,
 * which is why this runs as its own pass over the whole scene. Only
 * `null` caches are computed (three's own compute-if-null semantics).
 */
export function cacheBoundingVolumes(root) {
  const stats = { geometries: 0, skinned: 0 };
  if (!root || typeof root.traverse !== 'function') return stats;
  const seenGeo = new Set();
  root.traverse((o) => {
    const g = o.geometry;
    if (g && !seenGeo.has(g)) {
      seenGeo.add(g);
      let did = false;
      if (g.boundingBox === null && typeof g.computeBoundingBox === 'function') {
        g.computeBoundingBox();
        did = true;
      }
      if (g.boundingSphere === null && typeof g.computeBoundingSphere === 'function') {
        g.computeBoundingSphere();
        did = true;
      }
      if (did) stats.geometries++;
    }
    // object-level caches (SkinnedMesh has boundingBox/boundingSphere slots
    // defaulting to null; a plain Mesh has no such properties at all)
    if (o.isSkinnedMesh
        && (o.boundingBox === null || o.boundingSphere === null)
        && typeof o.computeBoundingBox === 'function'
        && typeof o.computeBoundingSphere === 'function') {
      if (o.boundingBox === null) o.computeBoundingBox();
      if (o.boundingSphere === null) o.computeBoundingSphere();
      stats.skinned++;
    }
  });
  return stats;
}

/**
 * Free the CPU-side copies a rendered VRM no longer needs.
 * Call AFTER at least one rendered frame (the morph data textures and texture
 * uploads happen inside renderer.render), ONCE per attached VRM.
 *
 * * every morph attribute's typed array is replaced by a shared empty
 *   Float32Array (three's BufferAttribute.count is a snapshot taken at
 *   construction, so WebGLMorphtargets still sizes its textures right —
 *   and it does not read the arrays again anyway);
 * * the packed morph DATA TEXTURE three built on the first render releases
 *   its CPU-side Float32Array too (vendor/three LOCAL PATCH hands it to
 *   geometry.userData.morphDataTexture). This is the dominant one: three
 *   allocates width(=vertices x attrs) x 4 floats x morphTargetsCount per
 *   geometry — ~900 MB for a PMX-converted avatar whose sparse morphs are
 *   only ~30 MB of deltas. The GPU copy is what the shader samples; the CPU
 *   buffer is only re-read on a needsUpdate raise or after a full WebGL
 *   context RESTORE, where three would rebuild it from the emptied morph
 *   arrays — the page's webglcontextrestored handler re-loads the persona
 *   before that matters (index.html), so the empty CPU buffer is never read
 *   back.
 * * every reachable texture's decoded image is dropped (ImageBitmaps closed).
 *   The GPU copies are untouched: the look does not change at all.
 *
 * NOT touched: static vertex attributes (small; position is read by
 * bounding-volume code paths), morphTargetInfluences (the animation lives
 * there), materials, geometries themselves (dispose handles those).
 *
 * cacheBoundingVolumes() runs FIRST, over the whole scene, so every
 * boundingBox/boundingSphere three may later read (frustum culling,
 * Box3.setFromObject in motion.js measure(), raycast) is cached from the
 * still-alive morph arrays and later reads never touch the empties.
 */
export function releaseCpuAfterUpload(root) {
  const stats = { morphBytes: 0, morphAttrs: 0, packedBytes: 0, packed: 0,
                  imageBytes: 0, images: 0, bitmapsClosed: 0, textures: 0,
                  meshes: 0 };
  if (!root || typeof root.traverse !== 'function') return stats;
  // Pass 1: cache every bounding volume while the morph arrays are still
  // alive (a shared geometry could otherwise be computed by a LATER mesh,
  // after an earlier mesh's release emptied its arrays -> NaN forever).
  stats.boundsCached = cacheBoundingVolumes(root);
  // Pass 2: release.
  const seenGeo = new Set();
  const seenTex = new Set();
  root.traverse((o) => {
    if (o.isMesh) stats.meshes++;
    const g = o.geometry;
    if (g && !seenGeo.has(g)) {
      seenGeo.add(g);
      const ma = g.morphAttributes || {};
      for (const name of Object.keys(ma)) {
        for (const attr of ma[name] || []) {
          const bytes = (attr && attr.array && attr.array.byteLength) || 0;
          if (bytes > 0) {
            attr.array = EMPTY_F32;
            stats.morphBytes += bytes;
            stats.morphAttrs++;
          }
        }
      }
      // three's packed morph texture (vendor LOCAL PATCH handle): release its
      // CPU buffer once the data texture is uploaded to the GPU.
      const dt = g.userData && g.userData.morphDataTexture;
      const packed = dt && dt.image && dt.image.data;
      if (packed && packed.byteLength > 0 && packed !== EMPTY_F32) {
        dt.image.data = EMPTY_F32;
        stats.packedBytes += packed.byteLength;
        stats.packed++;
      }
    }
    const mats = o.material ? (Array.isArray(o.material) ? o.material : [o.material]) : [];
    for (const m of mats) {
      for (const t of texturesOf(m)) {
        if (seenTex.has(t)) continue;
        seenTex.add(t);
        stats.textures++;
        const { bytes, closed } = dropTextureImage(t);
        stats.imageBytes += bytes;
        if (bytes > 0) stats.images++;
        if (closed) stats.bitmapsClosed++;
      }
    }
  });
  return stats;
}

/**
 * Full teardown of an old persona's VRM on a persona switch. Complements
 * VRMUtils.deepDispose (which fires geometry/material/texture GPU dispose but
 * never closes ImageBitmaps): close + drop every image, then dispose
 * geometries and materials exactly once even when meshes share them.
 * `deepDispose` is injected (the page passes VRMUtils.deepDispose) so the
 * module stays import-free for the node tests; pass null to run without it.
 */
export function disposeVRMScene(root, deepDispose) {
  const stats = { geometries: 0, materials: 0, imagesClosed: 0 };
  if (!root) return stats;
  const seen = new Set();
  if (typeof root.traverse === 'function') {
    root.traverse((o) => {
      const mats = o.material ? (Array.isArray(o.material) ? o.material : [o.material]) : [];
      for (const m of mats) {
        if (seen.has(m)) continue;
        seen.add(m);
        for (const t of texturesOf(m)) {
          const { closed } = dropTextureImage(t);
          if (closed) stats.imagesClosed++;
          if (!seen.has(t) && typeof t.dispose === 'function') { seen.add(t); t.dispose(); }
        }
        if (typeof m.dispose === 'function') m.dispose();
        stats.materials++;
      }
      const g = o.geometry;
      if (g && !seen.has(g)) {
        seen.add(g);
        if (typeof g.dispose === 'function') g.dispose();
        stats.geometries++;
      }
    });
  }
  // three's own path (also removes skinned-mesh GPU state); our traverse made
  // dispose idempotent for shared resources, deepDispose re-fires it safely.
  if (typeof deepDispose === 'function') deepDispose(root);
  return stats;
}

/**
 * Release the <audio> element's media resource after a clip finished:
 * src + load() drops the fetched file and its decoded pipeline (Chromium
 * keeps both alive while src still points at the clip). Returns whether the
 * media element was actually cleared (false when a new clip already took
 * its place — never interrupt the next reply).
 */
export function releaseVoiceElement(voice, currentSrcAtEnd) {
  if (!voice || typeof voice.removeAttribute !== 'function'
      || typeof voice.load !== 'function') return false;
  if (currentSrcAtEnd != null && voice.currentSrc !== currentSrcAtEnd) return false;
  voice.removeAttribute('src');
  voice.load();
  return true;
}

/**
 * One global fetch() guard: every POST whose Response body is never read
 * (fire-and-forget control posts: /done, /control/bbox, /control/sit-state,
 * /say, ...) makes Chromium keep the WHOLE in-flight request stack alive
 * forever under HTTP/1.1 keep-alive — heap snapshots of a 2.5 h desktop
 * session showed one leaked blink::RawResource + ThreadableLoader +
 * BodyStreamBuffer + DataPipeBytesConsumer per POST (measured ~3 stacks/s
 * at the bbox post rate; the memory-round-2 keep-alive handler made this
 * reachable). Cancelling the body shortly after the caller had their turn
 * releases it. The grace window runs AFTER the caller's own consumption
 * microtask, so callers doing `const r = await fetch(...); await r.json()`
 * are untouched (bodyUsed is already true by then); anything still
 * unconsumed after `graceMs` never will be. Idempotent.
 */
export function armFetchBodyGuard(win = globalThis, graceMs = 500) {
  const w = (win && win.window) || win;
  if (!w || typeof w.fetch !== 'function' || w.__rikoFetchBodyGuard) {
    return 'already';
  }
  w.__rikoFetchBodyGuard = true;
  const orig = w.fetch.bind(w);
  w.fetch = (input, init) => {
    const p = orig(input, init);
    const method = String((init && init.method) || (input && input.method) || 'GET');
    if (method.toUpperCase() === 'POST') {
      p.then((r) => {
        w.setTimeout(() => {
          try {
            if (r && r.body && !r.bodyUsed) r.body.cancel();
          } catch (e) { /* page already gone/done with it */ }
        }, graceMs);
      }, () => {});
    }
    return p;
  };
  return 'armed';
}

/**
 * Decision table for the WebGL 'webglcontextrestored' listener in
 * index.html (the CPU release above makes a bare three re-upload rebuild
 * the avatar from empty morph arrays / null texture images, so a restore
 * must re-load the body, not just re-render it):
 *
 *  * 'none'          — nothing to recover: no VRM attached yet (the startup
 *                      load loop keeps retrying anyway), or a re-load from
 *                      an earlier restore event is already in flight
 *                      (Chromium can fire the event more than once);
 *  * 'reload-avatar' — re-load the CURRENT persona from its URL and
 *                      re-attach it through the normal load/attach path:
 *                      attach() disposes the broken VRM, retargets motion/
 *                      pose, reuses the per-persona fit cache + the shown
 *                      scale (framing unchanged) and re-arms the CPU
 *                      release. The page caller falls back to
 *                      location.reload() when that re-load itself fails.
 *
 * Pure so js/release.test.js covers the table without a DOM.
 */
export function planContextRestore({ vrmAttached = false, reLoadInFlight = false } = {}) {
  if (reLoadInFlight || !vrmAttached) return 'none';
  return 'reload-avatar';
}

/**
 * Downscale every texture whose longest side exceeds `cap` px, BEFORE the
 * first upload, by stepping the image down into canvases (halving for
 * mip-like quality). Replaces texture.image; the GPU copy is simply smaller
 * from the first upload. ImageBitmap sources are closed after redraw.
 * Opt-in via ?texmax=N (0 = off): the visible-difference decision belongs
 * to the contact-sheet evidence, not to this function. canvasFactory is
 * injectable for the node tests; the page uses the DOM.
 */
export function capTextureImages(root, cap, canvasFactory = null) {
  const stats = { cap, downscaled: 0, kept: 0, bytesBefore: 0, bytesAfter: 0 };
  if (!root || typeof root.traverse !== 'function' || !(cap > 0)) return stats;
  const makeCanvas = canvasFactory || ((w, h) => {
    const c = document.createElement('canvas');
    c.width = w; c.height = h;
    return c;
  });
  const draw = (img, w, h) => {
    const c = makeCanvas(w, h);
    const ctx = c.getContext('2d');
    ctx.imageSmoothingEnabled = true;
    if ('imageSmoothingQuality' in ctx) ctx.imageSmoothingQuality = 'high';
    ctx.clearRect(0, 0, w, h);
    ctx.drawImage(img, 0, 0, w, h);
    return c;
  };
  const seen = new Set();
  root.traverse((o) => {
    const mats = o.material ? (Array.isArray(o.material) ? o.material : [o.material]) : [];
    for (const m of mats) {
      for (const t of texturesOf(m)) {
        if (seen.has(t)) continue;
        seen.add(t);
        const img = t.image;
        const w = img && img.width || 0, h = img && img.height || 0;
        if (!w || !h) { stats.kept++; continue; }
        stats.bytesBefore += w * h * 4;
        if (w <= cap && h <= cap) {
          stats.bytesAfter += w * h * 4;
          stats.kept++;
          continue;
        }
        const scale = cap / Math.max(w, h);
        const nw = Math.max(1, Math.round(w * scale));
        const nh = Math.max(1, Math.round(h * scale));
        let src = img, cw = w, ch = h;
        while (Math.ceil(cw / 2) > nw || Math.ceil(ch / 2) > nh) {
          const dw = Math.max(nw, Math.ceil(cw / 2)), dh = Math.max(nh, Math.ceil(ch / 2));
          const c = draw(src, dw, dh);
          if (src !== img && typeof src.close === 'function') src.close();
          src = c; cw = dw; ch = dh;
        }
        if (cw !== nw || ch !== nh) src = draw(src, nw, nh);
        if (typeof img.close === 'function') img.close();
        t.image = src;
        stats.downscaled++;
        stats.bytesAfter += nw * nh * 4;
      }
    }
  });
  return stats;
}

/** URL the current body came from: the persona event's exact URL (the
 *  ?v=<id>:<version> cache-buster included) so the re-load refetches the
 *  SAME body, or the plain active-avatar URL while the initial load (which
 *  carries no key) is what's attached. */
export function avatarUrlFor(attachedKey) {
  return attachedKey ? `avatar.vrm?v=${encodeURIComponent(attachedKey)}` : 'avatar.vrm';
}
