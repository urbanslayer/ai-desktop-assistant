#!/usr/bin/env python3
"""Fake riko-forge for hub tests — ALIGNED WITH THE REAL TF1 FORGE
(forge/app/main.py) after the TF3b cross-system probe, plus the TF9
contract (docs/TOOL_FORGE.md "Rounds TF9 + TF10": feasibility check,
manifest v2 endpoints + settings, write badges, ssh host keys):

  * GET /proposals   -> {"proposals":[{id, state, created, body:{…},
                      build_id, assessment?}]}   (rows nest the text under
                      `body`; NO build_state — builds are a separate
                      resource; `assessment` rides the row)
  * proposal states  -> proposed → assessing → assessed → approved → live
                      | rejected | assess_failed | handoff | failed
                      (assessing/assessed/handoff/failed: TF9)
  * POST /proposals  -> takes existing_tool_names; 201 {id, state:
                      "proposed"}; queues one assess job — the fake assesses
                      INSTANTLY into `assessed` with a scripted assessment
                      (hooks below can pin it to assessing/assess_failed)
  * POST /proposals/{id}/assess   -> retry from assess_failed (counts
                      assessments_today vs caps.assessments_per_day → 429)
  * POST /proposals/{id}/approve {option:"a", need?} -> 409 unless the
                      proposal is `assessed`; a `forge_tool` option starts
                      the build (approved + build_id, the fake lands it in
                      awaiting_owner); a `hub_builtin`/`manual` option sets
                      `handoff` (no build, keeps the assessment as brief)
  * build states     -> approved → planning/implementing/testing/reviewing
                      → awaiting_owner → live | failed | cancelled
                      (the fake skips straight to awaiting_owner; a failed
                      build sets its proposal's state to `failed` too)
  * GET /tools       -> {"tools":[{manifest:{…endpoints, settings…},
                      version, enabled, calls, last_error,
                      secrets:{NAME:{set}}, settings:{NAME: value|null}}],
                      tools_version}
  * PUT /tools/{n}   -> {ok, enabled}; {enabled}, plaintext {secrets:{…}}
                      and {settings:{NAME: value|null}} (values VISIBLE;
                      names validated against the manifest's declarations)
  * PUT /builds/{b}/secrets   -> FLAT body {NAME: value|null}; 400 for a
                      name the build's manifest does not declare
  * PUT /builds/{b}/settings  -> same FLAT shape for the manifest's
                      settings (plain, visible values)
  * deploy           -> 409 {error:"secrets/settings not set", missing:[…]}
                      while a declared secret or setting is unset; 409 on
                      the wrong state; 200 {ok, name, version,
                      tools_version}; build→live, proposal→live
  * GET /builds/{b}/log -> {build_id, log:[{ts, line}]}
  * GET /builds/{b}/files -> {manifest, tool_py, test_tool_py, endpoints,
                      ssh_host_keys:{ep_id: fingerprint}} (TF9)
  * DELETE /tools/{n} -> {ok, retired: true}
  * config           -> backend ids "openai" | "claude-code"; caps keys =
                      the real DEFAULT_CAPS (+ assessments_per_day per the
                      TF9 contract); PUT /config answers {"config": …}
                      (GET answers the bare masked view)
  * GET /status      -> gains assessments_today (TF9)
  * cancel           -> {ok, cancel_requested} while the build is active
Only the /__test/* hooks are outside the contract (they are NOT contract).

Runs as: python scripts/fake_forge.py --http PORT --key KEY
Serves the admin API over plain HTTP plus ONE real streamable-HTTP MCP
endpoint at /mcp (mcp SDK; tools/list = enabled live tools with
annotations.read_only_hint = (risk == "read"), tools/call -> canned output),
so the hub's real MCP client connects for real.

Test hooks live under /__test/* (they are NOT part of the contract):
  POST /__test/state {tools_version?, live?, version_bump?, proposals?,
                      build?, build_tool?, fail?, posts_reset?, config?,
                      assessments_today?, reset?}
     - "live": list of tool names from the pool to mark live
     - "version_bump": true -> tools_version += 1
     - "proposals"/"build": raw state patches by id (drive forge_update);
       a build patch to state "failed" also fails its proposal (TF9)
     - "build_tool": name from the pool the next approve builds (default
       weather_report; "api_pinger" declares secrets ["API_KEY"];
       "mail_watcher" declares settings + an imap endpoint; "ssh_backup"
       a WRITE ssh endpoint with a pinned host key)
     - "assess_result": "" (auto-assess -> assessed) | "pending" (new
       proposals stay `assessing`) | "fail" (-> assess_failed)
     - "fail": "" | "slow" | "redirect" | "text" | "big" | "429"
  GET  /__test/stats -> {proposal_posts, last_post, request_count, seen}

All state is in-memory; nothing persists. Ports come from the caller
(scratch range only — never the owner's live ports).
"""
from __future__ import annotations

