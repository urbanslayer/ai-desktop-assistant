#!/usr/bin/env python3
"""forge cross-system probe — the REAL systems, no fakes of the hub/forge pair.

Two modes:

1. default (TF1 skeleton): drives an already-running forge-api over HTTP —
   health -> proposal -> approve -> build -> deploy -> MCP tools/call
   (container check with RIKO_FORGE_FAKE_BACKENDS=1).
       RIKO_FORGE_KEY=... python3 scripts/forge_cross_system_probe.py \
           [--base http://127.0.0.1:18006]

2. --integration (TF3b + TF10): ORCHESTRATES the whole real stack on scratch
   ports (18xxx only) and flows through HUB ROUTES ONLY:
       python3 scripts/forge_cross_system_probe.py --integration
   Starts: a stdlib scripted-LLM stub (serves the forge cloud backend, the
   forge local model and the hub brain; OpenAIBackend/LocalLLM hub-side and
   forge-side code is REAL), the REAL runner daemon (forge.runner.daemon —
   plain subprocess sandbox, no docker needed) and the REAL forge-api
   (forge.app.main, real pipeline/lint/pytest/call driver), and the REAL
   hub (python -m hub.server; `uvicorn hub.server:app` does NOT work).
   A local OpenAI-compatible stub stands in for the LLM (no real cloud, no
   claude CLI). Flow (TF10): status -> prompt breakdown -> PROPOSE through a
   hub chat turn (find_tools hint -> propose_tool) -> wait for the feasibility
   check (`assessed`, options on the proposal row) -> the ONE queued system
   note lands on the next person chat turn (never earlier, once only) ->
   approve ON THE SELECTED OPTION on the hub route -> wait for awaiting_owner
   -> deploy BLOCKED by the secrets+settings gate (409 with missing names) ->
   set the secret through the hub secrets route and the setting through the
   hub build-settings route (visible value) -> deploy -> poller reconnects the
   pack -> mcp_forge__<name> in /api/tools with permission ask, NOT in the
   always-set breakdown, IS in the keyword breakdown + a find_tools result,
   and a chat-driven call through the hub MCP manager returns the runner
   result WITH the secret marker. Every step prints PASS/FAIL; secrets never
   appear in output.

Stdlib only; never prints secrets. Exit 0 = all steps passed.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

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




# ═════════════════════════ TF3b integration mode ══════════════════════════
# Real forge-api + real runner daemon + real hub, all on scratch ports, with
# a scripted OpenAI-compatible stub for every LLM call (no real cloud, no
# claude CLI). The probe talks to the hub ONLY through /api routes.

NEED = "probe: echo the text back and flag the loaded api key"
SECRET = "sek" + "ret-probe-value-42"          # concat: maskers can't eat it
FORGE_KEY = "probe-" + "forge-key"
HUB_KEY = "probe-" + "hub-key"

TOOL_PY = (
    "def run(args, ctx):\n"
    "    text = str(args.get('text', ''))\n"
    "    try:\n"
    "        key = ctx.secret('PROBE_API_KEY')\n"
    "    except Exception:\n"
    "        key = ''\n"
    "    return 'echo: ' + text + (' [key]' if key else ' [nokey]')\n")
TEST_PY = (
    "from forge.toolkit.testing import FakeCtx\n"
    "import tool\n"
    "def test_nokey():\n"
    "    assert tool.run({'text': 'hi'}, FakeCtx()) == 'echo: hi [nokey]'\n"
    "def test_with_key():\n"
    "    ctx = FakeCtx(secrets={'PROBE_API_KEY': 'frozen'})\n"
    "    assert tool.run({'text': 'hi'}, ctx) == 'echo: hi [key]'\n")

# TF10: the feasibility check reply (schema per docs/TOOL_FORGE.md). Option
# a is the buildable one; b/c exercise the hand-off kinds.
ASSESS_REPLY = {
    "verdict": "feasible_with_changes",
    "summary": "A forge tool can echo text and read one declared secret.",
    "options": [
        {"id": "a", "kind": "forge_tool",
         "title": "Build a probe echo tool",
         "summary": "tool.run echoes args.text, flagged when the api key is "
                    "loaded; one declared secret, no hosts, no endpoints.",
         "endpoints": [], "settings": ["PROBE_SETTING"],
         "secrets": ["PROBE_API_KEY"],
         "owner_setup": "supply the api key and a probe setting value",
         "risk": "read", "est_cost_usd": 0.05},
        {"id": "b", "kind": "hub_builtin",
         "title": "Reuse the hub echo",
         "summary": "no build; the hub already echoes somewhere.",
         "endpoints": [], "settings": [], "secrets": [],
         "owner_setup": "", "risk": "read", "est_cost_usd": 0.0},
        {"id": "c", "kind": "manual",
         "title": "Hand to the developer",
         "summary": "build it by hand outside the forge.",
         "endpoints": [], "settings": [], "secrets": [],
         "owner_setup": "", "risk": "read", "est_cost_usd": 0.0}],
    "questions": ["Is one echo shape enough for the probe?"],
}

# TF11: a SECOND scripted proposal whose best option is hub_builtin —
# approving it must LAND ON THE HUB ROW as `handoff` (no build, no cost).
NEED2 = "probe: reuse the existing hub echo instead of building (tf11-handoff)"
ASSESS_REPLY_HANDOFF = {
    "verdict": "feasible",
    "summary": "The hub already echoes; nothing needs to be built.",
    "options": [
        {"id": "a", "kind": "hub_builtin",
         "title": "Reuse the hub echo",
         "summary": "no build; wire the need to the existing hub tool.",
         "endpoints": [], "settings": [], "secrets": [],
         "owner_setup": "", "risk": "read", "est_cost_usd": 0.0}],
    "questions": [],
}

PLAN_REPLY = {
    "feasible": True,
    "manifest": {
        "name": "probe_secret_echo", "version": 1,
        "description": "Echoes the given text back, flagged by the api key.",
        "keywords": ["probe", "echo"],
        "parameters": {"type": "object", "properties": {"text": {
            "type": "string", "description": "text to echo"}},
            "required": ["text"]},
        "risk": "read", "hosts": [], "secrets": ["PROBE_API_KEY"],
        "endpoints": [], "settings": ["PROBE_SETTING"],
        "timeout_s": 10, "max_output_chars": 500},
    "test_tool_py": TEST_PY,
    "implementation_notes": ("Return 'echo: ' + args['text']; append ' [key]' "
                             "when ctx.secrets.get('PROBE_API_KEY') is set, "
                             "else ' [nokey]'."),
}
REVIEW_REPLY = {"verdict": "pass", "findings": [],
                "risk_notes": "read-only echo, one declared secret",
                "host_justification": "no hosts"}


def _chat_msg(msg: dict) -> dict:
    return {"id": "chatcmpl-stub", "object": "chat.completion",
            "model": "stub-model",
            "choices": [{"index": 0, "message": {"role": "assistant", **msg},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 40}}


def _chat_json(data) -> dict:
    return _chat_msg({"content": json.dumps(data)})


class StubLLM:
    """One HTTP server, three paths: /cloud (forge cloud backend),
    /local (forge local model -> tool.py), /hub (the hub brain, FIFO
    script). stream=true gets a 400 so the hub falls back to non-stream."""

    def __init__(self, port: int, dump_path: str | None = None):
        self.hub_script: list = []
        self.cloud_requests: list = []
        self.local_requests: list = []
        self.hub_requests: list = []
        self.dump = dump_path
        stub = self
        srv = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, obj, status=200):
                raw = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path.rstrip("/").endswith("/models"):
                    return self._send({"object": "list", "data": [
                        {"id": "stub-model", "object": "model"}]})
                self._send({"error": "not found"}, 404)

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                try:
                    body = json.loads(self.rfile.read(n) or b"{}")
                except Exception:
                    body = {}
                if body.get("stream"):
                    return self._send(
                        {"error": {"message": "streaming not supported"}}, 400)
                p = self.path
                if p.startswith("/cloud"):
                    stub.cloud_requests.append(body)
                    fmt = json.dumps(body.get("response_format") or {})
                    if '"options"' in fmt:      # TF10 feasibility check
                        # TF11: the handoff-probe need gets a hub_builtin-
                        # only assessment (verdict vocab per the schema)
                        if NEED2 in json.dumps(body.get("messages") or []):
                            return self._send(_chat_json(
                                ASSESS_REPLY_HANDOFF))
                        return self._send(_chat_json(ASSESS_REPLY))
                    if '"verdict"' in fmt:
                        return self._send(_chat_json(REVIEW_REPLY))
                    if '"feasible"' in fmt:
                        return self._send(_chat_json(PLAN_REPLY))
                    if '"tool_py"' in fmt:   # takeover: cloud writes tool.py
                        return self._send(_chat_json({"tool_py": TOOL_PY}))
                    return self._send(_chat_json({"ok": True}))
                if p.startswith("/local"):
                    stub.local_requests.append(body)
                    return self._send(_chat_msg({"content": TOOL_PY}))
                if p.startswith("/hub"):
                    stub.hub_requests.append(body)
                    if stub.dump:
                        try:
                            with open(stub.dump, "a") as f:
                                f.write(json.dumps(body) + "\n")
                        except Exception:
                            pass
                    if stub.hub_script:
                        return self._send(_chat_msg(stub.hub_script.pop(0)))
                    return self._send(_chat_msg({"content": "probed."}))
                self._send({"error": "not found"}, 404)

        self.srv = ThreadingHTTPServer(("127.0.0.1", port), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()

    def tool_outputs(self) -> str:
        """Every tool-result message the hub ever sent back to the stub."""
        out = []
        for reqb in self.hub_requests:
            for m in reqb.get("messages") or []:
                if m.get("role") == "tool":
                    out.append(str(m.get("content") or ""))
        return "\n".join(out)


def tool_call(cid: str, name: str, args: dict) -> dict:
    return {"tool_calls": [{"id": cid, "type": "function", "function": {
        "name": name, "arguments": json.dumps(args)}}]}


def free_scratch_ports(n: int) -> list:
    used = set()
    for _ in range(300):
        cands = random.sample(range(18100, 18900), n)
        socks = []
        try:
            for c in cands:
                s = socket.socket()
                s.bind(("127.0.0.1", c))
                socks.append(s)
            if not (set(cands) & used):
                used.update(cands)
                return cands
        except OSError:
            pass
        finally:
            for s in socks:
                s.close()
    raise RuntimeError("no free scratch ports")


def spawn(log_dir, name, cmd, env):
    fh = open(os.path.join(log_dir, name + ".log"), "wb")
    proc = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT,
                            env=env, cwd=str(REPO))
    proc._probe_fh = fh
    return proc


def wait_http(url, headers=None, timeout=90):
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        try:
            st, body, _ = req(url, "", None, headers=headers or {}, timeout=3)
        except Exception as exc:                    # not up yet: keep polling
            st, body = 0, str(exc)
        if st and st < 500:
            return st, body
        time.sleep(0.5)
    return 0, last


def hub_wait_pack(client_base, want_tools=1, timeout=90):
    """Wait until the hub poller has reconnected the forge pack."""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        st, rows, _ = req(client_base, "/api/mcp/status", HUB_KEY)
        row = next((r for r in (rows or []) if r.get("name") == "forge"),
                   None) if st == 200 else None
        last = row
        if row and row.get("state") == "ready" and int(
                row.get("tools") or 0) >= want_tools:
            return row
        time.sleep(0.5)
    return last


def run_integration(keep: bool) -> int:
    tmp = tempfile.mkdtemp(prefix="riko-probe-",
                           dir=os.environ.get("TMPDIR") or "/tmp")
    procs: list = []
    stub = None
    print(f"[info] scratch dir: {tmp}")
    try:
        stub_port, forge_port, runner_port, hub_port, chat_port = \
            free_scratch_ports(5)
        stub = StubLLM(stub_port, dump_path=os.path.join(tmp, "hub-stub.jsonl"))
        base_env = dict(os.environ)
        base_env["PYTHONUNBUFFERED"] = "1"
        base_env["TZ"] = "UTC"

        # first `uv run` in a fresh worktree syncs the venv; do it once,
        # up front, so the health polls below measure real startup time
        sync = subprocess.run(["uv", "sync"], cwd=str(REPO),
                              capture_output=True, text=True)
        step("uv sync of this checkout", sync.returncode == 0,
             (sync.stderr or sync.stdout)[-200:])

        # ── real runner daemon (subprocess sandbox; no docker needed) ──
        # Fresh checkout gotcha (TF3b probe finding): the driver's audit
        # hook refuses .pyc writes, so the FIRST driver call on a tree
        # without forge/** bytecode dies with "file writing is forbidden".
        # Pre-compile the bytecode the driver imports (forge/toolkit).
        comp = subprocess.run(["uv", "run", "python", "-m", "compileall",
                               "-q",
                               str(REPO / "forge" / "toolkit"),
                               str(REPO / "forge" / "__init__.py")],
                              capture_output=True, text=True, cwd=str(REPO))
        step("precompile forge bytecode (audit-vs-pyc)",
             comp.returncode == 0, (comp.stderr or "")[-160:])
        rproc = spawn(tmp, "runner",
                      ["uv", "run", "python", "-m", "forge.runner.daemon"],
                      {**base_env,
                       "RIKO_FORGE_RUNNER_PORT": str(runner_port),
                       "RIKO_FORGE_ALLOW_FAKE": "1"})
        procs.append(rproc)
        st, body = wait_http(f"http://127.0.0.1:{runner_port}/health")
        step("runner daemon health", st == 200, str(body))

        # ── real forge-api: REAL OpenAIBackend + LocalLLM pointed at stub ─
        fproc = spawn(tmp, "forge",
                      ["uv", "run", "python", "-m", "forge.app.main"],
                      {**base_env,
                       "RIKO_FORGE_KEY": FORGE_KEY,
                       "RIKO_FORGE_PORT": str(forge_port),
                       "RIKO_FORGE_DATA": os.path.join(tmp, "forge-data"),
                       "RIKO_FORGE_RUNNER_URL":
                           f"http://127.0.0.1:{runner_port}",
                       "RIKO_FORGE_ALLOW_FAKE": "1",
                       "RIKO_FORGE_LOCAL_LLM_URL":
                           f"http://127.0.0.1:{stub_port}/local",
                       "RIKO_FORGE_LOCAL_LLM_KEY": "loc" + "-alkey",
                       "RIKO_FORGE_LOCAL_LLM_MODEL": "stub-code",
                       # a sourced .env must not quietly swap in the fake
                       # backends here — this mode IS the real stack
                       "RIKO_FORGE_FAKE_BACKENDS": ""})
        procs.append(fproc)
        st, body = wait_http(f"http://127.0.0.1:{forge_port}/health")
        step("forge-api health", st == 200, str(body))
        fbase = f"http://127.0.0.1:{forge_port}"
        st, cfg, _ = req(fbase, "/config", FORGE_KEY, "PUT", {
            "backend": "openai",
            "openai": {"base_url": f"http://127.0.0.1:{stub_port}/cloud/v1",
                       "model": "stub-plan", "key": "clo" + "udkey",
                       "price_in": 0, "price_out": 0}})
        step("forge /config accepts the stub backend", st == 200,
             f"backend={cfg.get('config', cfg).get('backend')}" if st == 200
             else str(cfg))
        st, t, _ = req(fbase, "/config/test", FORGE_KEY, "POST", {})
        step("forge /config/test reaches the (stub) cloud for real",
             st == 200 and (t or {}).get("ok") is True, str(t))

        # ── real hub: python -m hub.server (uvicorn hub.server:app fails) ─
        hproc = spawn(tmp, "hub",
                      ["uv", "run", "python", "-m", "hub.server"],
                      {**base_env,
                       "RIKO_HUB_HOST": "127.0.0.1",
                       "RIKO_HUB_PORT": str(hub_port),
                       "RIKO_HUB_KEY": HUB_KEY,
                       "RIKO_HUB_DATA": os.path.join(tmp, "hub-data"),
                       # the webchat second listener defaults to 8005 —
                       # production range; keep the probe fully in 18xxx
                       "RIKO_CHAT_PORT": str(chat_port),
                       "RIKO_LLM_BASE_URL":
                           f"http://127.0.0.1:{stub_port}/hub/v1",
                       "RIKO_LLM_API_KEY": "hub" + "-stubkey",
                       "RIKO_LLM_MODEL": "stub-chat",
                       "RIKO_TTS_BASE_URL": "",
                       "RIKO_SEARXNG_URL": "",
                       "RIKO_HA_URL": "", "RIKO_OPS_URL": "",
                       "RIKO_FORGE_URL": fbase,
                       "RIKO_FORGE_KEY": FORGE_KEY})
        procs.append(hproc)
        cbase = f"http://127.0.0.1:{hub_port}"
        st, body = wait_http(cbase + "/api/settings",
                             headers={"authorization": f"Bearer {HUB_KEY}"})
        step("hub /api/settings up", st == 200, f"HTTP {st}")

        # ── 1. hub sees the forge ──────────────────────────────────────────
        st, s, _ = req(cbase, "/api/forge/status", HUB_KEY)
        step("hub sees forge configured+reachable",
             st == 200 and s.get("configured") and s.get("reachable"),
             f"cfg={s.get('configured')} reach={s.get('reachable')} "
             f"err={s.get('error')}")

        # ── 2. propose through the hub's own turn machinery (chat) ────────
        stub.hub_script = [
            tool_call("c1", "find_tools",
                      {"query": "qqqzzz measure pond oxygen level"}),
            tool_call("c2", "propose_tool",
                      {"need": NEED, "examples": ["echo probe"]}),
            {"content": "I asked the owner about the probe tool."}]
        st, chat, _ = req(cbase, "/api/chat", HUB_KEY, "POST",
                          {"text": "I keep needing to qqqzzz pond oxygen "
                                   "readings", "source": "probe",
                           "speak": False}, timeout=120)
        step("hub chat turn (find_tools -> propose_tool) completed",
             st == 200, f"HTTP {st} err={str(chat)[:160]}" if st != 200 else "")
        time.sleep(1.5)                         # let post-turn jobs drain
        st, props, _ = req(cbase, "/api/forge/proposals", HUB_KEY)
        mine = [p for p in (props or []) if isinstance(p, dict)
                and NEED in str(p.get("need") or "")]
        step("proposal exists via hub route (hub normalized rows)",
             st == 200 and len(mine) == 1
             and mine[0]["state"] in ("proposed", "assessing", "assessed")
             and isinstance(mine[0].get("tools"), list),
             str([p.get("state") for p in (props or [])]) if not mine
             else ("state=%s tools=%s" % (mine[0].get("state"),
                                          type(mine[0].get("tools")).__name__)))
        if not mine:
            return 1
        pid = mine[0]["id"]

        # ── 2b. TF10: wait for the feasibility check on the hub rows ──────
        assess, one = {}, {}
        deadline = time.time() + 150
        while time.time() < deadline:
            st, one, _ = req(cbase, f"/api/forge/proposals/{pid}", HUB_KEY)
            if st == 200 and one.get("state") in ("assessed",
                                                  "assess_failed"):
                assess = one.get("assessment") or {}
                break
            time.sleep(1.5)
        kinds = [o.get("kind") for o in (assess.get("options") or [])]
        step("feasibility check lands on the hub row (assessed + options)",
             (one or {}).get("state") == "assessed" and "forge_tool" in kinds
             and bool(assess.get("verdict")),
             f"state={(one or {}).get('state')} "
             f"verdict={assess.get('verdict')} kinds={kinds}")
        if (one or {}).get("state") != "assessed":
            return 1
        opt_id = next((o.get("id") for o in (assess.get("options") or [])
                       if o.get("kind") == "forge_tool"), "a")

        # ── 2c. TF10: the ONE queued note rides the next person chat turn
        # (hub poller queues it on its ~60 s pass; keep asking until it
        # shows, max 90 s, then fail) ──────────────────────────────────────
        noted_at = -1
        deadline = time.time() + 90
        n = 0
        while time.time() < deadline and noted_at < 0:
            n_before = len(stub.hub_requests)
            req(cbase, "/api/chat", HUB_KEY, "POST",
                # keyword-neutral: 'probe'/'echo' are the deployed tool's
                # manifest keywords — in the last 3 user messages they
                # OFFER the pack and the find_tools gate check lies
                {"text": f"anything new? {n}",
                 "source": "probe", "speak": False}, timeout=120)
            for i in range(n_before, len(stub.hub_requests)):
                sysm = [m.get("content") or ""
                        for m in (stub.hub_requests[i].get("messages") or [])
                        if m.get("role") == "system"]
                if any("Forge checked your proposal" in str(c) for c in sysm):
                    noted_at = i
                    break
            n += 1
            time.sleep(2.0)
        step("assessed note reaches the persona's next person turn (once)",
             noted_at >= 0,
             f"looked at {n} turns" if noted_at < 0 else "")
        # consumed once: the following person turn carries no note
        if noted_at >= 0:
            n_before = len(stub.hub_requests)
            req(cbase, "/api/chat", HUB_KEY, "POST",
                {"text": "and now?", "source": "probe", "speak": False},
                timeout=120)
            fresh = stub.hub_requests[n_before:]
            step("note is consumed once (no repeat on the next turn)",
                 not any("Forge checked your proposal" in str(m.get("content"))
                         for r in fresh
                         for m in (r.get("messages") or [])
                         if m.get("role") == "system"))

        # ── 3. approve THE OPTION on the hub route; real pipeline builds ──
        st, ap, _ = req(cbase, f"/api/forge/proposals/{pid}/approve",
                        HUB_KEY, "POST", {"option": opt_id})
        step("approve(selected option) over hub route starts a real build",
             st == 200, str(ap))
        bid = str((ap or {}).get("build_id") or "")
        state, b = "", {}
        deadline = time.time() + 300
        while time.time() < deadline:
            st, b, _ = req(cbase, f"/api/forge/builds/{bid}", HUB_KEY)
            state = str((b or {}).get("state") or "")
            if state in ("awaiting_owner", "failed", "cancelled"):
                break
            time.sleep(1.0)
        step("build reaches awaiting_owner (real plan/local/pytest/review)",
             state == "awaiting_owner",
             f"state={state} tests_ok={(b or {}).get('tests_ok')} "
             f"err={str((b or {}).get('error') or '')[:160]}")
        if state != "awaiting_owner":
            st, log, _ = req(cbase, f"/api/forge/builds/{bid}/log", HUB_KEY)
            for row in (log or {}).get("log", [])[-20:]:
                print("   log:", str(row.get("line"))[:200])
            return 1
        step("manifest declares the secret + review passed",
             (b.get("manifest") or {}).get("secrets") == ["PROBE_API_KEY"]
             and (b.get("review") or {}).get("verdict") == "pass",
             f"secrets={(b.get('manifest') or {}).get('secrets')} "
             f"verdict={(b.get('review') or {}).get('verdict')}")

        # ── 4. deploy BLOCKED by the secrets+settings gate (TF9/T 409) ────
        st, d, _ = req(cbase, f"/api/forge/builds/{bid}/deploy", HUB_KEY,
                       "POST", {})
        # TF11 contract: the combined gate answers `missing` (secrets)
        # AND `missing_set` (settings); the hub forwards both lists.
        step("deploy blocked pre-owner-input: 409 missing + missing_set",
             st == 409 and (d or {}).get("missing") == ["PROBE_API_KEY"]
             and (d or {}).get("missing_set") == ["PROBE_SETTING"],
             f"HTTP {st} {str(d)[:160]}")
        step("manifest v2 declares the setting + endpoints list",
             (b.get("manifest") or {}).get("settings") == ["PROBE_SETTING"]
             and isinstance((b.get("manifest") or {}).get("endpoints"), list),
             f"settings={(b.get('manifest') or {}).get('settings')}")

        # ── 5. owner input through the NEW hub routes ─────────────────────
        st, setb, _ = req(cbase, f"/api/forge/builds/{bid}/settings",
                          HUB_KEY, "PUT",
                          {"settings": {"PROBE_SETTING": "probe-val"}})
        step("hub build-settings route: 200 with VISIBLE value",
             st == 200 and json.dumps(setb or {}).find("probe-val") >= 0,
             f"HTTP {st} {str(setb)[:160]}")
        st, sec, _ = req(cbase, f"/api/forge/builds/{bid}/secrets", HUB_KEY,
                         "PUT", {"secrets": {"PROBE_API_KEY": SECRET}})
        body_txt = json.dumps(sec or {})
        step("hub secrets route: 200, re-masked, no plaintext back",
             st == 200 and sec.get("ok")
             and sec.get("secrets") == {"PROBE_API_KEY": {"set": True}}
             and SECRET not in body_txt, f"HTTP {st} {body_txt[:160]}")

        # ── 6. deploy + hub pack reconnect ────────────────────────────────
        st, d, _ = req(cbase, f"/api/forge/builds/{bid}/deploy", HUB_KEY,
                       "POST", {})
        step("deploy after secret: 200",
             st == 200 and (d or {}).get("name") == "probe_secret_echo",
             f"HTTP {st} {str(d)[:160]}")
        row = hub_wait_pack(cbase)
        step("hub poller reconnected the forge pack after deploy",
             bool(row) and row.get("state") == "ready"
             and int(row.get("tools") or 0) >= 1, str(row))
        st, tools, _ = req(cbase, "/api/tools", HUB_KEY)
        crow = next((t for t in (tools or {}).get("tools", [])
                     if t.get("name") == "mcp_forge__probe_secret_echo"),
                    {}) if st == 200 else {}
        step("mcp_forge__probe_secret_echo listed with permission ask",
             crow.get("permission") == "ask", str(crow)[:200])

        # ── 7. prompt gating: NOT always-set, IS keyword-offered ──────────
        def forge_pack(payload):
            rows = ((payload or {}).get("mcp_gating") or {}).get("packs") or []
            return [p for p in rows if "forge" in str(p)]

        st, bd, _ = req(cbase, "/api/prompt/breakdown?text=hello", HUB_KEY)
        hello_packs = forge_pack(bd)
        st2, bd_always, _ = req(cbase, "/api/prompt/breakdown", HUB_KEY)
        always_txt = json.dumps(bd_always or {})
        st3, bd_kw, _ = req(cbase, "/api/prompt/breakdown"
                            "?text=probe%20the%20echo", HUB_KEY)
        kw_packs = forge_pack(bd_kw)

        def offered(rows):
            for p in rows:
                if isinstance(p, dict):
                    return bool(p.get("offered"))
                if isinstance(p, str) and "=" in p:
                    return p.split("=", 1)[1].lower() in ("1", "true", "offered")
                if isinstance(p, str):
                    return "forge" in p and "gated" not in p
            return False
        step("forge tool NOT in the always-set / 'hello' breakdown",
             st == 200 and not offered(hello_packs)
             and st2 == 200 and "mcp_forge__" not in always_txt,
             f"hello={st} always={st2} hello_packs={hello_packs}")
        step("forge pack IS offered for a keyword breakdown ('probe echo')",
             st3 == 200 and offered(kw_packs),
             f"HTTP {st3} kw_packs={kw_packs}")

        # ── 8. find_tools returns it; a chat call hits the runner ─────────
        # NOTE: find_tools ranks the tools the gate GATED OUT this turn
        # (hub/tools/registry.py) — so neither THIS turn's text nor the
        # last 3 messages may carry the keywords (the gate reads them);
        # the QUERY does the matching.
        stub.hub_script = [
            tool_call("c3", "find_tools", {"query": "probe echo"}),
            # a found tool is callable for the rest of THIS turn
            tool_call("c3b", "mcp_forge__probe_secret_echo",
                      {"text": "probe-early-7d1"}),
            {"content": "found it and used it"}]
        st, chat, _ = req(cbase, "/api/chat", HUB_KEY, "POST",
                          {"text": "which of your tools could help me here?",
                           "source": "probe", "speak": False}, timeout=120)
        step("find_tools chat turn ran", st == 200, f"HTTP {st}")
        time.sleep(1.5)
        outs = stub.tool_outputs()

        def hub_tail(n=4):
            bits = []
            for rq in stub.hub_requests[-n:]:
                for m in rq.get("messages") or []:
                    if m.get("role") == "tool" or m.get("tool_calls"):
                        bits.append(f"{m.get('role')}:"
                                    f"{str(m.get('content'))[:160]}")
            return " | ".join(bits[-6:])
        step("find_tools result lists mcp_forge__probe_secret_echo",
             "mcp_forge__probe_secret_echo" in outs,
             hub_tail() if "mcp_forge__probe_secret_echo" not in outs else "")
        step("a find_tools-found tool is callable in the same turn",
             "echo: probe-early-7d1 [key]" in outs,
             hub_tail() if "echo: probe-early-7d1 [key]" not in outs else "")

        stub.hub_script = [
            tool_call("c4", "mcp_forge__probe_secret_echo",
                      {"text": "probe-ping-9f3"}),
            {"content": "it echoed"}]
        st, chat, _ = req(cbase, "/api/chat", HUB_KEY, "POST",
                          {"text": "make the probe tool echo probe-ping-9f3",
                           "source": "probe", "speak": False}, timeout=120)
        step("mcp_forge call turn ran (permission ask -> auto, no client)",
             st == 200, f"HTTP {st}")
        time.sleep(1.5)
        outs = stub.tool_outputs()
        step("runner result came back through the hub MCP manager WITH the "
             "secret marker",
             "echo: probe-ping-9f3 [key]" in outs,
             hub_tail() if "echo: probe-ping-9f3 [key]" not in outs else "")
        st, tl, _ = req(cbase, "/api/tools/log", HUB_KEY)
        rows_log = (tl or {}).get("entries") or (tl or {}).get("log") \
            or (tl if isinstance(tl, list) else [])
        hit = any("probe_secret_echo" in json.dumps(r) for r in rows_log)
        step("hub tool log shows the forge call", hit, f"HTTP {st}")

        # ── 9. live row shows set-flag only; clear works end to end ───────
        st, ft, _ = req(cbase, "/api/forge/tools", HUB_KEY)
        frow = next((r for r in (ft or []) if isinstance(r, dict)
                     and r.get("name") == "probe_secret_echo"),
                    {}) if st == 200 else {}
        step("live forge row: secrets {PROBE_API_KEY:{set:true}}, settings "
             "VISIBLE, flat name",
             frow.get("secrets") == {"PROBE_API_KEY": {"set": True}}
             and (frow.get("settings") or {}).get("PROBE_SETTING")
             == "probe-val"
             and SECRET not in json.dumps(ft or []),
             f"{st} {json.dumps(frow)[:180]}")
        st, cl, _ = req(cbase, "/api/forge/tools/probe_secret_echo", HUB_KEY,
                        "PUT", {"secrets": {"PROBE_API_KEY": None}})
        st2, ft2, _ = req(cbase, "/api/forge/tools", HUB_KEY)
        frow2 = next((r for r in (ft2 or []) if isinstance(r, dict)
                      and r.get("name") == "probe_secret_echo"),
                     {}) if st2 == 200 else {}
        step("clear via PUT tools (null) -> set:false",
             st == 200 and frow2.get("secrets")
             == {"PROBE_API_KEY": {"set": False}},
             f"{st} {json.dumps(frow2)[:180]}")

        # ── 10. TF11: hub_builtin option -> HANDOFF (no build, no cost) ──
        # The proposal is submitted straight to the forge (the hub has no
        # POST /api/forge/proposals route — chat's propose_tool is its own
        # path); everything the OWNER does on this leg goes via hub routes.
        st, hp, _ = req(fbase, "/proposals", FORGE_KEY, "POST", {
            "need": NEED2, "examples": ["use the hub echo"],
            "persona": "probe", "existing_tool_names": []})
        step("handoff proposal accepted (201, state proposed)",
             st == 201 and (hp or {}).get("state") == "proposed",
             f"HTTP {st} {str(hp)[:160]}")
        hpid = str((hp or {}).get("id") or "")
        hrow = {}
        deadline = time.time() + 120
        while time.time() < deadline:
            st, hrow, _ = req(cbase, f"/api/forge/proposals/{hpid}", HUB_KEY)
            if st == 200 and (hrow or {}).get("state") in ("assessed",
                                                           "assess_failed"):
                break
            time.sleep(1.5)
        ho = (hrow or {}).get("assessment") or {}
        step("handoff proposal assessed on the hub row (hub_builtin only)",
             (hrow or {}).get("state") == "assessed"
             and [oo.get("kind") for oo in ho.get("options") or []
                  if isinstance(oo, dict)]
             == ["hub_builtin"],
             f"state={(hrow or {}).get('state')} "
             f"kinds={[oo.get('kind') for oo in ho.get('options') or []
                       if isinstance(oo, dict)]}")
        hopt = next((oo.get("id") for oo in (ho.get("options") or [])
                     if isinstance(oo, dict)
                     and oo.get("kind") == "hub_builtin"), "a")
        st, hap, _ = req(cbase, f"/api/forge/proposals/{hpid}/approve",
                         HUB_KEY, "POST", {"option": hopt})
        step("approve(hub_builtin option) over hub route -> handoff, "
             "no build_id",
             st == 200 and (hap or {}).get("state") == "handoff"
             and not (hap or {}).get("build_id"),
             f"HTTP {st} {str(hap)[:160]}")
        st, hrow2, _ = req(cbase, f"/api/forge/proposals/{hpid}", HUB_KEY)
        step("handoff state lands on the hub proposal row",
             st == 200 and (hrow2 or {}).get("state") == "handoff",
             f"HTTP {st} state={(hrow2 or {}).get('state')}")
        return 0 if not FAILS else 1
    finally:
        for p in procs:
            try:
                p.terminate()
                p.wait(timeout=10)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
            try:
                p._probe_fh.close()
            except Exception:
                pass
        if stub:
            stub.stop()
        if keep:
            print(f"[info] logs kept in {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--integration", action="store_true",
                    help="orchestrate real runner+forge+hub on scratch ports "
                         "(TF3b); TF1 direct-forge mode otherwise")
    ap.add_argument("--keep-logs", action="store_true")
    ap.add_argument("--base", default=os.environ.get(
        "FORGE_BASE", "http://127.0.0.1:18006"))
    ap.add_argument("--key", default=os.environ.get("RIKO_FORGE_KEY", ""))
    args = ap.parse_args()
    if args.integration:
        rc = run_integration(args.keep_logs)
        print("\n" + ("ALL PASS" if not FAILS else f"FAILED: {FAILS}"))
        return rc
    # ── TF1 direct-forge mode ──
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

    # TF10: the feasibility check runs BEFORE approval; approve picks an
    # option from the assessment (the first forge_tool kind)
    one, deadline = {}, time.time() + 150
    while time.time() < deadline:
        st, one, _ = req(base, f"/proposals/{pid}", key)
        if st == 200 and one and one.get("state") in ("assessed",
                                                      "assess_failed"):
            break
        time.sleep(1.5)
    one = one or {}
    assess = one.get("assessment") or {}
    opt_id = next((o.get("id") for o in (assess.get("options") or [])
                   if o.get("kind") == "forge_tool"), "a")
    step("feasibility check done before approve (assessed + options)",
         one.get("state") == "assessed",
         f"state={one.get('state')} verdict={assess.get('verdict')}")
    st, a, _ = req(base, f"/proposals/{pid}/approve", key, "POST",
                   {"option": opt_id})
    step("approve(option)", st == 200, str(a))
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
    step("mcp tools/list has the deployed tool",
         "weather_report" in names, str(names))
    if "weather_report" in names:
        r = m.rpc("tools/call", {"name": "weather_report",
                                 "arguments": {"query": "probe-ping"}})
        txt = (r.get("content") or [{}])[0].get("text", "")
        step("mcp tools/call answers (fake runner lane)",
             (not r.get("isError")) and txt.startswith("weather_report: ok"),
             txt[:80])

    print("\n" + ("ALL PASS" if not FAILS else f"FAILED: {FAILS}"))
    return 0 if not FAILS else 1



if __name__ == "__main__":
    sys.exit(main())
