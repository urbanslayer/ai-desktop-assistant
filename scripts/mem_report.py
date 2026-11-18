#!/usr/bin/env python3
"""Memory report for the running Riko desktop app (BACKLOG item 16).

Walks the desktop.py process tree through /proc — the Python/Qt browser
process plus every QtWebEngine child (zygote / renderer / utility / gpu) —
and prints RSS / Pss / Pss_Anon / Pss_File / Swap plus a thread count per
process, read-only, from smaps_rollup. For the browser and renderer
processes it also shows the top mappings by Rss (smaps, grouped by file
path or [anon:*] tag), the size histogram of anonymous maps, the grouped
thread names, and GPU memory from /proc/<pid>/fdinfo (DRM client stats:
vram / gtt / cpu), deduped by drm-client-id because every fd of one
client repeats the same numbers and a passed fd shows the client again
in a child process.

    uv run python scripts/mem_report.py                 # find the app tree
    uv run python scripts/mem_report.py --pid 1234      # explicit root
    uv run python scripts/mem_report.py --json          # machine-readable
    uv run python scripts/mem_report.py --watch 10 --count 6   # growth over time

Stdlib only; nothing here writes to or signals the target processes.
Command lines are redacted before they are printed or serialised: the
value of -k/--key/any *key*/*token*/*secret*/*password* flag never
appears in the report (the Soloist API key lives in desktop.py's argv).
The proc root is injectable (``--proc-root`` / the ``proc_root`` argument)
so the tests can point it at a fixture tree instead of the live system.
"""
import argparse
import json
import os
import re
import sys

# smaps mapping header: "start-end perms offset dev inode [pathname]"
_SMAPS_HEADER = re.compile(
    r"^[0-9a-f]+-[0-9a-f]+\s+\S{4}\s+[0-9a-f]+\s+[0-9a-f:]+\s+\d+\s*(?P<path>.*)$")

MEASURE_KEYS = ("Rss", "Pss", "Pss_Anon", "Pss_File", "Swap")
MIN_WATCH_INTERVAL_S = 5.0
DEFAULT_TOP = 12
REDACTED = "<redacted>"

# desktop.py receives the Soloist API key on its command line (-k SECRET /
# --key SECRET / --soloist-key=SECRET / --token ...). A memory report that
# echoes argv verbatim leaks it into terminals, logs and JSON exports, so
# every consumer of cmdline goes through redact_cmdline(). A flag's value
# is hidden when the flag is -k / --key or any long flag whose final name
# segment is key/token/apikey/apitoken/secret/password (hyphen- or
# underscore-separated), or when it is glued on (--key=VALUE, -kVALUE).
_SECRET_FLAG = re.compile(
    r"^-{1,2}(?:[A-Za-z0-9]+[-_])*(?:k|key|token|apikey|apitoken|secret|password)$",
    re.IGNORECASE)
_SECRET_SHORT_GLUED = re.compile(r"^-k.+$")


def redact_cmdline(argv):
    out, redact_next = [], False
    for arg in argv:
        if redact_next:
            out.append(REDACTED)
            redact_next = False
            continue
        flag, eq, _value = arg.partition("=")
        if eq and _SECRET_FLAG.match(flag):
            out.append(flag + "=" + REDACTED)
            continue
        if _SECRET_FLAG.match(arg):
            out.append(arg)
            redact_next = True
            continue
        if _SECRET_SHORT_GLUED.match(arg):
            out.append("-k" + REDACTED)
            continue
        out.append(arg)
    return out


