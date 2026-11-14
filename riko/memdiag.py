"""Opt-in in-process memory diagnostics (round 2), zero cost while off.

Enabled only when the operator asks for it:

* ``RIKO_TRACEMALLOC=1`` in the environment before the app starts makes
  :func:`maybe_start_tracemalloc` (called at the very top of ``main()`` in
  desktop.py) begin tracemalloc; ``riko-ctl mem`` then includes Python
  allocation snapshots in the report. Off means never imported-and-started:
  tracemalloc adds overhead to every allocation, so it is never enabled by
  default and never started lazily.
* ``riko-ctl mem`` (the control channel's ``POST /control/mem``) writes a text
  report under the app's cache dir and prints the path. Works without
  tracemalloc — the other sections (gc census, buffer sizes, threads, Qt
  cache settings, own smaps) are cheap, computed on demand only.

Report location, in order: ``RIKO_MEM_REPORT_DIR`` (tests point this at a tmp
dir), else the parent of ``RIKO_AVATAR_CACHE`` (conftest isolates that), else
``$XDG_CACHE_HOME/riko`` / ``~/.cache/riko`` with a ``mem`` subdir.

The allocator knobs here address what round-2 live evidence attributed:
many small long-lived threads each grow a private glibc malloc arena
(64 MB-aligned heaps observed at 7-30 MB each in the browser process), and
numpy's OpenBLAS spawn nproc-1 pool threads. ``set_malloc_arena_max`` wraps
glibc's ``mallopt(M_ARENA_MAX)`` (see mallopt(3); same effect as the
MALLOC_ARENA_MAX env var, but applies to this process and everything it
forks, incl. the QtWebEngine zygote); ``apply_blas_thread_limits`` caps
OpenBLAS/OpenMP pools before any of them import numpy.
"""
import datetime
import gc
import os
import sys
import threading
import tracemalloc
from pathlib import Path

from riko import memtuning

TRACEMALLOC_ENV = "RIKO_TRACEMALLOC"
TRACEMALLOC_NFRAMES = 16  # stack depth per recorded allocation

# glibc mallopt(3) keys. M_ARENA_MAX caps the number of malloc arenas;
# without it glibc allows 8 * ncpu arenas on 64-bit, each with a heap that
# grows toward HEAP_MAX_SIZE (64 MB) under per-thread churn.
_M_ARENA_MAX = -8


def tracemalloc_enabled(env=None):
    env = os.environ if env is None else env
    return env.get(TRACEMALLOC_ENV, "") not in ("", "0", "false", "False")


def maybe_start_tracemalloc(env=None):
    """Start tracemalloc if enabled; returns whether it is now tracing.

    Called from the first line of desktop.main() so it captures allocations
    made during import/startup too. Safe to call twice.
    """
    if not tracemalloc_enabled(env):
        return tracemalloc.is_tracing()
    if not tracemalloc.is_tracing():
        tracemalloc.start(TRACEMALLOC_NFRAMES)
    return tracemalloc.is_tracing()


def set_malloc_arena_max(n):
    """Cap this process's glibc malloc arenas via mallopt(M_ARENA_MAX, n).

    Returns (applied, detail). n <= 0 disables the knob. Only Linux glibc has
    mallopt; anywhere else this reports and moves on.
    """
    n = int(n or 0)
    if n <= 0:
        return False, "disabled"
    try:
        import ctypes

        libc = ctypes.CDLL(None)
        ok = bool(libc.mallopt(ctypes.c_int(_M_ARENA_MAX), ctypes.c_int(n)))
        return ok, f"mallopt(M_ARENA_MAX, {n}) -> {ok}"
    except Exception as exc:  # noqa: BLE001 - diagnostics never break startup
        return False, f"mallopt unavailable: {exc!r}"


def apply_blas_thread_limits(cfg, env=None):
    """Cap BLAS/OpenMP worker pools before numpy is first imported.

    ``desktop.memory.blas_threads`` (default 1): this app touches numpy only
    for small audio/VAD arrays, where the extra OpenBLAS pool threads are
    pure RSS overhead — live evidence showed a 15-thread pool idling on a
    futex forever, each thread with its own malloc arena. Values <= 0 leave
    the environment untouched (library default). Pre-set values win: we
    never overwrite what the operator exported.

    Adds to the real os.environ are recorded via riko.memtuning so owner-
    facing launches (riko/memtuning.owner_env) do not inherit her caps.
    """
    env = os.environ if env is None else env
    n = int(((cfg or {}).get("desktop", {}) or {}).get("memory", {})
            .get("blas_threads", 1))
    applied = []
    if n > 0:
        for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
            if memtuning.setdefault(env, key, n):
                applied.append(f"{key}={n}")
    return applied