import argparse
import copy
import hmac
import re
import time
from contextlib import AsyncExitStack, asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer
except ImportError:
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]
from mcp.types import ToolAnnotations

RO = ToolAnnotations(read_only_hint=True, open_world_hint=False)
RW = ToolAnnotations(read_only_hint=False)

# ── the tool pool the fake can mark "live" (contract manifest caps) ──────
LONG_DESC = "Reports the requested status field. " + "x" * 119
# 155 chars — fits the 160-char cap at max size.


def _max_schema() -> dict:
    props = {f"field_{i}": {"type": "string",
                            "description": "optional filter " + "x" * 30}
             for i in range(6)}
    # 578 chars when compact-serialised — fits the 600-char cap at max size.
    return {"type": "object", "properties": props}


TOOL_POOL: dict[str, dict] = {}
for _i in range(20):
    TOOL_POOL[f"max_tool_{_i:02d}"] = {
        "description": LONG_DESC, "risk": "read",
        "keywords": [f"zzz_keyword_{_i:02d}"],
        "max_output_chars": 2000, "schema": _max_schema(), "secrets": []}
TOOL_POOL["weather_report"] = {
    "description": "Weather for a place the owner mentioned.",
    "risk": "read", "keywords": ["weather", "rain", "forecast"],
    "max_output_chars": 2000, "secrets": [],
    "schema": {"type": "object", "properties": {
        "place": {"type": "string", "description": "city name"}}}}
TOOL_POOL["actuator_push"] = {
    "description": "Pushes the valve actuator to a position.",
    "risk": "act", "keywords": ["valve", "actuator"],
    "max_output_chars": 2000, "secrets": [],
    "schema": {"type": "object", "properties": {
        "position": {"type": "number", "description": "0..100"}}}}
TOOL_POOL["api_pinger"] = {   # declares a secret: deploy gates on it
    "description": "Pings the owner's API endpoint with a stored key.",
    "risk": "read", "keywords": ["api", "pinger"],
    "max_output_chars": 2000, "secrets": ["API_KEY"],
    "schema": {"type": "object", "properties": {
        "target": {"type": "string", "description": "endpoint label"}}}}
TOOL_POOL["broken_tool"] = {  # violates the hub-side revalidation
    "description": "D" + "o" * 200 + "es.", "risk": "read",
    "keywords": ["broken"], "max_output_chars": 2000, "secrets": [],
    "schema": {"type": "object", "properties": {}}}
# TF9 manifest v2: endpoints + settings (docs/TOOL_FORGE.md "Endpoints")
TOOL_POOL["mail_watcher"] = {
    "description": "Watches the owner's mailbox and reports new mail.",
    "risk": "read", "keywords": ["mail", "mailbox", "inbox"],
    "max_output_chars": 2000, "secrets": ["MAIL_USER", "MAIL_PASS"],
    "settings": ["MAIL_HOST"],
    "endpoints": [{"id": "bridge", "proto": "imap", "host": "$MAIL_HOST",
                   "port": 993, "access": "read", "tls": "insecure-lan",
                   "note": "Proton Bridge on the LAN"}],
    "schema": {"type": "object", "properties": {
        "since": {"type": "string", "description": "ISO date"}}}}
TOOL_POOL["ssh_backup"] = {   # WRITE endpoint -> the page's write badge
    "description": "Runs the pinned backup command on the owner's NAS.",
    "risk": "act", "keywords": ["backup", "nas"],
    "max_output_chars": 2000, "secrets": ["SSH_PASS"],
    "settings": ["SSH_HOST"],
    "endpoints": [{"id": "nas", "proto": "ssh", "host": "$SSH_HOST",
                   "port": 22, "access": "write",
                   "commands": ["restic backup"]}],
    "schema": {"type": "object", "properties": {
        "path": {"type": "string", "description": "backup path"}}}}

# SSH host keys the fake "pinned at deploy" (TF9 review-card fingerprints)
SSH_HOST_KEYS = {"nas": "SHA256:fakefakefakefakefakefakefakefakefakefakefak"}

# ── in-memory state ───────────────────────────────────────────────────────
# caps keys/defaults = the REAL forge/app/config.py DEFAULT_CAPS;
# assessments_per_day is the TF9 addition (contract default 10).
DEFAULT_CONFIG = {"backend": "openai",
                  "claude_code": {"model": "", "token": ""},
                  "openai": {"base_url": "https://api.example.com/v1",
                             "model": "gpt-5-mini", "price_in": 0.25,
                             "price_out": 2.0, "key": ""},
                  "caps": {"open_proposals": 2, "builds_per_day": 3,
                           "per_build_usd": 2.0, "month_usd": 20.0,
                           "build_timeout_min": 20, "max_tools": 20,
                           "max_calls_unknown_price": 40,
                           "assessments_per_day": 10}}