def _read_bytes(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def read_cmdline(proc_root, pid):
    raw = _read_bytes(os.path.join(proc_root, str(pid), "cmdline"))
    if not raw:
        return []
    parts = raw.split(b"\0")
    if parts and parts[-1] == b"":
        parts.pop()
    argv = []
    for part in parts:
        s = part.decode("utf-8", "replace")
        # QtWebEngineProcess children receive their whole command line as
        # ONE argv string (space-separated, one trailing NUL), so a plain
        # NUL-split hides --type= inside argv[0]. Split spaces back out.
        argv.extend(s.split() if " " in s else [s])
    return redact_cmdline(argv)


def read_ppid(proc_root, pid):
    """Parent pid from /proc/<pid>/stat (comm may contain spaces/parens)."""
    raw = _read_bytes(os.path.join(proc_root, str(pid), "stat")).decode("utf-8", "replace")
    if not raw:
        return None
    end = raw.rfind(")")
    if end < 0:
        return None
    fields = raw[end + 1:].split()
    try:
        return int(fields[1])  # field 4 overall = ppid
    except (IndexError, ValueError):
        return None


def list_pids(proc_root):
    pids = []
    try:
        names = os.listdir(proc_root)
    except OSError:
        return pids
    for name in names:
        if name.isdigit():
            pids.append(int(name))
    return sorted(pids)


def is_python_runner(argv):
    """argv[0] is a python interpreter (bare name, versioned, or abs path)."""
    if not argv:
        return False
    exe = os.path.basename(argv[0])
    return exe == "python" or exe.startswith("python")


def is_desktop_root(argv):
    """The venv python running desktop.py — not a shell that mentions it."""
    if not is_python_runner(argv):
        return False
    return any(os.path.basename(a) == "desktop.py" for a in argv[1:])


def find_app_pids(proc_root, exclude_pid=None):
    """All pids whose cmdline looks like the desktop app (usually one)."""
    found = []
    for pid in list_pids(proc_root):
        if pid == exclude_pid:
            continue
        if is_desktop_root(read_cmdline(proc_root, pid)):
            found.append(pid)
    return found


def collect_tree(proc_root, root_pid):
    """{pid: [descendant pids]} for root_pid via PPid edges (handles
    reparented zygote children too, since we walk the full pid list)."""
    children = {}
    for pid in list_pids(proc_root):
        ppid = read_ppid(proc_root, pid)
        if ppid is not None:
            children.setdefault(ppid, []).append(pid)
    tree, stack, seen = {}, [root_pid], {root_pid}
    while stack:
        cur = stack.pop()
        kids = sorted(children.get(cur, []))
        tree[cur] = kids
        for k in kids:
            if k not in seen:
                seen.add(k)
                stack.append(k)
    return tree


def _flat_pids(tree):
    out = []
    for kids in tree.values():
        out.extend(k for k in kids if k not in out)
    return sorted(out)


def classify(argv, is_root):
    """browser / renderer / zygote / utility[:sub] / gpu / other."""
    if is_root:
        return "browser"
    sub = ""
    for a in argv:
        if a.startswith("--type="):
            kind = a[len("--type="):]
            if kind == "utility":
                for b in argv:
                    if b.startswith("--utility-sub-type="):
                        st = b[len("--utility-sub-type="):]
                        sub = st.split(".")[0]
                        break
                return f"utility:{sub}" if sub else "utility"
            return kind
    if argv and os.path.basename(argv[0]) == "QtWebEngineProcess":
        return "zygote-main"
    return "other"


def read_rollup(proc_root, pid):
    """{Key: kB} for MEASURE_KEYS from smaps_rollup ({} if it vanished)."""
    out = {}
    text = _read_bytes(os.path.join(proc_root, str(pid), "smaps_rollup")).decode(
        "utf-8", "replace")
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        val = rest.split()
        if key in MEASURE_KEYS and val:
            try:
                out[key] = int(val[0])
            except ValueError:
                pass
    return out


def read_top_mappings(proc_root, pid, top=DEFAULT_TOP):
    """Top-N mappings by summed Rss, grouped by pathname or [anon*] tag.

    smaps block layout: '<addr> <perms> <off> <dev> <ino> <pathname?>' then
    key: value lines. Unnamed anonymous mappings have no pathname -> '[anon]'.
    """
    groups = {}
    text = _read_bytes(os.path.join(proc_root, str(pid), "smaps")).decode("utf-8", "replace")
    current = "[anon]"
    for line in text.splitlines():
        m = _SMAPS_HEADER.match(line)
        if m:
            current = m.group("path") or "[anon]"
            continue
        key, _, rest = line.partition(":")
        if key == "Rss":
            val = rest.split()
            if val:
                try:
                    groups[current] = groups.get(current, 0) + int(val[0])
                except ValueError:
                    pass
    ranked = sorted(groups.items(), key=lambda kv: -kv[1])
    return [{"mapping": k, "rss_kb": v} for k, v in ranked[:top]]


# ── GPU memory via /proc/<pid>/fdinfo (DRM client stats) ─────────────
# amdgpu/i915 print per-fd client stats ("drm-total-vram: 1823496 KiB",
# drm(7): the fdinfo mem_extra stats); older/other drivers print the
# single-value "drm-memory-<place>" form. Every fd of one client reports
# the SAME totals, and a passed fd repeats the client in a child process,
# so aggregate per drm-client-id (max over fds) and dedupe across the
# tree by (driver, client_id).
_GPU_META_KEYS = frozenset(("drm-driver", "drm-pdev", "drm-client-id"))
_GPU_PLACES = ("vram", "gtt", "cpu")


def _parse_kb(value):
    """'1823496 KiB' -> 1823496 (the kernel writes these fields in KiB);
    a bare int also accepted. Non-numeric -> None."""
    token = value.strip().split()[0] if value.strip() else ""
    try:
        return int(token)
    except ValueError:
        return None


def read_gpu_memory(proc_root, pid):
    """{'clients': [...], 'summary_kb': {vram,gtt,cpu}} from fdinfo, or {}.

    clients are deduped by (driver, client_id): repeated fds keep the max
    value seen. Client ids without a stats line (no 'drm-' key) are skipped;
    a driver that omits drm-client-id groups all its fds under None (the
    max rule still keeps one row per process).
    """
    fdinfo = os.path.join(proc_root, str(pid), "fdinfo")
    try:
        names = sorted(os.listdir(fdinfo))
    except OSError:
        return {}
    clients = {}
    for name in names:
        text = _read_bytes(os.path.join(fdinfo, name)).decode("utf-8", "replace")
        if "drm-" not in text:
            continue
        fields = {}
        for line in text.splitlines():
            key, sep, value = line.partition(":")
            if sep:
                fields[key.strip()] = value.strip()
        stats = {}
        for key, value in fields.items():
            if key.startswith("drm-") and key not in _GPU_META_KEYS:
                num = _parse_kb(value)
                if num is not None:
                    stats[key] = num
        if not stats:
            continue
        row = clients.setdefault((fields.get("drm-driver", "unknown"),
                                  fields.get("drm-client-id")), {})
        for key, num in stats.items():
            row[key] = max(row.get(key, 0), num)
    if not clients:
        return {}
    summary = {}
    for place in _GPU_PLACES:
        total = 0
        for row in clients.values():
            # drm-total-<place> is the current total (drm(7)); drivers
            # without the resident breakdown use drm-memory-<place>.
            val = row.get(f"drm-total-{place}", row.get(f"drm-memory-{place}"))
            if val:
                total += val
        if total:
            summary[f"{place}_kb"] = total
    out: dict = {"clients": [{"driver": drv, "client_id": cid, "stats": stats}
                             for (drv, cid), stats in sorted(clients.items(),
                                                             key=lambda kv: str(kv[0]))]}
    if summary:
        out["summary_kb"] = summary
    return out


def gpu_tree_totals(report):
    """Unique-client GPU totals over the whole tree (a passed GPU fd makes
    one client visible in several processes — count it once)."""
    seen = {}
    for proc in report["processes"]:
        for client in (proc.get("gpu") or {}).get("clients", []):
            key = (client["driver"], client["client_id"])
            stats = seen.setdefault(key, {})
            for k, v in client["stats"].items():
                stats[k] = max(stats.get(k, 0), v)
    totals = {}
    for place in _GPU_PLACES:
        total = 0
        for stats in seen.values():
            val = stats.get(f"drm-total-{place}", stats.get(f"drm-memory-{place}"))
            if val:
                total += val
        if total:
            totals[f"{place}_kb"] = total
    return totals


# ── threads ───────────────────────────────────────────────────────────
def read_threads(proc_root, pid, top=DEFAULT_TOP):
    """{'count': n, 'names': [{comm, count}...]} from /proc/<pid>/task.

    comm is the kernel's 15-char thread name; grouped by name so the
    thread factories (Qt, Chromium GPU pools, PortAudio, our workers)
    show up as counts instead of 80 identical rows.
    """
    task = os.path.join(proc_root, str(pid), "task")
    try:
        tids = os.listdir(task)
    except OSError:
        return {}
    counts = {}
    for tid in tids:
        comm = _read_bytes(os.path.join(task, tid, "comm")).decode(
            "utf-8", "replace").strip() or "?"
        counts[comm] = counts.get(comm, 0) + 1
    names = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return {"count": len(tids), "distinct_names": len(counts),
            "names": [{"comm": c, "count": n} for c, n in names[:top]]}


# ── anonymous-map histogram (who holds the anon RSS) ──────────────────
# Buckets by per-mapping Rss in kB: the round-2 live evidence splits into
# "six maps >= 8 MB hold 149 MB / 14 maps of 1-8 MB / 120 small" — same
# shape, one glance. glibc thread stacks and malloc arenas land in the
# 1 MB - 64 MB buckets (arena heaps grow in 64 MB steps on 64-bit).
ANON_BUCKETS_KB = (64, 1024, 8192, 65536)


def _bucket_label(i):
    edges = ("64 kB", "1 MB", "8 MB", "64 MB")
    if i == 0:
        return f"< {edges[0]}"
    if i >= len(edges):
        return f">= {edges[-1]}"
    return f"{edges[i - 1]} - {edges[i]}"


def read_anon_histogram(proc_root, pid):
    """Histogram of anonymous mappings by per-map Rss (smaps).

    Counts '[anon]' (unnamed) and '[anon:...]' (named, e.g. scudo/llvm)
    maps; [heap] and [stack] are tracked separately and NOT mixed in —
    they are the C runtime heap and the main stack, not the mystery maps.
    """
    text = _read_bytes(os.path.join(proc_root, str(pid), "smaps")).decode(
        "utf-8", "replace")
    buckets = [0] * (len(ANON_BUCKETS_KB) + 1)
    sums = [0] * (len(ANON_BUCKETS_KB) + 1)
    other = {"[heap]": 0, "[stack]": 0}
    current, collecting = "[anon]", False
    for line in text.splitlines():
        m = _SMAPS_HEADER.match(line)
        if m:
            path = m.group("path") or "[anon]"
            current = path
            collecting = path == "[anon]" or path.startswith("[anon:") \
                or path in other
            continue
        key, _, rest = line.partition(":")
        if key != "Rss" or not collecting:
            continue
        val = rest.split()
        if not val:
            continue
        try:
            rss = int(val[0])
        except ValueError:
            continue
        if current in other:
            other[current] += rss
            continue
        i = 0
        while i < len(ANON_BUCKETS_KB) and rss >= ANON_BUCKETS_KB[i]:
            i += 1
        buckets[i] += 1
        sums[i] += rss
    out = [{"bucket": _bucket_label(i), "count": buckets[i], "rss_kb": sums[i]}
           for i in range(len(buckets)) if buckets[i]]
    total = sum(sums)
    for name, rss in other.items():
        if rss:
            out.append({"bucket": name, "count": 1, "rss_kb": rss})
    return {"anon_total_kb": total, "buckets": out}


def build_report(proc_root, root_pid, top=DEFAULT_TOP, mapping_kinds=("browser", "renderer")):
    tree = collect_tree(proc_root, root_pid)
    pids = [root_pid] + _flat_pids(tree)
    processes = []
    totals = {k: 0 for k in MEASURE_KEYS}
    thread_total = 0
    for pid in pids:
        argv = read_cmdline(proc_root, pid)
        if not argv and pid != root_pid:
            continue  # process vanished between listing and reading
        kind = classify(argv, pid == root_pid)
        measures = read_rollup(proc_root, pid)
        threads = read_threads(proc_root, pid, top)
        gpu = read_gpu_memory(proc_root, pid)
        entry = {
            "pid": pid,
            "kind": kind,
            "cmdline": argv,
            "thread_count": threads.get("count", 0),
            **{k: measures.get(k, 0) for k in MEASURE_KEYS},
        }
        if threads:
            entry["threads"] = threads
        if gpu:
            entry["gpu"] = gpu
        if kind in mapping_kinds:
            entry["top_mappings"] = read_top_mappings(proc_root, pid, top)
            entry["anon_histogram"] = read_anon_histogram(proc_root, pid)
        for k in MEASURE_KEYS:
            totals[k] += measures.get(k, 0)
        thread_total += threads.get("count", 0)
        processes.append(entry)
    return {"root_pid": root_pid, "processes": processes,
            "totals_kb": totals, "total_threads": thread_total,
            "gpu_totals_kb": gpu_tree_totals({"processes": processes})}


def format_report(report):
    lines = [f"Riko desktop memory report  (root pid {report['root_pid']})"]
    header = (f"{'pid':>8}  {'kind':<18} " + " ".join(f"{k:>10}" for k in MEASURE_KEYS)
              + f"  {'Thr':>4}   cmdline")
    lines.append(header)
    for p in report["processes"]:
        cmd = " ".join(os.path.basename(a) if i == 0 else a
                       for i, a in enumerate(p["cmdline"]))[:80]
        lines.append(f"{p['pid']:>8}  {p['kind']:<18} "
                     + " ".join(f"{p[k]:>10}" for k in MEASURE_KEYS)
                     + f"  {p.get('thread_count', 0):>4}   {cmd}")
    t = report["totals_kb"]
    lines.append(f"{'TOTAL':>8}  {'':<18} " + " ".join(f"{t[k]:>10}" for k in MEASURE_KEYS)
                 + f"  {report.get('total_threads', 0):>4}   (kB)")
    gpu = report.get("gpu_totals_kb") or {}
    if gpu:
        # unique drm clients across the tree: a GPU fd passed to a child
        # would otherwise count the same buffers twice
        lines.append("GPU memory (unique drm clients, kB): "
                     + "  ".join(f"{k[:-3]}={v}" for k, v in sorted(gpu.items())))
    for p in report["processes"]:
        sections = []
        gpu = (p.get("gpu") or {}).get("summary_kb")
        if gpu:
            row = "  ".join(f"{k[:-3]}={v} kB" for k, v in sorted(gpu.items()))
            n = len((p.get("gpu") or {}).get("clients", []))
            sections.append(f"gpu ({n} drm client(s)): {row}")
        threads = p.get("threads") or {}
        if threads.get("names"):
            shown = threads["names"]
            names = ", ".join(f"{n['comm']}x{n['count']}" for n in shown)
            extra = threads["distinct_names"] - len(shown)
            if extra > 0:
                names += f" (+{extra} more names)"
            sections.append(f"threads ({threads['count']}): {names}")
        hist = p.get("anon_histogram")
        if hist and hist.get("buckets"):
            rows = "; ".join(f"{b['bucket']}: {b['count']} map(s) {b['rss_kb']} kB"
                             for b in hist["buckets"])
            sections.append(f"anon maps ({hist['anon_total_kb']} kB total): {rows}")
        for m in p.get("top_mappings", []):
            sections.append(f"{m['rss_kb']:>10} kB  {m['mapping']}")
        if sections:
            lines.append(f"\npid {p['pid']} ({p['kind']}):")
            lines.extend("    " + s for s in sections)
    return "\n".join(lines)


def watch(proc_root, root_pid, interval_s, count, top=DEFAULT_TOP):
    """Sample the tree `count` times at >= MIN_WATCH_INTERVAL_S and show growth."""
    interval_s = max(float(interval_s), MIN_WATCH_INTERVAL_S)
    import time
    samples = []
    for i in range(int(count)):
        if i:
            time.sleep(interval_s)
        samples.append(build_report(proc_root, root_pid, top=top))
    first, last = samples[0], samples[-1]
    lines = [f"watch: {len(samples)} samples, {interval_s:g}s apart "
             f"(first sample shown below, then growth first->last)"]
    lines.append(format_report(first))
    by_pid_first = {p["pid"]: p for p in first["processes"]}
    lines.append("\ngrowth first -> last (kB):")
    lines.append(f"{'pid':>8}  {'kind':<18} {'d_Pss':>10} {'d_Rss':>10} {'d_Swap':>10}")
    for p in last["processes"]:
        f0 = by_pid_first.get(p["pid"])
        if f0 is None:
            lines.append(f"{p['pid']:>8}  {p['kind']:<18} {'new process':>10}")
            continue
        lines.append(f"{p['pid']:>8}  {p['kind']:<18} "
                     f"{p['Pss'] - f0['Pss']:>+10} {p['Rss'] - f0['Rss']:>+10} "
                     f"{p['Swap'] - f0['Swap']:>+10}")
    lines.append(f"{'TOTAL':>8}  {'':<18} "
                 f"{last['totals_kb']['Pss'] - first['totals_kb']['Pss']:>+10} "
                 f"{last['totals_kb']['Rss'] - first['totals_kb']['Rss']:>+10} "
                 f"{last['totals_kb']['Swap'] - first['totals_kb']['Swap']:>+10}")
    return "\n".join(lines)


def main(argv=None, proc_root="/proc", self_pid=None):
    ap = argparse.ArgumentParser(description="Memory report for the running Riko desktop app.")
    ap.add_argument("--pid", type=int, help="root pid (default: find the desktop.py process)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--top", type=int, default=DEFAULT_TOP,
                    help=f"top-N mappings per browser/renderer process (default {DEFAULT_TOP})")
    ap.add_argument("--watch", type=float, metavar="SECS",
                    help=f"sample every SECS (min {MIN_WATCH_INTERVAL_S:g})")
    ap.add_argument("--count", type=int, default=3, help="samples for --watch (default 3)")
    ap.add_argument("--proc-root", default=proc_root,
                    help="proc filesystem root (tests point this at a fixture)")
    args = ap.parse_args(argv)

    root = args.pid
    if root is None:
        pids = find_app_pids(args.proc_root, exclude_pid=self_pid or os.getpid())
        if not pids:
            print("no desktop.py process found (use --pid)", file=sys.stderr)
            return 2
        root = pids[0]
    if args.watch is not None:
        out = watch(args.proc_root, root, args.watch, max(args.count, 2), args.top)
    else:
        report = build_report(args.proc_root, root, args.top)
        out = json.dumps(report, indent=2) if args.json else format_report(report)
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
