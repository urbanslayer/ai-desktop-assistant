#!/usr/bin/env python3
"""Memory report for the running Riko desktop app (BACKLOG item 16).

Walks the desktop.py process tree through /proc — the Python/Qt browser
process plus every QtWebEngine child (zygote / renderer / utility / gpu) —
and prints RSS / Pss / Pss_Anon / Pss_File / Swap per process and totals,
read-only, from smaps_rollup. For the browser and renderer processes it
also shows the top mappings by Rss (smaps, grouped by file path or
[anon:*] tag) so you can see WHERE the memory lives.

    uv run python scripts/mem_report.py                 # find the app tree
    uv run python scripts/mem_report.py --pid 1234      # explicit root
    uv run python scripts/mem_report.py --json          # machine-readable
    uv run python scripts/mem_report.py --watch 10 --count 6   # growth over time

Stdlib only; nothing here writes to or signals the target processes.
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
    return argv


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


def build_report(proc_root, root_pid, top=DEFAULT_TOP, mapping_kinds=("browser", "renderer")):
    tree = collect_tree(proc_root, root_pid)
    pids = [root_pid] + _flat_pids(tree)
    processes = []
    totals = {k: 0 for k in MEASURE_KEYS}
    for pid in pids:
        argv = read_cmdline(proc_root, pid)
        if not argv and pid != root_pid:
            continue  # process vanished between listing and reading
        kind = classify(argv, pid == root_pid)
        measures = read_rollup(proc_root, pid)
        entry = {
            "pid": pid,
            "kind": kind,
            "cmdline": argv,
            **{k: measures.get(k, 0) for k in MEASURE_KEYS},
        }
        if kind in mapping_kinds:
            entry["top_mappings"] = read_top_mappings(proc_root, pid, top)
        for k in MEASURE_KEYS:
            totals[k] += measures.get(k, 0)
        processes.append(entry)
    return {"root_pid": root_pid, "processes": processes, "totals_kb": totals}


def format_report(report):
    lines = [f"Riko desktop memory report  (root pid {report['root_pid']})"]
    header = (f"{'pid':>8}  {'kind':<18} " + " ".join(f"{k:>10}" for k in MEASURE_KEYS)
              + "   cmdline")
    lines.append(header)
    for p in report["processes"]:
        cmd = " ".join(os.path.basename(a) if i == 0 else a
                       for i, a in enumerate(p["cmdline"]))[:80]
        lines.append(f"{p['pid']:>8}  {p['kind']:<18} "
                     + " ".join(f"{p[k]:>10}" for k in MEASURE_KEYS) + f"   {cmd}")
    t = report["totals_kb"]
    lines.append(f"{'TOTAL':>8}  {'':<18} " + " ".join(f"{t[k]:>10}" for k in MEASURE_KEYS)
                 + "   (kB)")
    for p in report["processes"]:
        if "top_mappings" in p:
            lines.append(f"\ntop mappings — pid {p['pid']} ({p['kind']}):")
            for m in p["top_mappings"]:
                lines.append(f"    {m['rss_kb']:>10} kB  {m['mapping']}")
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
