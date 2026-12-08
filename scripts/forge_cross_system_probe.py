#!/usr/bin/env python3
"""forge cross-system probe — drives a REAL, running forge-api over HTTP.

Skeleton for round TF1: exercises health -> proposal -> approve -> build ->
deploy -> MCP tools/call against a live deployment (container check with
RIKO_FORGE_FAKE_BACKENDS=1, and later the reviewer extends it to the real
cloud backend + hub integration).

Usage:
    RIKO_FORGE_KEY=... python3 scripts/forge_cross_system_probe.py \
        [--base http://127.0.0.1:18006]

Stdlib only; never prints secrets. Exit 0 = all steps passed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

FAILS: list = []


def step(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
    if not ok:
        FAILS.append(name)


def _loads(raw):
    """JSON body, or the `data:` frame of a single-message SSE body."""
    if raw.lstrip().startswith((b"event:", b"data:")):
        for line in raw.decode("utf-8", "replace").splitlines():
            if line.startswith("data:"):
                return json.loads(line[5:].strip())
        return None
    return json.loads(raw) if raw else None


def req(base, path, key=None, method="GET", body=None, headers=None, timeout=30):
    h = {"content-type": "application/json"}
    if key:
        h["authorization"] = f"Bearer {key}"
    for k, v in (headers or {}).items():
        h[k] = v
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, _loads(raw), dict(resp.headers)
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw), dict(e.headers)
        except Exception:
            return e.code, {"raw": raw[:200].decode("utf8", "replace")}, dict(e.headers)


class Mcp:
    """Minimal streamable-HTTP MCP client (stdlib) for the probe."""

    def __init__(self, base, key):
        self.base, self.key, self.session = base + "/mcp", key, {}
        self.n = 0

    def rpc(self, method, params=None, notify=False):
        self.n += 1
        msg = {"jsonrpc": "2.0", "method": method}
        if not notify:
            msg["id"] = self.n
        if params is not None:
            msg["params"] = params
        st, body, hdrs = req(self.base, "", self.key, "POST", msg,
                             {"accept": "application/json, text/event-stream",
                              **({"mcp-session-id": self.session} if self.session else {})})
        if st >= 400:
            raise RuntimeError(f"mcp {method}: HTTP {st} {body}")
        sid = hdrs.get("mcp-session-id") or hdrs.get("Mcp-Session-Id")
        if sid:
            self.session = sid
        if notify:
            return None
        if isinstance(body, dict) and "result" in body:
            return body["result"]
        if isinstance(body, dict) and "error" in body:
            raise RuntimeError(f"mcp {method}: {body['error']}")
        raise RuntimeError(f"mcp {method}: unexpected reply {str(body)[:120]}")

    def init(self):
        self.rpc("initialize", {"protocolVersion": "2025-03-26",
                                "capabilities": {},
                                "clientInfo": {"name": "forge-probe", "version": "1"}})
        self.rpc("notifications/initialized", notify=True)


def wait_build(base, key, bid, want, timeout=300):
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        st, b, _ = req(base, f"/builds/{bid}", key)
        if st == 200:
            last = b["state"]
            if last in (want, "failed", "cancelled"):
                return last, b
        time.sleep(1.0)
    return "timeout:" + last, {}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=os.environ.get(
        "FORGE_BASE", "http://127.0.0.1:18006"))
    ap.add_argument("--key", default=os.environ.get("RIKO_FORGE_KEY", ""))
    args = ap.parse_args()
    base, key = args.base.rstrip("/"), args.key
    if not key:
        print("RIKO_FORGE_KEY not set", file=sys.stderr)
        return 2

    st, h, _ = req(base, "/health")
    step("health", st == 200, str(h))
    st, _, _ = req(base, "/proposals")
    step("auth: 401 without key", st == 401, f"got {st}")

    st, p, _ = req(base, "/proposals", key, "POST", {
        "need": "container check: echo text back", "examples": ["echo hi"],
        "persona": "probe", "existing_tool_names": []})
    step("propose", st == 201, str(p))
    pid = (p or {}).get("id", "")
    st, a, _ = req(base, f"/proposals/{pid}/approve", key, "POST", {})
    step("approve", st == 200, str(a))
    bid = (a or {}).get("build_id", "")

    state, b = wait_build(base, key, bid, "awaiting_owner")
    step("build reaches awaiting_owner", state == "awaiting_owner",
         f"state={state} err={b.get('error', '')}")
    if state != "awaiting_owner":
        st, log, _ = req(base, f"/builds/{bid}/log", key)
        for row in (log or {}).get("log", [])[-15:]:
            print("   log:", row.get("line"))
        return 1

    st, d, _ = req(base, f"/builds/{bid}/deploy", key, "POST", {})
    step("deploy", st == 200, str(d))

    m = Mcp(base, key)
    m.init()
    tools = m.rpc("tools/list", {}).get("tools", [])
    names = [t["name"] for t in tools]
    step("mcp tools/list has echo_back", "echo_back" in names, str(names))
    if "echo_back" in names:
        r = m.rpc("tools/call", {"name": "echo_back",
                                 "arguments": {"text": "probe-ping"}})
        txt = (r.get("content") or [{}])[0].get("text", "")
        step("mcp tools/call runs in forge-runner",
             (not r.get("isError")) and txt == "echo: probe-ping", txt)

    print("\n" + ("ALL PASS" if not FAILS else f"FAILED: {FAILS}"))
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
