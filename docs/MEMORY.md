# Desktop memory use (BACKLOG item 16)

Status: round 1 merged 2026-11-14 (c794092); awaiting live re-measurement with `scripts/mem_report.py`.

## Baseline (owner's live app, 2026-11-14, ~8 min after launch, read-only `/proc/<pid>/smaps_rollup`)

| process | RSS | PSS | anon |
|---|---|---|---|
| `desktop.py` (Python + Qt browser process; GPU runs in-process: Mesa `libgallium`/`libLLVM` mapped here) | 586 MB | 412 MB | 275 MB |
| QtWebEngine **renderer** | 1734 MB | **1685 MB** | **1602 MB** |
| 3 zygotes + audio utility | ~195 MB | ~59 MB | — |
| **total** | | **~2.15 GB** | |

Renderer mapping breakdown (RSS): `[anon:partition_alloc]` **1020 MB**, `[heap]` 284 MB, other `[anon]` 263 MB,
`[anon:v8]` 33 MB (the JS heap itself is small). `partition_alloc` holds Blink objects and **ArrayBuffer
backing stores** (fetched VRM bytes, typed arrays for geometry/morph targets, decoded audio, image data).

Avatar files (GLB parse, images decoded RGBA without mips):

| avatar | file | images | decoded textures |
|---|---|---|---|
| Furina (`riko` persona, VRM 0.x) | 34.6 MB | 4 × 1024² | ~17 MB |
| Jahoda | 60.3 MB | 8 × 2048² | ~134 MB |
| Mochi (`nicole`) | 18.9 MB | 31 mixed | ~131 MB |
| `sample_avatar.vrm` | 10.8 MB | 19 mixed | ~89 MB |

None of these explains 1.6 GB of renderer anon memory, so the main suspect is **retention**, not the
model itself: earlier VRMs kept after persona switches (switching no longer reloads the page), the raw
GLB ArrayBuffer / parser JSON kept alive, CPU copies of textures/geometry after GPU upload, morph-target
arrays, decoded TTS AudioBuffers or blobs accumulating per reply, custom animation docs, etc.

## Goals

- A repeatable measurement script (`scripts/mem_report.py`) that reports per-process RSS/PSS/anon for a
  running desktop app tree, plus the renderer's top mappings, as text and JSON; a slow `--watch` mode
  for growth over time.
- A repeatable headless page measurement (capture harness) per avatar: JS heap, ArrayBuffer totals and
  renderer process PSS after load, after N persona switches and after N spoken replies.
- **Targets** (revised after round-1 measurements): total PSS ≤ **700 MB** idle with the owner's active
  avatar, and **no growth** across persona switches or replies (≤ 5% after 10 switches / 20 replies).
- No visible change: same look, same animation, same voice behaviour.

## Ownership (round 1)

| child | files | owns |
|---|---|---|
| A — page | `client/**` (page JS, `client/tools/**` harness), `client/js/*.test.js` | the ONE headless Chromium capture slot |
| B — desktop/Python | `desktop.py`, `riko/**`, `scripts/mem_report.py`, `tests/test_mem_*.py` | no headless browser; reads `/proc` only |

Neither child edits the other's files. Neither runs the full pytest suite (the reviewer runs gates after
merge). Owner rules: one headless capture at a time; no windowed `desktop.py` launches; no screenshots of
the owner's desktop; never start a compositor; tracked files carry only example values (no real hosts,
home paths or usernames); third-party avatar renders stay in `$TMPDIR`.

## Results

### Round 1 (merged c794092)

**Cause:** three's `WebGLMorphtargets` packs all morph targets of a geometry into a DataArrayTexture
and keeps the CPU `Float32Array` (vertices x attrs x 4 x morphCount): **~919 MB for Furina**, 930 MB
for Jahoda, 100 MB Mochi, 7 MB sample, plus dense morph arrays (28 MB) and decoded texture images
(16-128 MB). The GPU copy is what renders; the CPU copies were dead weight.

**Fix:** `client/js/release.js` frees them 5 frames after attach (vendored three LOCAL PATCH exposes
`geometry.userData.morphDataTexture`, see `client/vendor/README.md`), after caching bounding volumes
(skinned bbox reads morph arrays). WebGL context loss: frames suspend on loss, the current persona
re-loads on restore (headless proof: textures + morphs back, release re-armed). Voice element drops
its finished clip. Desktop: `scripts/mem_report.py` (live per-process PSS + top mappings, `--watch`),
voice-only imports lazy (-52 MB for sessions that never use voice), `desktop.webengine.chromium_flags`
default `--renderer-process-limit=2 --disable-background-networking` (no V8 heap cap: saves nothing,
risks crashing a heavy load).