def report_dir():
    d = os.environ.get("RIKO_MEM_REPORT_DIR")
    if d:
        return Path(d)
    avatar = os.environ.get("RIKO_AVATAR_CACHE")
    if avatar:  # tests/conftest point RIKO_AVATAR_CACHE at a throwaway dir
        return Path(avatar).parent / "mem"
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "riko" / "mem"


# --------------------------------------------------------------------------
# report sections (each returns a list of lines; none may raise)
# --------------------------------------------------------------------------

def _fmt_kb(n):
    return f"{n / 1024:.1f} MB" if n >= 1024 else f"{n} kB"


def _section_tracemalloc():
    lines = ["", "== tracemalloc =="]
    if not tracemalloc.is_tracing():
        lines.append("not enabled — start the app with RIKO_TRACEMALLOC=1 to "
                     "capture Python allocations (this section is skipped otherwise)")
        return lines
    snap = tracemalloc.take_snapshot()
    lines.append(f"snapshot: {sum(s.size for s in snap.statistics('filename')):,} "
                 "bytes traced")
    lines.append("-- top 30 by line --")
    for st in snap.statistics("traceback")[:30]:
        frames = " <- ".join(f"{f.filename}:{f.lineno}" for f in st.traceback[::-1][:4])
        lines.append(f"{st.size:>12,} B  {st.count:>8,} blocks  {frames}")
    lines.append("-- top 30 by file --")
    for st in snap.statistics("filename")[:30]:
        lines.append(f"{st.size:>12,} B  {st.count:>8,} blocks  {st.traceback[0].filename}")
    return lines


def _section_gc():
    lines = ["", "== gc =="]
    lines.append(f"counts: {gc.get_count()}  thresholds: {gc.get_threshold()}")
    for i, st in enumerate(gc.get_stats()):
        lines.append(f"gen{i}: collected={st['collected']} uncollectable={st['uncollectable']}")
    try:
        objs = gc.get_objects()
    except Exception as exc:  # noqa: BLE001
        lines.append(f"(object census unavailable: {exc!r})")
        return lines
    counts = {}
    for obj in objs:
        t = type(obj)
        key = getattr(t, "__qualname__", None) or str(t)
        mod = getattr(t, "__module__", "?")
        counts[f"{mod}.{key}"] = counts.get(f"{mod}.{key}", 0) + 1
    lines.append(f"total tracked objects: {len(objs):,}; largest types by count:")
    for name, n in sorted(counts.items(), key=lambda kv: -kv[1])[:25]:
        lines.append(f"{n:>10,}  {name}")
    return lines


def _safe(fn):
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - duck-typed attrs, fake objects in tests
        return f"<{type(exc).__name__}>"


def _obj_bytes(*holders):
    """Total buffer length across .getvalue()/bytes-like things, or None."""
    total = 0
    for h in holders:
        if h is None:
            continue
        try:
            total += len(h)
        except TypeError:
            continue
    return total


