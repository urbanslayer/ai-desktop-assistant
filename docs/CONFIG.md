# Config: the file, the local override, and who writes what

## The one loader

`riko/config.py:load_config()` is the ONLY place the app reads
`character_config.yaml`. Search order for the base file:

1. the explicit `path` argument,
2. `$RIKO_CONFIG` (alternate yaml for tests / nested smoke runs),
3. `character_config.yaml` next to the repo root.

`desktop.py`, `main.py`, `riko/asr.py`, `riko/tts.py`, `riko/hub_client.py`
and `riko/migrate.py` all go through it — there are no ad-hoc readers.
(`bin/riko-ctl` talks HTTP to the running app; it never parses the yaml.)

## Local overrides (`character_config.local.yaml`)

The tracked `character_config.yaml` ships **example** addresses from the RFC
5737 documentation range (`192.0.2.51`): good defaults to read, never your
real LAN. Put your real ones in `character_config.local.yaml` next to it —
gitignored, private, yours. Copy `character_config.local.example.yaml` to
start; the usual overrides are `hub.url`, `llm.base_url`, `remote_asr.url`
and `openai_tts.url`.

Merge rules (applied by `load_config`, implemented in `deep_merge`):

- **dicts merge recursively**, key by key, local wins on collisions;
- **lists and scalars replace wholesale** (no element-wise list merging);
- a missing local file is not an error — the base file is used as-is;
- a malformed local file stops startup with a message that names the file
  (same for a malformed base file);
- the rule follows the base file: if `$RIKO_CONFIG` points somewhere else,
  the loader looks for `<that-stem>.local.yaml` **next to that file**, so
  smoke tests with a temp config get their own optional sibling.

```yaml
# character_config.local.yaml — only what differs from the shipped example
hub:
  url: http://192.0.2.51:8002      # your real hub box
llm:
  base_url: http://192.0.2.51:8000/v1
remote_asr:
  url: http://192.0.2.51:8001/v1
openai_tts:
  url: http://192.0.2.51:8880/v1
```

## `desktop.webengine` — Chromium engine memory options

`desktop.py` reads `desktop.webengine.chromium_flags` (a list of strings)
once at start and writes them into `QTWEBENGINE_CHROMIUM_FLAGS` **before**
`QApplication` boots the WebEngine engine — so changes need a restart. The
effective set is printed once at startup
(`[desktop] QTWEBENGINE_CHROMIUM_FLAGS: ...`).

Merge rules (implemented by `desktop.apply_webengine_flags`, pinned by
`tests/test_mem_webengine_flags.py`):

- key absent → the shipped defaults are used;
- a list → used verbatim; **`[]` disables the defaults entirely**;
- a value already exported in your environment is **appended after** the
  configured flags, never overwritten (last occurrence of a duplicated
  Chromium switch wins);
- a non-list value prints a warning and falls back to the defaults.

Shipped defaults (each documented upstream; none touch WebGL or WebAudio):

| flag | what it does | source |
|---|---|---|
| `--renderer-process-limit=2` | hard cap on renderer processes (each costs ~1.6 GB RSS here); the app shows one page | `content/public/common/content_switches.cc` (`kRendererProcessLimit`), peter.sh switch list |
| `--disable-background-networking` | no browser-process background network loops (Chrome update/GAIA machinery the embedded engine does not ship) | `kDisableBackgroundNetworking`, peter.sh switch list |

You *can* add a V8 heap cap yourself (e.g.
`--js-flags=--max-old-space-size=256`, Chromium's `kJavaScriptFlags` switch
handing `max-old-space-size` to V8 — v8.dev/docs/flags), but it is **not
recommended**: the idle JS heap measured ~39 MB, so the cap saves nothing,
while a heavy avatar load (PMX-converted VRMs allocate hundreds of MB of
typed arrays while loading) could hit the cap and crash the renderer.

