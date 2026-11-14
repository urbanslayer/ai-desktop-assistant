# Desktop memory use (BACKLOG item 16)

Status: in progress (round 1 dispatched 2026-11-14).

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

(Children report before/after tables in their summaries; the reviewer records them here after merge.)