def _section_buffers(session):
    """Sizes of the app's known big Python-side buffers (duck-typed; None-safe)."""
    lines = ["", "== app buffers =="]
    if session is None:
        lines.append("(no session handle — report started without one)")
        return lines

    def rec():
        r = getattr(session, "recorder", None)
        if r is None:
            return "(no recorder)"
        chunks = getattr(r, "_chunks", []) or []
        return (f"recorder: {len(chunks)} chunks, "
                f"{_fmt_kb(_obj_bytes(*chunks) // 1024)} audio bytes pending")

    def listener():
        l = getattr(getattr(session, "asr", None), "listener", None) \
            or getattr(session, "listener", None)
        if l is None:
            return "(no always-listen listener)"
        buf = getattr(l, "_buf", None)
        tail = getattr(l, "_tail_ring", None)
        seg = getattr(l, "segmenter", None)
        ring = len(seg._ring) if seg is not None and hasattr(seg, "_ring") else -1
        out = [f"listener ring: {ring if ring >= 0 else '?'} frames, ",
               f"record buf {getattr(buf, 'nbytes', _obj_bytes(buf) if buf else 0)} B"
               if buf is not None else "record buf off",
               f", tail ring {len(tail)} frames" if tail is not None else ""]
        return "".join(str(x) for x in out)

    def vad():
        v = getattr(getattr(session, "asr", None), "listener", None)
        v = getattr(v, "vad", None) if v is not None else None
        if v is None:
            return "(no vad instance)"
        parts = []
        for attr in ("_window", "_probs", "_warmup_buf", "_silence_run"):
            a = getattr(v, attr, None)
            if a is not None:
                parts.append(f"{attr}={getattr(a, 'nbytes', _obj_bytes(a))} B")
        return "vad: " + (", ".join(parts) if parts else "no array state")

    def queues():
        q = getattr(session, "_queue", None)
        anims = getattr(session, "_custom_animations", None)
        out = []
        if q is not None:
            out.append(f"session queue backlog: {len(q)}")
        if anims is not None:
            out.append(f"custom animations cached: {len(anims)}")
        return ", ".join(out) or "(none)"

    lines.append(_safe(rec))
    lines.append(_safe(listener))
    lines.append(_safe(vad))
    lines.append(_safe(queues))
    return lines


def _section_threads():
    lines = ["", "== threads =="]
    names = [t.name for t in threading.enumerate()]
    lines.append(f"live python threads: {len(names)}")
    for n in sorted(set(names)):
        lines.append(f"{names.count(n):>3}x {n}")
    try:  # OS-level comms catch native pools (OpenBLAS/Mesa/Chromium threads)
        comms = {}
        for tid in os.listdir("/proc/self/task"):
            try:
                with open(f"/proc/self/task/{tid}/comm") as fh:
                    name = fh.read().strip()
            except OSError:
                continue
            comms[name] = comms.get(name, 0) + 1
    except OSError:
        lines.append("(no /proc — thread census is python-level only)")
        return lines
    lines.append(f"os threads (comm): {sum(comms.values())}")
    for name, n in sorted(comms.items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f"{n:>3}x {name}")
    return lines


def _section_qt(app):
    lines = ["", "== Qt / QtWebEngine =="]
    lines.append(f"QTWEBENGINE_CHROMIUM_FLAGS={os.environ.get('QTWEBENGINE_CHROMIUM_FLAGS', '(unset)')}")
    if app is None:
        lines.append("(no QApplication handle)")
        return lines
    try:
        from PySide6.QtWebEngineCore import QWebEngineProfile

        prof = QWebEngineProfile.defaultProfile()
        lines.append(f"http cache type: {prof.httpCacheType()!r}")
        lines.append(f"http cache path: {prof.cachePath()}")
        try:
            lines.append(f"http cache max size: {prof.httpCacheMaximumSize()}")
        except Exception:  # noqa: BLE001 - older PySide6 lack the getter
            pass
    except Exception as exc:  # noqa: BLE001 - QtWebEngine optional
        lines.append(f"(QtWebEngine profile unavailable: {exc!r})")
    return lines


def _section_smaps():
    lines = ["", "== own /proc smaps_rollup =="]
    try:
        with open("/proc/self/smaps_rollup") as fh:
            for line in fh:
                if line.split(":")[0] in ("Rss", "Pss", "Pss_Anon", "Pss_File",
                                          "Anonymous", "Swap", "KernelStack",
                                          "VmallocUsed"):
                    lines.append(line.rstrip())
    except OSError as exc:
        lines.append(f"(unavailable: {exc!r})")
    return lines


def build_report(app=None, session=None):
    parts = [f"# riko mem report  {datetime.datetime.now().isoformat(timespec='seconds')}  "
             f"pid={os.getpid()} python={sys.version.split()[0]}"]
    parts += _section_tracemalloc()
    parts += _section_gc()
    parts += _section_buffers(session)
    parts += _section_threads()
    parts += _section_qt(app)
    parts += _section_smaps()
    return "\n".join(parts) + "\n"


def write_report(app=None, session=None):
    """Write the report under the cache dir; returns (path, tracemalloc_on)."""
    d = report_dir()
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"mem-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}.txt"
    path.write_text(build_report(app=app, session=session))
    return path, tracemalloc.is_tracing()