STATE: dict = {
    "backend": "openai", "backend_ready": True, "local_llm_ready": False,
    "tools_version": 0, "live": [], "retired": [],
    "builds_today": 0, "assessments_today": 0, "spend_month_usd": 0.0,
    "config": copy.deepcopy(DEFAULT_CONFIG),
    "proposals": {}, "builds": {}, "seq": 0,
    "tool_secrets": {},   # tool -> {NAME: value}   (plaintext, forge-side)
    "tool_settings": {},  # tool -> {NAME: value}   (VISIBLE, forge-side)
    "tool_version": {},   # tool -> deployed version int
    "build_tool": "weather_report",
    "assess_result": "",  # "" auto-assessed | pending | fail
    "fail": "",   # "" | slow | redirect | text | big | 429
    "requests": 0,
}
STATS = {"proposal_posts": 0, "last_post": None, "request_count": 0,
         "seen": []}   # every forged request path (test audit)


# TF11: the real forge 400s malformed ids on EVERY proposal/build route
# (ID_PATH); bad tool names fall through to 404 there. Same rule here.
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _bad_id(*ids):
    for v in ids:
        if not ID_RE.fullmatch(str(v or "")):
            return JSONResponse({"error": "bad id"}, status_code=400)
    return None


def _manifest(name: str) -> dict:
    t = TOOL_POOL[name]
    return {"name": name, "version": 1, "description": t["description"],
            "risk": t["risk"], "keywords": list(t["keywords"]),
            "hosts": [], "secrets": list(t.get("secrets") or []),
            "settings": list(t.get("settings") or []),
            "endpoints": copy.deepcopy(t.get("endpoints") or []),
            "timeout_s": 10, "max_output_chars": t["max_output_chars"],
            "parameters": copy.deepcopy(t["schema"]),
            "input_schema": copy.deepcopy(t["schema"])}


def _secrets_map(name: str, declared: list) -> dict:
    stored = STATE["tool_secrets"].get(name) or {}
    return {s: {"set": bool(stored.get(s))} for s in declared}


def _settings_map(name: str, declared: list) -> dict:
    stored = STATE["tool_settings"].get(name) or {}
    # settings are plain VISIBLE owner values (TF9): values, not {set:}.
    # TF11 shape match with the real forge: never-set -> "" (the real
    # tool_settings default), explicitly cleared -> None (a stored null).
    return {s: stored.get(s, "") for s in declared}


def _assessment(need: str) -> dict:
    """The scripted assess answer (contract schema, size-capped). Three
    options: a forge_tool (a), a hub_builtin (b) and a manual (c) — the
    fake always answers the same shape so hub tests are deterministic."""
    return {"verdict": "feasible_with_changes",
            "summary": ("An IMAP watcher fits with changes: the bridge "
                        "must be reachable on the LAN."),
            "options": [
                {"id": "a", "kind": "forge_tool",
                 "title": "Build a mail watcher tool",
                 "summary": ("An IMAP tool that lists unseen mail each "
                             "time it is called."),
                 "endpoints": [
                     {"id": "bridge", "proto": "imap", "host": "$MAIL_HOST",
                      "port": 993, "access": "read",
                      "tls": "insecure-lan",
                      "note": "Proton Bridge on the LAN"}],
                 # TF11: the real sanitizer stores settings as [{name}]
                 "settings": [{"name": "MAIL_HOST"}],
                 "secrets": ["MAIL_USER", "MAIL_PASS"],
                 "owner_setup": "Expose Proton Bridge on the LAN and "
                                "note its address.",
                 "risk": "read", "est_cost_usd": 0.05},
                {"id": "b", "kind": "hub_builtin",
                 "title": "Hub built-in mail check",
                 "summary": "The hub checks mail itself on a timer.",
                 "endpoints": [], "settings": [], "secrets": [],
                 "owner_setup": "", "risk": "read", "est_cost_usd": 0.0},
                {"id": "c", "kind": "manual",
                 "title": "Check the mailbox by hand",
                 "summary": "No build: the owner reads mail directly.",
                 "endpoints": [], "settings": [], "secrets": [],
                 "owner_setup": "", "risk": "read", "est_cost_usd": 0.0}],
            "questions": ["Which mailbox folder should she watch?"]}


