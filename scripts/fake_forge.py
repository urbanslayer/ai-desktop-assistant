#!/usr/bin/env python3
"""Fake riko-forge for hub tests — ALIGNED WITH THE REAL TF1 FORGE
(forge/app/main.py) after the TF3b cross-system probe: the REAL forge wins
on every shape the TF2 contract pass had guessed differently:

  * GET /proposals   -> {"proposals":[{id, state, created, body:{…},
                      build_id}]}   (rows nest the text under `body`;
                      NO build_state — builds are a separate resource)
  * proposal states  -> proposed → approved → live | rejected
  * build states     -> approved → planning/implementing/testing/reviewing
                      → awaiting_owner → live | failed | cancelled
                      (the fake skips straight to awaiting_owner)
  * POST /proposals  -> takes existing_tool_names; 201 {id, state:"proposed"}
  * GET /tools       -> {"tools":[{manifest:{…}, version, enabled, calls,
                      last_error, secrets:{NAME:{set}}}], tools_version}
  * PUT /tools/{n}   -> {ok, enabled}; supports {enabled} and plaintext
                      {secrets:{NAME: value|null}} (values validated
                      against the manifest's declared secret names)
  * PUT /builds/{b}/secrets -> FLAT body {NAME: value|null}; 400 for a
                      name the build's manifest does not declare
  * deploy           -> 409 {error:"secrets not set", missing:[…]} while a
                      declared secret is unset; 409 on the wrong state;
                      200 {ok, name, version, tools_version}; build→live,
                      proposal→live
  * GET /builds/{b}/log -> {build_id, log:[{ts, line}]}
  * DELETE /tools/{n} -> {ok, retired: true}
  * config           -> backend ids "openai" | "claude-code"; caps keys =
                      the real DEFAULT_CAPS; PUT /config answers
                      {"config": …} (GET answers the bare masked view)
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
                      reset?}
     - "live": list of tool names from the pool to mark live
     - "version_bump": true -> tools_version += 1
     - "proposals"/"build": raw state patches by id (drive forge_update)
     - "build_tool": name from the pool the next approve builds (default
       weather_report; "api_pinger" declares secrets ["API_KEY"])
     - "fail": "" | "slow" | "redirect" | "text" | "big" | "429"
  GET  /__test/stats -> {proposal_posts, last_post, request_count, seen}

All state is in-memory; nothing persists. Ports come from the caller
(scratch range only — never the owner's live ports).
"""
from __future__ import annotations

import argparse
import copy
import hmac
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

# ── in-memory state ───────────────────────────────────────────────────────
# caps keys/defaults = the REAL forge/app/config.py DEFAULT_CAPS
DEFAULT_CONFIG = {"backend": "openai",
                  "claude_code": {"model": "", "token": ""},
                  "openai": {"base_url": "https://api.example.com/v1",
                             "model": "gpt-5-mini", "price_in": 0.25,
                             "price_out": 2.0, "key": ""},
                  "caps": {"open_proposals": 2, "builds_per_day": 3,
                           "per_build_usd": 2.0, "month_usd": 20.0,
                           "build_timeout_min": 20, "max_tools": 20,
                           "max_calls_unknown_price": 40}}

STATE: dict = {
    "backend": "openai", "backend_ready": True, "local_llm_ready": False,
    "tools_version": 0, "live": [], "retired": [],
    "builds_today": 0, "spend_month_usd": 0.0,
    "config": copy.deepcopy(DEFAULT_CONFIG),
    "proposals": {}, "builds": {}, "seq": 0,
    "tool_secrets": {},   # tool -> {NAME: value}   (plaintext, forge-side)
    "tool_version": {},   # tool -> deployed version int
    "build_tool": "weather_report",
    "fail": "",   # "" | slow | redirect | text | big | 429
    "requests": 0,
}
STATS = {"proposal_posts": 0, "last_post": None, "request_count": 0,
         "seen": []}   # every forged request path (test audit)


