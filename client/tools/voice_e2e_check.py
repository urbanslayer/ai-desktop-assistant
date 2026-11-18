#!/usr/bin/env python3
"""End-to-end voice check against the REAL viewer server (docs/SOLOIST.md bug).

Harness difference that matters: client/tools/capture_frames.py stubs /next
with an HTTP/1.0 handler, so it can never see the page <-> HTTP/1.1
keep-alive interactions. This tool runs the real riko.viewer (with a tiny
fake hub for /avatar.vrm) and loads the page in a silent headless Chromium
(--mute-audio, PULSE_SERVER=/nonexistent, owner rule: ONE capture at a time,
never during a pytest run).

Modes:
  --clips N        queue N real WAV clips through viewer.play's exact steps
                   (say event + clip + wait for the page's /done) and fail if
                   the page takes longer than clip length + --grace seconds.
                   Two clips back to back prove release -> re-arm works.
  --soak SECS      just let the page run (voice polling + optional ticker +
                   one clip every --reply-every seconds) while sampling the
                   renderer process' smaps_rollup (Pss/Rss/Anonymous/Swap)
                   every second; print the growth per second. The
                   docs/MEMORY.md incident gate: renderer private memory
                   (Rss+Swap) must stay flat.

Usage (scratch ports only, never the owner's live app):
  python client/tools/voice_e2e_check.py --clips 2
  python client/tools/voice_e2e_check.py --soak 300 --vrm ~/jahoda.vrm
Exit 0 = pass, 1 = fail (clip end missed / growth over budget), 2 = setup.
"""
import argparse
import io
import json
import math
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
os.environ.setdefault("RIKO_APP_STATE_DIR", tempfile.mkdtemp(prefix="e2e-state-"))
os.environ.setdefault("RIKO_CONFIG_DIR", tempfile.mkdtemp(prefix="e2e-conf-"))
os.environ.setdefault("RIKO_AVATAR_CACHE", tempfile.mkdtemp(prefix="e2e-av-"))
os.environ.setdefault("RIKO_ROAM_STATE", os.path.join(os.environ["RIKO_APP_STATE_DIR"], "roam.json"))


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_clip_wav(seconds=1.2, rate=22050):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(
            int(12000 * math.sin(2 * math.pi * 440 * i / rate)).to_bytes(2, "little", signed=True)
            for i in range(int(seconds * rate))))
    return buf.getvalue()


class FakeHub(BaseHTTPRequestHandler):
    """The three endpoints riko.viewer touches for the page's avatar."""

    vrm_bytes = b""
    persona = {"id": "e2e", "name": "E2E", "avatar_version": 1}

    def _send(self, body, ctype, status=200):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/state":
            return self._send(json.dumps({"active": self.persona}).encode(), "application/json")
        if path == "/api/personas":
            return self._send(json.dumps([self.persona]).encode(), "application/json")
        if path.endswith("/avatar"):
            return self._send(self.vrm_bytes, "model/gltf-binary")
        return self._send(b'{"detail":"nope"}', "application/json", 404)

    def log_message(self, format="", *a):  # noqa: A002 (base name)
        pass