Effects are verified against the flag documentation only — this round ran
no windowed launch (owner rule). Measure after the next real restart with
`scripts/mem_report.py` (see docs/MEMORY.md). Flags are passed by Qt to
Chromium via `QTWEBENGINE_CHROMIUM_FLAGS` ("Qt WebEngine Debugging and
Profiling", Qt 6 docs).

Optional `http_cache_max_bytes` (same section) caps the default
`QWebEngineProfile`'s HTTP cache via `setHttpCacheMaximumSize` (Qt 6 docs).
That cache is a **disk** cache by default (`QWebEngineProfile::DefaultCache`),
so it is not an RSS consumer; the key only bounds on-disk growth. Key absent
= engine default, nothing is changed at startup.

## `desktop.avatar_texture_max` — page texture cap

`desktop.py` builds the avatar page URL once at window creation as
`http://127.0.0.1:<port>/?desktop=1&texmax=<n>` (`desktop.avatar_page_url`,
pinned by `tests/test_mem_texmax_url.py`). The page
(`client/index.html`, BACKLOG 16 round 2) downscales every texture larger
than `texmax` px into a canvas **before its first GPU upload**, cutting VRAM
and the load-time RAM peak from frame 1.

| value | meaning |
|---|---|
| key absent or `1024` | shipped default — the round-2 contact sheets at the owner's live framing (head ~60 px, far below the sampled mip) were indistinguishable from native |
| larger integer | bigger cap, for zoomed-in framings |
| `0` | native resolution (cap off) |
| non-int / negative | prints a `[desktop]` warning at startup, falls back to `1024` |

Restart required (the URL is built once). Nothing is re-uploaded when
`avatar_scale` grows later, so if you keep her large, raise this or set 0.

## `desktop.memory` — allocator shaping

Applied by `desktop.apply_memory_tuning` immediately after the config loads
— before threads, audio and Qt start, which is when it still matters. The
effective values are printed at startup (`[desktop] memory tuning: ...`).

| key | default | what it does |
|---|---|---|
| `malloc_arena_max` | `4` | Caps glibc malloc arenas via `mallopt(M_ARENA_MAX)` (mallopt(3); the in-process form of `MALLOC_ARENA_MAX`, so the forked QtWebEngine zygote inherits it too). glibc's default is `8 x ncpu` arenas, each with a private heap growing toward 64 MB — the round-2 live report found 15 arena heaps in her process, 8 of them grown to 7-30 MB, fed by the ~90 long-lived threads. Fewer arenas = fewer fragmented heaps. `0` disables (leave glibc alone). |
| `blas_threads` | `1` | Written into `OPENBLAS_NUM_THREADS`, `OMP_NUM_THREADS`, `MKL_NUM_THREADS` (OpenBLAS `set_config(3)`, libgomp(7)) before numpy is ever imported. Measured: numpy's OpenBLAS spawns `nproc-1` pool threads on first use (15 on a 16-core host) and they idle on a futex forever — the app only multiplies tiny audio/VAD arrays, where the pool buys nothing. Pre-set environment values always win. `0` disables. |

Both effects are mechanism-verified (measured thread spawns / documented
allocator knobs); the RSS win can only be confirmed against a restarted app
via `scripts/mem_report.py` — same ownership rule as the webengine flags.

These are **her** process's knobs: the forked QtWebEngine zygote/renderers
keep them, but programs Riko launches for you (`open_app`, `run_command`,
the typing/clipboard/Kate helpers, `xdg-open`/`notify-send`, the managed
music players) get the environment as YOU exported it — values WE added are
stripped from those launches (`riko/memtuning.py`); a value you exported
yourself is never touched anywhere.

## Memory diagnostics (all opt-in, zero cost while off)

- `RIKO_TRACEMALLOC=1` in the environment **before starting the app**:
  `desktop.main()` starts `tracemalloc` on its very first line, so startup
  allocations are captured too. Never enabled by default (it taxes every
  allocation).
- `riko-ctl mem`: writes a report under the app's cache dir
  (`$XDG_CACHE_HOME/riko/mem/`, or `$RIKO_MEM_REPORT_DIR` when set) and
  prints the path. The report holds: tracemalloc top-30 by line and by file
  (only when tracing is on), gc counts + largest object types, the known
  Python-side buffer sizes (record chunks, always-listen ring, VAD state,
  queue backlog, cached animations), the thread list (Python names *and*
  OS comms, which expose native pools like OpenBLAS/Mesa), the QtWebEngine
  profile cache settings, and this process's `smaps_rollup`.
- `scripts/mem_report.py --top N`: outside-in per-process RSS/PSS, GPU
  VRAM/GTT from DRM fdinfo (client-deduped), thread counts + names,
  top memory mappings and an anonymous-map histogram, across the whole
  app process tree. Read-only; works while she runs.

## Who writes what

Nothing in the app ever writes `character_config.yaml` (or the local file):
the config is read-only at runtime. Every toggle that "persists" a choice —
listen mode, desktop awareness, per-persona avatar scale, name gate, song
ticker — lives in the appstate JSON files under `~/.config/riko/`
(`riko/appstate.py`, `$RIKO_APP_STATE_DIR`/`$RIKO_CONFIG_DIR` in tests) and
overrides the config's seed value from then on. A value set in
`character_config.local.yaml` therefore can never leak back into the base
file: there is no write path to leak through.

## Backup pull

`scripts/backup_pull.sh` deliberately has no personal default remote:
set `RIKO_BACKUP_REMOTE` (what the systemd unit should provide) or
`RIKO_BACKUP_HOST` + `RIKO_BACKUP_USER`. See docs/BACKUPS.md.