def _run_assess(pid: str) -> None:
    """Apply the scripted assess outcome (the real forge's step 0.5)."""
    p = STATE["proposals"][pid]
    # TF11: the real worker spends the cap HERE — an over-cap assessment
    # never counts, it fails the proposal with "daily assessment cap ..."
    cap = int(STATE["config"]["caps"].get("assessments_per_day") or 0)
    if STATE["assessments_today"] >= cap:
        p["state"] = "assess_failed"
        p["error"] = (f"daily assessment cap reached "
                      f"({cap} per day)")
        return
    STATE["assessments_today"] += 1
    outcome = str(STATE.get("assess_result") or "")
    if outcome == "pending":
        p["state"] = "assessing"
        return
    if outcome == "fail":
        p["state"] = "assess_failed"
        p["error"] = "cloud backend test failure"
        return
    p["state"] = "assessed"
    p["assessment"] = _assessment(p["body"]["need"])
    p["error"] = None          # real store row keeps the null column


# ── the MCP endpoint (real streamable-HTTP, mcp SDK) ─────────────────────
SERVER = MCPServer("riko-forge-fake")


def _sync_mcp_tools() -> None:
    mgr = getattr(SERVER, "tool_manager", None) or SERVER._tool_manager
    have = {str(getattr(t, "name", t)) for t in mgr.list_tools()}
    want = {n: _manifest(n) for n in STATE["live"]
            if n not in STATE["retired"]}
    for n in sorted(have - set(want)):
        try:
            mgr.remove_tool(n)
        except Exception:
            pass
    for n, m in sorted(want.items()):
        if n in have:
            continue

        def _mk(bound_name: str):
            async def _call(query: str = "") -> str:
                return f"{bound_name}: ok " + ("payload " * 400)
            _call.__name__ = f"tool_{bound_name}"
            return _call

        SERVER.add_tool(_mk(n), name=n, description=m["description"],
                        annotations=RO if m["risk"] == "read" else RW)