def renderer_pids(root_pid):
    kids = {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat", "rb") as f:
                ppid = int(f.read().rsplit(b")", 1)[1].split()[1])
            kids.setdefault(ppid, []).append(int(d))
        except (OSError, ValueError, IndexError):
            continue
    out, stack = {root_pid}, [root_pid]
    while stack:
        for k in kids.get(stack.pop(), []):
            if k not in out:
                out.add(k)
                stack.append(k)
    return out


def find_renderer(root_pid, profile):
    best, best_rss = None, -1
    for pid in renderer_pids(root_pid):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmd = f.read().decode(errors="replace")
        except OSError:
            continue
        if "--type=renderer" in cmd and profile in cmd:
            try:
                rss = int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * 4
            except (OSError, ValueError, IndexError):
                rss = 0
            if rss > best_rss:
                best, best_rss = pid, rss
    return best


def rollup(pid):
    out = {}
    try:
        with open(f"/proc/{pid}/smaps_rollup") as f:
            for line in f:
                k, _, v = line.partition(":")
                if k.strip() in ("Pss", "Rss", "Anonymous", "Swap"):
                    out[k.strip()] = int(v.split()[0])  # kB
    except OSError:
        return None
    return out


def breakdown(pid):
    """Rss (kB) per smaps mapping label (bucket), for leak attribution."""
    hdr = re.compile(r"^([0-9a-f]+)-([0-9a-f]+) \S+ \S+ \S+ \S+(.*)$")
    agg = {}
    try:
        with open(f"/proc/{pid}/smaps") as f:
            name = "[anon]"
            for line in f:
                m = hdr.match(line)
                if m:
                    name = m.group(3).strip() or "[anon]"
                elif line.startswith("Rss:"):
                    agg[name] = agg.get(name, 0) + int(line.split()[1])
    except OSError:
        return {}
    return agg


def heap_diff_capture(devtools_port, timeout_s=120):
    """CDP HeapProfiler.takeHeapSnapshot -> aggregated {type||name: [count, bytes]}.

    stdlib + the project's `websockets` dep; the page target is picked by URL
    containing 'desktop=1'. Aggregates in one pass and throws the snapshot
    away, so a 300 MB heap costs one parse, not retention.
    """
    import json as _json
    import urllib.request
    from websockets.sync.client import connect as ws_connect
    with urllib.request.urlopen(f"http://127.0.0.1:{devtools_port}/json", timeout=10) as r:
        targets = _json.load(r)
    page = next(t for t in targets if t.get("type") == "page" and "desktop=1" in t.get("url", ""))
    agg = {}
    with ws_connect(page["webSocketDebuggerUrl"], max_size=None) as ws:
        mid = 0

        def cmd(method, **params):
            nonlocal mid
            mid += 1
            ws.send(_json.dumps({"id": mid, "method": method, "params": params}))
            return mid

        want = cmd("HeapProfiler.enable")
        want2 = cmd("HeapProfiler.takeHeapSnapshot", reportProgress=False)
        buf = []
        done = set()
        t_end = time.monotonic() + timeout_s
        while len(done) < 2 and time.monotonic() < t_end:
            msg = _json.loads(ws.recv(timeout=max(0.1, t_end - time.monotonic())))
            if msg.get("id") in (want, want2):
                done.add(msg["id"])
            elif msg.get("method") == "HeapProfiler.addHeapSnapshotChunk":
                buf.append(msg["params"]["chunk"])
        # buf is the snapshot JSON split into chunks: stream-parse the tail
        # by concatenating then json.loads (snapshots here stay < ~400 MB)
        snap = _json.loads("".join(buf))
    meta = snap["snapshot"]["meta"]
    nf = meta["node_fields"]
    stride = len(nf)
    strings = snap.get("strings")
    full_fmt = "name" in nf  # newer Chromium 'full' snapshot: names inline, node_types nested
    if full_fmt:
        types = meta["node_types"][0]
    else:
        types = meta["node_types"][1:]  # legacy .heapsnapshot: leading label is not an entry
    nodes = snap["nodes"]

    def node_key(i):
        t_i = nodes[i + nf.index("type")]
        tname = types[t_i] if 0 <= t_i < len(types) else f"type{t_i}"
        if full_fmt:
            nm = nodes[i + nf.index("name")]
            label = strings[nm] if strings and isinstance(nm, int) and 0 <= nm < len(strings) \
                else (nm if isinstance(nm, str) else "")
        else:
            label = strings[nodes[i + nf.index("name_or_index")]] \
                if tname in ("object", "closure", "regexp", "synthetic", "string", "number") \
                else ""
        return f"{tname}:{label}" if label else tname

    edges = snap["edges"]
    ef = meta["edge_fields"]
    for i in range(0, len(nodes), stride):
        key = node_key(i)
        c, b = agg.get(key, (0, 0))
        agg[key] = (c + 1, b + nodes[i + nf.index("self_size")])
    # retained-ish proxy: count outgoing edges per key too (who grows edges)
    e_agg = {}
    n_e_stride = len(ef)
    for i in range(0, len(nodes), stride):
        ec = nodes[i + nf.index("edge_count")]
        if ec:
            c, b = e_agg.get(node_key(i), (0, 0))
            e_agg[node_key(i)] = (c + ec, b)
    # two-hop retainer chains for leaked-fetch suspects
    if "raw_resource" in os.environ.get("RIKO_E2E_DEBUG", ""):
        import bisect
        starts = list(range(0, len(nodes), stride))
        e_stride = len(ef)
        e_to = ef.index("to_node")
        e_name = ef.index("name_or_index")
        e_type = ef.index("type")
        etypes = meta.get("edge_types", [[], "string_or_number", "node"])[0]

        def edge_label(ei):
            t = etypes[edges[ei + e_type]] if edges[ei + e_type] < len(etypes) else "?"
            if t == "property":
                return f"property[{strings[edges[ei + e_name]]}]"
            return f"{t}[{edges[ei + e_name]}]"

        def walk_edges(node_start):
            ec = nodes[node_start + nf.index("edge_count")]
            base = bisect.bisect_right(edge_offsets, node_start) - 1
            for k in range(ec):
                yield base + k * e_stride

        edge_offsets = []
        acc = 0
        for i in range(0, len(nodes), stride):
            edge_offsets.append(acc)
            acc += nodes[i + nf.index("edge_count")] * e_stride

        def retainer_names(target_start):
            out = []
            for ei in range(0, len(edges), e_stride):
                if edges[ei + e_to] == target_start:
                    src = starts[bisect.bisect_right(edge_offsets, edges[ei + e_to]) - 1]
                    out.append((node_key(target_start), edge_label(ei)))
            return out

        suspects = ("blink::RawResource", "blink::ThreadableLoader")
        by_src = {}
        # who points AT suspects, and who points at those (2 hops)
        suspects_at = {}
        for i in range(0, len(nodes), stride):
            k = node_key(i)
            if k in suspects:
                suspects_at[i] = k
        for ei in range(0, len(edges), e_stride):
            to = edges[ei + e_to]
            if to in suspects_at:
                src_off = max((o for o in starts if o < to or o == to), default=0)
                # find source node: edges are grouped by source in node order
                si = starts[bisect.bisect_right(edge_offsets,
                                                ei // e_stride) - 1] if False else None
                by_src.setdefault((None, suspects_at[to]), []).append(edge_label(ei))
        # simpler: scan sources by their edge ranges
        by_src = {}
        for ni, i in enumerate(starts):
            base = edge_offsets[ni]
            for k in range(nodes[i + nf.index("edge_count")]):
                ei = base + k * e_stride
                to = edges[ei + e_to]
                if to in suspects_at:
                    key = (node_key(i), suspects_at[to])
                    by_src[key] = by_src.get(key, 0) + 1
        for (src, tgt), cnt in sorted(by_src.items(), key=lambda kv: -kv[1])[:20]:
            print(f"[heap] retainer(1hop) {src} -> {tgt}: {cnt}", flush=True)
        # second hop: who retains the top 1-hop retainers
        top1 = [k[0] for k, _ in sorted(by_src.items(), key=lambda kv: -kv[1])[:5]]
        # (names only; exact-node 2-hop would need per-object ids — names are
        #  enough to attribute the owning JS structure)
        print("[heap] top 1-hop retainer names:", top1, flush=True)
    del snap, buf
    return {"nodes": agg, "edges": e_agg}


JS_FETCH_STATS = r"""
(() => {
  if (window.__fetchStat) return 'already';
  const stat = window.__fetchStat = {};
  const urlstat = window.__urlStat = {created: 0, revoked: 0};
  const bump = (k, f, n) => { const s = stat[k] = stat[k] || {n: 0, resolved: 0,
      rejected: 0, unconsumed: 0}; s[f] += n; };
  const f = window.fetch.bind(window);
  window.fetch = (u, o) => {
    let key = (o && o.method || 'GET') + ' ' + String(u).split('?')[0];
    if (key.includes('/clip/')) key = key.replace(/\/clip\/\d+/, '/clip/N');
    bump(key, 'n', 1);
    const p = f(u, o);
    p.then(r => {
      bump(key, 'resolved', 1);
      if (!r.body) return;
      let consumed = false;
      const gr = r.body.getReader.bind(r.body), ca = r.body.cancel.bind(r.body);
      r.body.getReader = () => { consumed = true; return gr(); };
      r.body.cancel = (x) => { consumed = true; return ca(x); };
      if (r.clone) { const oc = r.clone.bind(r); r.clone = () => { consumed = true; return oc(); }; }
      setTimeout(() => { if (!consumed) bump(key, 'unconsumed', 1); }, 5000);
    }, () => bump(key, 'rejected', 1));
    return p;
  };
  const oc = URL.createObjectURL.bind(URL), orv = URL.revokeObjectURL.bind(URL);
  URL.createObjectURL = (b) => { urlstat.created++; return oc(b); };
  URL.revokeObjectURL = (u) => { urlstat.revoked++; return orv(u); };
  return 'armed';
})()
"""


def cdp_eval(devtools_port, expr, timeout_s=10):
    import json as _j
    import urllib.request
    import websockets.sync.client as wsc
    with urllib.request.urlopen(f"http://127.0.0.1:{devtools_port}/json", timeout=5) as r:
        tgt = next(t for t in _j.load(r) if t.get("type") == "page" and "desktop=1" in t.get("url", ""))
    with wsc.connect(tgt["webSocketDebuggerUrl"], max_size=None) as ws:
        ws.send(_j.dumps({"id": 1, "method": "Runtime.enable"}))
        ws.send(_j.dumps({"id": 2, "method": "Runtime.evaluate",
                          "params": {"expression": expr, "returnByValue": True}}))
        t_end = time.monotonic() + timeout_s
        while time.monotonic() < t_end:
            m = _j.loads(ws.recv(timeout=max(0.1, t_end - time.monotonic())))
            if m.get("id") == 2:
                return m.get("result", {}).get("result", {}).get("value")
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clips", type=int, default=0, help="queue N clips, assert /done in len+grace")
    ap.add_argument("--grace", type=float, default=1.0)
    ap.add_argument("--clip-len", type=float, default=1.2)
    ap.add_argument("--soak", type=float, default=0, help="seconds to watch renderer memory")
    ap.add_argument("--reply-every", type=float, default=20.0, help="with --soak: clip cadence")
    ap.add_argument("--ticker", action="store_true", help="with --soak: turn the song ticker on")
    ap.add_argument("--vrm", default=str(REPO / "character_files" / "sample_avatar.vrm"))
    ap.add_argument("--max-growth-kb-s", type=float, default=0.0,
                    help="with --soak: fail if (Rss+Swap) slope exceeds this (0 = report only)")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--http10", action="store_true",
                    help="serve the viewer over HTTP/1.0 (no keep-alive): A/B the "
                         "leak against the round-2 keep-alive handler")
    ap.add_argument("--probe", action="store_true",
                    help="page ?voiceprobe=1 (console spam every 100 ms; off by "
                         "default so soak runs match the owner page exactly)")
    ap.add_argument("--no-memprobe", action="store_true",
                    help="with --soak: don't add the page ?memprobe=1 probe "
                         "(exact owner parity: he doesn't run it; sampling "
                         "reads /proc anyway)")
    ap.add_argument("--fetchstat", action="store_true",
                    help="with --soak: wrap window.fetch/URL.createObjectURL, print per-URL "
                         "fetch counts + bodies never consumed at the end of the soak")
    ap.add_argument("--heap-diff", action="store_true",
                    help="with --soak: CDP heap snapshot at 25%% and 80%% of the "
                         "run, print the top node-type deltas (leak attribution)")
    args = ap.parse_args()

    vrm = Path(args.vrm).read_bytes()
    FakeHub.vrm_bytes = vrm
    hub_port = free_port()
    hub = ThreadingHTTPServer(("127.0.0.1", hub_port), FakeHub)
    threading.Thread(target=hub.serve_forever, daemon=True).start()

    from riko import hub_client, viewer
    hub_client._reset()
    hub_client.connect({"hub": {"mode": "local", "local_port": hub_port}})
    viewer.PORT = args.port or free_port()
    if args.http10:
        viewer._Handler.protocol_version = "HTTP/1.0"
    server = viewer.start({"desktop": {"width": 420, "height": 680, "bubble_seconds": 8}})

    profile = tempfile.mkdtemp(prefix="e2e-chrome-")
    url = (f"http://127.0.0.1:{viewer.PORT}/?desktop=1"
           + ("&voiceprobe=1" if args.probe else "")
           + ("&memprobe=1" if args.soak and not args.no_memprobe else ""))
    cmd = ["chromium", "--headless=new", f"--user-data-dir={profile}", "--no-sandbox",
           "--enable-unsafe-swiftshader", "--use-gl=angle", "--use-angle=swiftshader",
           "--autoplay-policy=no-user-gesture-required", "--mute-audio",
           "--window-size=420,680", "--disable-dev-shm-usage", "--hide-scrollbars",
           "--enable-logging=stderr"]
    devtools_port = 0
    if args.heap_diff or args.fetchstat:
        devtools_port = free_port()
        cmd.append(f"--remote-debugging-port={devtools_port}")
    cmd.append(url)
    assert "--mute-audio" in cmd
    env = dict(os.environ, PULSE_SERVER="/nonexistent")
    outdir = tempfile.mkdtemp(prefix="e2e-out-")
    errlog = open(os.path.join(outdir, "chromium.log"), "wb")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=errlog,
                            start_new_session=True, env=env)
    failed = []
    try:
        # wait for the page to poll (/next) — proves the browser loaded it
        deadline = time.monotonic() + 90
        while viewer.time.monotonic() - getattr(viewer, "_page_last_seen", float("-inf")) > 2 \
                and time.monotonic() < deadline:
            if proc.poll() is not None:
                print("[e2e] chromium died; see", os.path.join(outdir, "chromium.log"))
                return 2
            time.sleep(0.2)
        print("[e2e] page is polling", flush=True)

        audio_dir = REPO / "client" / "audio"
        audio_dir.mkdir(exist_ok=True)

        def one_clip(n, wait_budget_extra):
            """Reproduce viewer.play's exact steps with a TIGHT wait."""
            wav = audio_dir / f"e2e_clip{n}.wav"
            wav.write_bytes(make_clip_wav(args.clip_len))
            viewer.emit("say", text=f"e2e clip {n}", seconds=args.clip_len)
            viewer._finished.clear()
            viewer._clips.put(f"audio/{wav.name}?v={time.time()}")
            t0 = time.monotonic()
            ok = viewer._finished.wait(args.clip_len + wait_budget_extra)
            dt = time.monotonic() - t0
            tag = "OK" if ok else "MISS"
            print(f"[e2e] clip{n}: end {tag} after {dt:.2f}s "
                  f"(budget {args.clip_len + wait_budget_extra:.2f}s)", flush=True)
            wav.unlink(missing_ok=True)
            return ok, dt

        if args.clips:
            for i in range(args.clips):
                ok, _ = one_clip(i + 1, args.grace)
                if not ok:
                    failed.append(f"clip {i + 1} end not reported in {args.clip_len + args.grace}s")
                time.sleep(0.5)

        if args.soak:
            if args.ticker:
                # command shape per session._emit_music_state: music:state <json>
                viewer._events.put({"type": "command", "cmd": "music:state " + json.dumps(
                    {"playing": True, "uri": "spotify:track:e2e", "track": "E2E song",
                     "artists": "Nobody", "album": "x", "duration_ms": 240000,
                     "position_ms": 1000, "device": "Riko", "context_uri": ""})})
            t0 = time.monotonic()
            samples = []
            pid = None
            fired = 0
            brk = {}
            heaps = {}
            fs_armed = False
            fs_base = None
            while time.monotonic() - t0 < args.soak:
                pid = find_renderer(proc.pid, profile) or pid
                if devtools_port and args.fetchstat and not fs_armed and time.monotonic() - t0 > 3:
                    if cdp_eval(devtools_port, JS_FETCH_STATS) in ("armed", "already"):
                        fs_armed = True
                        fs_base = time.monotonic()
                if pid:
                    r = rollup(pid)
                    if r:
                        el = time.monotonic() - t0
                        samples.append((el, r))
                        if pid and (el < 5 or abs(el - args.soak * 0.5) < 1.5
                                    or args.soak - el < 1.5):
                            if not any(abs(s - el) < 30 for s in brk):
                                brk[round(el)] = breakdown(pid)
                # periodic replies ride the exact clip path (once each)
                if args.reply_every > 0 and fired * args.reply_every < (time.monotonic() - t0) - 3:
                    fired += 1
                    one_clip(100 + fired, 3.0)
                if args.heap_diff:
                    el2 = time.monotonic() - t0
                    for mark, key in ((args.soak * 0.25, "a"), (args.soak * 0.8, "b")):
                        if mark <= el2 < mark + 2 and key not in heaps:
                            print(f"[heap] snapshot {key} at {el2:.0f}s ...", flush=True)
                            heaps[key] = heap_diff_capture(devtools_port)
                time.sleep(1.0)
            if fs_armed and fs_base:
                dur = time.monotonic() - fs_base
                raw = cdp_eval(devtools_port,
                               "JSON.stringify([window.__fetchStat, window.__urlStat])")
                print(f"[fetch] over {dur:.0f}s:", flush=True)
                try:
                    st, us = json.loads(raw)
                    for k, s in sorted(st.items(), key=lambda kv: -kv[1]["n"]):
                        print(f"[fetch]  {k}: n={s['n']} resolved={s['resolved']} "
                              f"rejected={s['rejected']} UNCONSUMED={s['unconsumed']} "
                              f"({s['unconsumed'] / dur:.2f}/s)", flush=True)
                    print(f"[fetch]  blob urls: created={us['created']} revoked={us['revoked']}",
                          flush=True)
                except Exception as exc:  # noqa: BLE001
                    print(f"[fetch]  raw={raw!r} parse failed: {exc}", flush=True)
            if len(samples) > 4:
                warm = args.soak * 0.3
                tail = [(t, r) for t, r in samples if t >= warm]
                if len(tail) >= 4:
                    t0w, r0 = tail[0]
                    t1w, r1 = tail[-1]
                    slope_priv = ((r1["Rss"] + r1.get("Swap", 0))
                                  - (r0["Rss"] + r0.get("Swap", 0))) / max(1e-9, t1w - t0w)
                    slope_swap = (r1.get("Swap", 0) - r0.get("Swap", 0)) / max(1e-9, t1w - t0w)
                    last = samples[-1]
                    print(f"[mem] pid={pid} last: Rss={last[1]['Rss']//1024}MB "
                          f"Swap={last[1].get('Swap', 0)//1024}MB PSS={last[1]['Pss']//1024}MB "
                          f"anon={last[1]['Anonymous']//1024}MB")
                    print(f"[mem] after warm-up: private(Rss+Swap) slope={slope_priv:.1f} kB/s, "
                          f"Swap slope={slope_swap:.1f} kB/s over {t1w - t0w:.0f}s")
                    if args.max_growth_kb_s and slope_priv > args.max_growth_kb_s:
                        failed.append(f"renderer private slope {slope_priv:.1f} kB/s "
                                      f"> {args.max_growth_kb_s}")
                if len(brk) >= 2:
                    ks = sorted(brk)
                    b0, b1 = brk[ks[0]], brk[ks[-1]]
                    grow = sorted(((k, b1.get(k, 0) - b0.get(k, 0)) for k in set(b0) | set(b1)),
                                  key=lambda kv: -abs(kv[1]))[:10]
                    print(f"[mem] bucket Rss delta kB t={ks[0]}->{ks[-1]}: "
                          + ", ".join(f"{k}={d:+d}" for k, d in grow if abs(d) > 256))
            if len(heaps) == 2:
                dt = args.soak * 0.55
                n0, n1 = heaps["a"]["nodes"], heaps["b"]["nodes"]
                rows = sorted(((k, n1.get(k, (0, 0))[0] - n0.get(k, (0, 0))[0],
                                n1.get(k, (0, 0))[1] - n0.get(k, (0, 0))[1])
                               for k in set(n0) | set(n1)), key=lambda r: -r[2])
                print(f"[heap] node deltas over ~{dt:.0f}s (count, self bytes):")
                for k, dc, db in rows[:25]:
                    if abs(db) > 20000 or abs(dc) > 200:
                        print(f"[heap]   {k}: count {dc:+d}, self {db:+d} B")
            else:
                failed.append("no renderer samples")
    finally:
        proc.terminate()
        try:
            proc.wait(8)
        except subprocess.TimeoutExpired:
            subprocess.run(["pkill", "-TERM", "-P", str(proc.pid)], check=False)
            proc.kill()
        errlog.close()
        server.shutdown()
        server.server_close()
        hub.shutdown()
        hub.server_close()

    for f in failed:
        print("[e2e] FAIL:", f)
    print("[e2e]", "FAIL" if failed else "PASS")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