Headless renderer PSS (harness `--memory`, forced GC):

| scenario | before | after |
|---|---|---|
| Furina load | 1047 MB | 95 MB |
| Jahoda load | 1193 MB | 122 MB |
| Mochi load | 322 MB | 115 MB |
| sample load | 172 MB | 92 MB |
| 10 switches (Furina/Jahoda/Mochi) | 1198 MB (peak 1485) | 172 MB (~8 MB/switch residual) |
| Furina + 20 replies | 1060 MB | 105 MB |

Live (owner's app, Jahoda after some chat, 2026-11-14): total PSS **807 MB** (was ~2.15 GB);
renderer 338 MB (was 1685), desktop.py 410 MB (unchanged), zygotes+audio ~59 MB.

Open: round 2 for the last ~110 MB to the 700 MB target (owner restart, then `uv run scripts/mem_report.py`); the ~8 MB/switch
residual; Furina's VRM registers no expressions (expression morphs are no-ops for that model).

### Round 2 plan (2026-11-14)

Live evidence (owner's app, Jahoda, read-only `/proc`): total PSS 807 MB. Browser process (`desktop.py`)
anon 277 MB: six maps >= 8 MB hold 149 MB (largest 63, 28, 27 MB), 86 threads. Renderer: `[heap]` 135 MB,
one 49 MB anon map. **VRAM: 1.82 GB** (drm fdinfo of the browser process, in-process GPU) - the packed
morph texture lives on the GPU too (~930 MB for Jahoda) plus 2048^2 textures with mips.

| child | files | work |
|---|---|---|
| A - page | `client/**` | strip morph targets nothing can drive (not referenced by any VRM expression / blend-shape group, nor drivable by the animation formats) BEFORE first render: cuts VRAM and the load-time RAM peak; account for the renderer `[heap]`; optional texture-size cap only if contact sheets at the owner's zoom are indistinguishable. Owns the ONE headless capture slot. |
| B - desktop | `desktop.py`, `riko/**`, `bin/riko-ctl`, `scripts/mem_report.py`, `tests/test_mem_*` | VRAM + drm fdinfo in `mem_report.py`; opt-in in-process diagnostics (`RIKO_TRACEMALLOC=1` + a `riko-ctl mem` dump: tracemalloc top, gc, threads, big Python buffers); attribute the 149 MB of large anon maps from code + offscreen Python measurements; fix what is ours (buffers, caches, threads). No headless browser. |

### Round 2 results (merged 9879040)

Page: morph targets no VRM expression binds are pruned before the first render (binds remapped, VRM0 +
VRM1), morph normals dropped (`?mnorm=1` keeps), textures capped at `desktop.avatar_texture_max` (1024;
0 = native). Desktop: `mem_report.py` shows VRAM (drm fdinfo) + threads; `RIKO_TRACEMALLOC=1` +
`riko-ctl mem` diagnostics; `desktop.memory` caps glibc arenas (4) and OpenBLAS threads (1, was 15 idle);
viewer keep-alive; tuning env is stripped from every owner-facing launch (`riko/memtuning.py`).

Headless (computed GPU bytes; renderer PSS):

| avatar | morphs kept | GPU morph+tex before -> after | load peak PSS before -> after |
|---|---|---|---|
| Jahoda | 360 / 1488 | 3930 -> 957 MB | 1049 -> 460 MB |
| Furina | 0 / 1050 (no expressions, backlog 18) | 3449 -> 168 MB | 955 -> 195 MB |
| Mochi | 98 / 399 | 443 -> 146 MB | 282 -> 236 MB |
| sample | 98 / 399 | 133 -> 57 MB | 209 -> 176 MB |

Pending: live re-measurement after the owner's restart.

### Live check after the leak fix (2026-11-18)

Owner app (Jahoda) after 47 min: renderer Pss_Anon 207.9 -> 209.0 MB, Swap 0 (was ~1 MB/s into swap before
the fetch body guard). Total PSS 747 MB incl. Soloist 46 MB; VRAM 577 MB (was 1.82 GB).