def build_app(key: str) -> FastAPI:
    mcp_asgi = SERVER.streamable_http_app(
        streamable_http_path="/mcp", json_response=True, stateless_http=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            await stack.enter_async_context(
                mcp_asgi.router.lifespan_context(mcp_asgi))
            yield

    app = FastAPI(lifespan=lifespan)
    app.router.routes.extend(mcp_asgi.router.routes)

    @app.middleware("http")
    async def bearer(request: Request, call_next):
        STATS["request_count"] += 1
        if len(STATS["seen"]) < 500:
            STATS["seen"].append(request.url.path)
        if request.url.path != "/health":
            got = request.headers.get("authorization", "")
            if not hmac.compare_digest(got, f"Bearer {key}"):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
        f = STATE["fail"]
        if f and request.url.path.startswith(("/status", "/proposals",
                                              "/tools", "/config", "/builds")):
            if f == "slow":
                time.sleep(2.5)
            elif f == "redirect":
                return RedirectResponse("/elsewhere", status_code=302)
            elif f == "text":
                return Response("not json", media_type="text/plain")
            elif f == "big":
                return JSONResponse({"blob": "x" * 2_200_000})
        return await call_next(request)

    @app.get("/health")
    async def health():
        return {"ok": True, "version": "fake-riko-forge"}

    @app.get("/status")
    async def status():
        _sync_mcp_tools()
        return {"backend": STATE["backend"],
                "backend_ready": STATE["backend_ready"],
                "local_llm_ready": STATE["local_llm_ready"],
                "tools_version": STATE["tools_version"],
                "live_tools": len([n for n in STATE["live"]
                                   if n not in STATE["retired"]]),
                # the real forge counts open proposals (pre-terminal,
                # pre-approval): proposed/assessing/assessed/assess_failed
                "open_proposals": sum(
                    1 for p in STATE["proposals"].values()
                    if p["state"] in ("proposed", "assessing", "assessed",
                                      "assess_failed")),
                "builds_today": STATE["builds_today"],
                "assessments_today": STATE["assessments_today"],
                "spend_month_usd": STATE["spend_month_usd"],
                "caps": dict(STATE["config"]["caps"]),
                "queue": {"waiting": 0, "running": 0}}

    def _cfg_view():
        c = STATE["config"]
        return {"backend": c["backend"],
                "claude_code": {"model": c["claude_code"]["model"],
                                "token": {"set": bool(c["claude_code"]["token"])}},
                "openai": {"base_url": c["openai"]["base_url"],
                           "model": c["openai"]["model"],
                           "price_in": c["openai"]["price_in"],
                           "price_out": c["openai"]["price_out"],
                           "key": {"set": bool(c["openai"]["key"])}},
                "caps": dict(c["caps"])}

    @app.get("/config")
    async def get_config():
        return _cfg_view()          # real forge: BARE masked view

    @app.put("/config")
    async def put_config(request: Request):
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be an object"},
                                status_code=422)
        c = STATE["config"]
        if "backend" in body:
            if body["backend"] not in ("claude-code", "openai"):
                return JSONResponse(
                    {"error": 'backend must be "claude-code" or "openai"'},
                    status_code=400)
            c["backend"] = body["backend"]
        for sec in ("claude_code", "openai"):
            patch_ = body.get(sec)
            if not isinstance(patch_, dict):
                continue
            for k, v in patch_.items():
                if k in ("token", "key"):   # write-only secret
                    if v is None:
                        c[sec][k] = ""      # null = clear
                    elif str(v or "") != "":
                        c[sec][k] = str(v)  # blank/absent = unchanged
                elif v is not None and str(v) != "":
                    c[sec][k] = v if isinstance(v, (int, float)) else str(v)
        if isinstance(body.get("caps"), dict):
            for k, v in body["caps"].items():
                if k not in c["caps"]:
                    return JSONResponse({"error": f"unknown cap {k!r}"},
                                        status_code=400)
                if v is not None:
                    c["caps"][k] = v
        return {"config": _cfg_view()}      # real forge: WRAPPED answer

    @app.post("/config/test")
    async def config_test(request: Request):
        return {"ok": True, "latency_ms": 42, "error": None}

    @app.post("/proposals")
    async def new_proposal(request: Request):
        body = await request.json()
        STATS["proposal_posts"] += 1
        STATS["last_post"] = body
        if STATE["fail"] == "429":
            return JSONResponse({"error": "at most 2 open proposals right "
                                          "now"}, status_code=429)
        need = str((body or {}).get("need") or "").strip()
        if not need:
            return JSONResponse({"error": "need is required"},
                                status_code=400)
        STATE["seq"] += 1
        pid = f"p{STATE['seq']:06d}"       # real id shape: p000001
        STATE["proposals"][pid] = {
            "id": pid, "state": "proposed", "created": time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "body": {"need": need,
                     "examples": list((body or {}).get("examples") or []),
                     "persona": str((body or {}).get("persona") or ""),
                     "existing_tool_names": list(
                         (body or {}).get("existing_tool_names") or [])},
            "build_id": None,
            # TF11: the real store row always carries these columns
            "assessment": None, "error": None, "option": None}
        # TF9 step 0.5: the assess job is queued ahead of builds; the fake
        # runs it instantly (the hook decides assessed / assessing / failed)
        _run_assess(pid)
        # TF11: the real forge queues the assess worker and answers the
        # PRE-worker state; the row reaches assessed/assess_failed later
        return JSONResponse({"id": pid, "state": "proposed"},
                            status_code=201)

    @app.get("/proposals")
    async def list_proposals(state: str = ""):
        rows = [copy.deepcopy(p) for p in STATE["proposals"].values()]
        if state:
            rows = [p for p in rows if p["state"] == state]
        rows.sort(key=lambda p: p["id"])
        # real shape: WRAPPED, rows carry no build_state
        return {"proposals": rows}

    @app.get("/proposals/{pid}")
    async def get_proposal(pid: str):
        _i = _bad_id(pid)
        if _i:
            return _i
        p = STATE["proposals"].get(pid)
        return p or JSONResponse({"error": "no such proposal"},
                                 status_code=404)

    @app.post("/proposals/{pid}/assess")
    async def assess(pid: str):
        _i = _bad_id(pid)
        if _i:
            return _i
        p = STATE["proposals"].get(pid)
        if not p:
            return JSONResponse({"error": "no such proposal"},
                                status_code=404)
        if p["state"] != "assess_failed":
            return JSONResponse({"error": "only an assess_failed proposal "
                                          "can be re-assessed"},
                                status_code=409)
        # TF11: the real route only checks the state, queues the worker
        # and answers 202 {state:<pre>, assess:"queued"}; the per-day cap
        # is spent in the worker — an over-cap retry lands assess_failed
        # with "daily assessment cap" in the row's error (202 either way).
        before = p["state"]
        _run_assess(pid)
        return JSONResponse({"id": pid, "state": before, "assess": "queued"},
                            status_code=202)

    @app.post("/proposals/{pid}/approve")
    async def approve(pid: str, request: Request):
        _i = _bad_id(pid)
        if _i:
            return _i
        p = STATE["proposals"].get(pid)
        # TF9: the owner approves by PICKING an option, and only after the
        # feasibility check answered (409 unless assessed)
        if not p or p["state"] != "assessed":
            return JSONResponse({"error": "not an assessed proposal"},
                                status_code=409)
        body = {}
        raw = await request.body()
        if raw:
            try:
                body = await request.json() or {}
            except Exception:
                body = {}
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be an object"},
                                status_code=400)
        note = body.get("need")
        opt_id = str(body.get("option") or "")
        options = ((p.get("assessment") or {}).get("options") or [])
        opt = next((o for o in options
                    if str(o.get("id") or "") == opt_id), None)
        if not opt:
            return JSONResponse({"error": f"unknown option {opt_id!r}"},
                                status_code=400)
        if note:
            p["body"]["need"] = str(note)
        p["option"] = opt_id      # real store: the picked option id
        if str(opt.get("kind") or "") != "forge_tool":
            # hub_builtin / manual: hand the brief to the developer, no
            # build and no cost (owner decision 8)
            p["state"] = "handoff"
            return {"id": pid, "state": "handoff", "option": opt}
        STATE["seq"] += 1
        bid = f"b{STATE['seq']:06d}"
        tool = str(STATE.get("build_tool") or "weather_report")
        STATE["builds"][bid] = {
            "id": bid, "proposal_id": pid,
            "state": "approved",
            "manifest": _manifest(tool),
            "tests_ok": True, "test_output": "2 passed",
            "review": {"verdict": "pass", "findings": [],
                       "risk_notes": "", "host_justification": "no hosts"},
            "review_rounds": 1, "cost_usd": 0.03, "notional_usd": 0.0,
            "cost_unknown": False, "error": None,
            "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        p["state"], p["build_id"] = "approved", bid
        # the fake builds instantly: it lands in `awaiting_owner` (= built +
        # tests + review passed, waiting for the owner's deploy). Tests that
        # want an in-progress build patch the state via /__test/state.
        STATE["builds"][bid]["state"] = "awaiting_owner"
        STATE["builds_today"] += 1
        return {"id": pid, "state": "approved", "build_id": bid}

    @app.post("/proposals/{pid}/reject")
    async def reject(pid: str):
        _i = _bad_id(pid)
        if _i:
            return _i
        p = STATE["proposals"].get(pid)
        if not p or p["state"] not in ("proposed", "assessing", "assessed",
                                       "assess_failed"):
            return JSONResponse({"error": "not an open proposal"},
                                status_code=409)
        p["state"] = "rejected"
        return {"id": pid, "state": "rejected"}

    @app.get("/builds/{bid}")
    async def get_build(bid: str):
        _i = _bad_id(bid)
        if _i:
            return _i
        b = STATE["builds"].get(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        return copy.deepcopy(b)

    @app.get("/builds/{bid}/log")
    async def build_log(bid: str):
        _i = _bad_id(bid)
        if _i:
            return _i
        b = STATE["builds"].get(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        return {"build_id": bid,
                "log": [{"ts": b["created"],
                         "line": f"[fake] build {bid}: drafted, tested, "
                                 "reviewed"}]}

    @app.get("/builds/{bid}/files")
    async def build_files(bid: str):
        _i = _bad_id(bid)
        if _i:
            return _i
        b = STATE["builds"].get(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        manifest = b.get("manifest") or {}
        eps = manifest.get("endpoints") or []
        # TF9: the deploy step pins ssh host keys; the fake ships a
        # fingerprint per ssh endpoint so the card can show it
        keys = {e.get("id"): SSH_HOST_KEYS.get(e.get("id"),
                                              "SHA256:unknown")
                for e in eps if e.get("proto") == "ssh"}
        return {"manifest": manifest,
                "endpoints": copy.deepcopy(eps),
                "ssh_host_keys": keys,
                "tool_py": f"# fake tool.py for {bid}\nNAME = 'x'\n",
                "test_tool_py": f"# fake test for {bid}\n"}

    @app.post("/builds/{bid}/deploy")
    async def deploy(bid: str):
        _i = _bad_id(bid)
        if _i:
            return _i
        b = STATE["builds"].get(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        if b["state"] != "awaiting_owner":
            return JSONResponse({"error": f"build is {b['state']}, not "
                                          "awaiting_owner"}, status_code=409)
        manifest = b["manifest"]
        tname = manifest["name"]
        missing = [s for s in (manifest.get("secrets") or [])
                   if not (STATE["tool_secrets"].get(tname) or {}).get(s)]
        # TF9: settings gate the deploy exactly like secrets do. TF11:
        # BOTH lists ride the same 409 like the real forge — `missing`
        # (secrets) + `missing_set` (settings).
        missing_set = [s for s in (manifest.get("settings") or [])
                       if not str((STATE["tool_settings"].get(tname) or {})
                                  .get(s) or "").strip()]
        if missing or missing_set:
            gate = ("secrets and settings not set" if missing and missing_set
                    else "secrets not set" if missing
                    else "settings not set")
            return JSONResponse({"error": gate, "missing": missing,
                                 "missing_set": missing_set},
                                status_code=409)
        name = manifest["name"]
        version = int(STATE["tool_version"].get(name, 0)) + (
            1 if name in STATE["tool_version"] else int(
                manifest.get("version") or 1))
        STATE["tool_version"][name] = version
        if name not in STATE["live"]:
            STATE["live"].append(name)
        STATE["retired"] = [n for n in STATE["retired"] if n != name]
        STATE["tools_version"] += 1
        b["state"] = "live"
        p = STATE["proposals"].get(b["proposal_id"])
        if p:
            p["state"] = "live"
        _sync_mcp_tools()
        return {"ok": True, "name": name, "version": version,
                "tools_version": STATE["tools_version"]}

    @app.post("/builds/{bid}/cancel")
    async def cancel(bid: str):
        _i = _bad_id(bid)
        if _i:
            return _i
        b = STATE["builds"].get(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        if b["state"] not in ("approved", "planning", "implementing",
                              "testing", "reviewing"):
            return JSONResponse({"error": f"build is {b['state']}, not "
                                          "cancellable"}, status_code=409)
        b["state"] = "cancelled"
        return {"ok": True, "cancel_requested": True}

    @app.put("/builds/{bid}/secrets")
    async def build_secrets(bid: str, request: Request):
        _i = _bad_id(bid)
        if _i:
            return _i
        b = STATE["builds"].get(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        allowed = set((b.get("manifest") or {}).get("secrets") or [])
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be an object"},
                                status_code=400)
        tname = (b.get("manifest") or {}).get("name") or ""
        for k, v in body.items():
            if k not in allowed:
                return JSONResponse(
                    {"error": f"manifest declares no secret {k!r}"},
                    status_code=400)
            if v is None:
                STATE["tool_secrets"].setdefault(tname, {}).pop(k, None)
            elif isinstance(v, str) and v.strip():
                STATE["tool_secrets"].setdefault(tname, {})[k] = v.strip()
        return {"ok": True}

    @app.put("/builds/{bid}/settings")
    async def build_settings(bid: str, request: Request):
        _i = _bad_id(bid)
        if _i:
            return _i
        b = STATE["builds"].get(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        allowed = set((b.get("manifest") or {}).get("settings") or [])
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be an object"},
                                status_code=400)
        tname = (b.get("manifest") or {}).get("name") or ""
        for k, v in body.items():
            if k not in allowed:
                return JSONResponse(
                    {"error": f"manifest declares no setting {k!r}"},
                    status_code=400)
            if v is None:
                # TF11: a cleared setting stores None (the real forge
                # keeps the null); never-set reads back ""
                STATE["tool_settings"].setdefault(tname, {})[k] = None
            elif isinstance(v, str):
                STATE["tool_settings"].setdefault(tname, {})[k] = v.strip()
            else:
                return JSONResponse(
                    {"error": f"setting {k!r} must be a string or null"},
                    status_code=400)
        # TF11: the real forge answers exactly {ok} here
        return {"ok": True}

    @app.get("/tools")
    async def tools():
        _sync_mcp_tools()
        out = []
        for n in STATE["live"]:
            if n in STATE["retired"]:
                continue
            m = _manifest(n)
            out.append({"manifest": m,
                        "version": int(STATE["tool_version"].get(n, 1)),
                        "enabled": not STATE.get("tool_disabled",
                                                 {}).get(n, False),
                        "calls": 0, "last_error": None,
                        "secrets": _secrets_map(n, m["secrets"]),
                        # TF9: settings are plain VISIBLE values
                        "settings": _settings_map(n, m["settings"])})
        return {"tools": out, "tools_version": STATE["tools_version"]}

    @app.put("/tools/{name}")
    async def put_tool(name: str, request: Request):
        if name not in STATE["live"] or name in STATE["retired"]:
            return JSONResponse({"error": "no such tool"}, status_code=404)
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be a JSON object"},
                                status_code=400)
        if "enabled" in body:
            STATE.setdefault("tool_disabled", {})[name] = not bool(
                body["enabled"])
        secrets = body.get("secrets")
        if secrets is not None:
            if not isinstance(secrets, dict):
                return JSONResponse({"error": "secrets must be an object"},
                                    status_code=400)
            allowed = set(_manifest(name)["secrets"])
            for k, v in secrets.items():
                if k not in allowed:
                    return JSONResponse(
                        {"error": f"tool {name} declares no secret {k!r}"},
                        status_code=400)
                if v is None:
                    STATE["tool_secrets"].setdefault(name, {}).pop(k, None)
                elif isinstance(v, str) and v.strip():
                    STATE["tool_secrets"].setdefault(name, {})[k] = v.strip()
        # TF9: {settings: {NAME: value|null}} — same shape as secrets, but
        # the values are plain and visible
        settings = body.get("settings")
        if settings is not None:
            if not isinstance(settings, dict):
                return JSONResponse({"error": "settings must be an object"},
                                    status_code=400)
            allowed = set(_manifest(name)["settings"])
            for k, v in settings.items():
                if k not in allowed:
                    return JSONResponse(
                        {"error": f"tool {name} declares no setting {k!r}"},
                        status_code=400)
                if v is None:
                    STATE["tool_settings"].setdefault(name, {})[k] = None
                elif isinstance(v, str):
                    STATE["tool_settings"].setdefault(name, {})[k] = v.strip()
                else:
                    return JSONResponse(
                        {"error": f"setting {k!r} must be a string or null"},
                        status_code=400)
        return {"ok": True,
                "enabled": not STATE.get("tool_disabled", {}).get(name,
                                                                  False)}

    @app.delete("/tools/{name}")
    async def retire(name: str):
        if name not in STATE["live"] or name in STATE["retired"]:
            return JSONResponse({"error": "no such tool"}, status_code=404)
        STATE["retired"].append(name)
        STATE["tools_version"] += 1
        _sync_mcp_tools()
        return {"ok": True, "retired": True}

    # ── test hooks (NOT contract) ────────────────────────────────────────
    @app.post("/__test/state")
    async def test_state(request: Request):
        body = await request.json()
        if "live" in body:
            STATE["live"] = [n for n in body["live"] if n in TOOL_POOL]
            STATE["retired"] = []
            _sync_mcp_tools()
        if "version_bump":
            STATE["tools_version"] += 1
        if body.get("tools_version") is not None:
            STATE["tools_version"] = int(body["tools_version"])
        if body.get("proposals"):
            for pid, patch in body["proposals"].items():
                row = STATE["proposals"].setdefault(
                    pid, {"id": pid, "state": "proposed",
                          "body": {"need": "x", "examples": [],
                                   "persona": "", "existing_tool_names": []},
                          "build_id": None})
                row.update(patch)
                if "body" in patch:
                    row["body"] = {**row.get("body", {}), **patch["body"]}
        if body.get("build"):
            for bid, patch in body["build"].items():
                row = STATE["builds"].setdefault(
                    bid, {"id": bid, "proposal_id": "",
                          "state": "awaiting_owner", "manifest": None,
                          "tests_ok": True, "test_output": "",
                          "review": None, "review_rounds": 0,
                          "cost_usd": 0.0, "notional_usd": 0.0,
                          "cost_unknown": False, "error": None,
                          "created": "", "updated": ""})
                row.update(patch)
                # TF9: a failed build fails its proposal too (both carry
                # the reason) — the real forge does this in the pipeline
                if patch.get("state") == "failed" and row.get("proposal_id"):
                    p = STATE["proposals"].get(row["proposal_id"])
                    if p and p["state"] != "live":
                        p["state"] = "failed"
                        p["error"] = str(row.get("error") or
                                         patch.get("error") or "build failed")
        if body.get("build_tool") is not None:
            STATE["build_tool"] = str(body["build_tool"])
        if body.get("assess_result") is not None:
            STATE["assess_result"] = str(body["assess_result"] or "")
        if body.get("assessments_today") is not None:
            STATE["assessments_today"] = int(body["assessments_today"])
        if "fail" in body:
            STATE["fail"] = str(body["fail"] or "")
        if body.get("posts_reset"):
            STATS["proposal_posts"] = 0
            STATS["last_post"] = None
        if body.get("config"):
            STATE["config"].update({k: v for k, v in body["config"].items()
                                    if v is not None})
        if body.get("reset"):
            STATE["config"] = copy.deepcopy(DEFAULT_CONFIG)
            STATE["proposals"] = {}
            STATE["builds"] = {}
            STATE["seq"] = 0
            STATE["tools_version"] = 0
            STATE["live"] = []
            STATE["retired"] = []
            STATE["tool_secrets"] = {}
            STATE["tool_settings"] = {}
            STATE["tool_version"] = {}
            STATE["tool_disabled"] = {}
            STATE["build_tool"] = "weather_report"
            STATE["assess_result"] = ""
            STATE["fail"] = ""
            STATE["builds_today"] = 0
            STATE["assessments_today"] = 0
            STATS["proposal_posts"] = 0
            STATS["last_post"] = None
            STATS["seen"] = []
            _sync_mcp_tools()
        return {"tools_version": STATE["tools_version"],
                "live": list(STATE["live"]), "fail": STATE["fail"]}

    @app.get("/__test/stats")
    async def test_stats():
        return dict(STATS)

    return app


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--http", type=int, required=True)
    ap.add_argument("--key", required=True)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    uvicorn.run(build_app(args.key), host=args.host, port=args.http,
                log_level="warning")


if __name__ == "__main__":
    main()