def _manifest(name: str) -> dict:
    t = TOOL_POOL[name]
    return {"name": name, "version": 1, "description": t["description"],
            "risk": t["risk"], "keywords": list(t["keywords"]),
            "hosts": [], "secrets": list(t.get("secrets") or []),
            "timeout_s": 10, "max_output_chars": t["max_output_chars"],
            "parameters": copy.deepcopy(t["schema"]),
            "input_schema": copy.deepcopy(t["schema"])}


def _secrets_map(name: str, declared: list) -> dict:
    stored = STATE["tool_secrets"].get(name) or {}
    return {s: {"set": bool(stored.get(s))} for s in declared}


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
                # the real forge counts BOTH proposed and approved as open
                "open_proposals": sum(1 for p in STATE["proposals"].values()
                                      if p["state"] in ("proposed",
                                                        "approved")),
                "builds_today": STATE["builds_today"],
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
            "build_id": None}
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
        p = STATE["proposals"].get(pid)
        return p or JSONResponse({"error": "no such proposal"},
                                 status_code=404)

    @app.post("/proposals/{pid}/approve")
    async def approve(pid: str, request: Request):
        p = STATE["proposals"].get(pid)
        if not p or p["state"] != "proposed":
            return JSONResponse({"error": "not a proposed proposal"},
                                status_code=409)
        body = await request.body()
        try:
            note = (await request.json() or {}).get("need") if body else None
        except Exception:
            note = None
        if note:
            p["body"]["need"] = str(note)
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
        p = STATE["proposals"].get(pid)
        if not p or p["state"] != "proposed":
            return JSONResponse({"error": "not a proposed proposal"},
                                status_code=409)
        p["state"] = "rejected"
        return {"id": pid, "state": "rejected"}

    @app.get("/builds/{bid}")
    async def get_build(bid: str):
        b = STATE["builds"].get(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        return copy.deepcopy(b)

    @app.get("/builds/{bid}/log")
    async def build_log(bid: str):
        b = STATE["builds"].get(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        return {"build_id": bid,
                "log": [{"ts": b["created"],
                         "line": f"[fake] build {bid}: drafted, tested, "
                                 "reviewed"}]}

    @app.get("/builds/{bid}/files")
    async def build_files(bid: str):
        b = STATE["builds"].get(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        return {"manifest": b["manifest"],
                "tool_py": f"# fake tool.py for {bid}\nNAME = 'x'\n",
                "test_tool_py": f"# fake test for {bid}\n"}

    @app.post("/builds/{bid}/deploy")
    async def deploy(bid: str):
        b = STATE["builds"].get(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        if b["state"] != "awaiting_owner":
            return JSONResponse({"error": f"build is {b['state']}, not "
                                          "awaiting_owner"}, status_code=409)
        manifest = b["manifest"]
        missing = [s for s in (manifest.get("secrets") or [])
                   if not (STATE["tool_secrets"].get(manifest["name"])
                           or {}).get(s)]
        if missing:
            return JSONResponse({"error": "secrets not set",
                                 "missing": missing}, status_code=409)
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
                        "secrets": _secrets_map(n, m["secrets"])})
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
                STATE["builds"].setdefault(
                    bid, {"id": bid, "proposal_id": "",
                          "state": "awaiting_owner", "manifest": None,
                          "tests_ok": True, "test_output": "",
                          "review": None, "review_rounds": 0,
                          "cost_usd": 0.0, "notional_usd": 0.0,
                          "cost_unknown": False, "error": None,
                          "created": "", "updated": ""}).update(patch)
        if body.get("build_tool") is not None:
            STATE["build_tool"] = str(body["build_tool"])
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
            STATE["tool_version"] = {}
            STATE["tool_disabled"] = {}
            STATE["build_tool"] = "weather_report"
            STATE["fail"] = ""
            STATE["builds_today"] = 0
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
