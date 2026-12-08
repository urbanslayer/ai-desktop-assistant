#!/usr/bin/env python3
"""Fake riko-forge for TF2 hub tests — BUILT STRICTLY FROM the
docs/TOOL_FORGE.md "Forge API" table (contract-built; NOT the real forge,
which is round TF1's deliverable in forge/).

Runs as: python scripts/fake_forge.py --http PORT --key KEY
Serves the admin API over plain HTTP plus ONE real streamable-HTTP MCP
endpoint at /mcp (mcp SDK; tools/list = enabled live tools with
annotations.read_only_hint = (risk == "read"), tools/call -> canned output),
so the hub's real MCP client connects for real.

Test hooks live under /__test/* (they are NOT part of the contract):
  POST /__test/state {tools_version?, live?, version_bump?, proposals?,
                      build?, fail?, posts_reset?}
     - "live": list of tool names from the pool to mark live
     - "version_bump": true -> tools_version += 1
     - "proposals"/"build": raw state patches by id (drive forge_update)
     - "fail": "" | "slow" | "redirect" | "text" | "big" | "429"
  GET  /__test/stats -> {proposal_posts, last_post, request_count}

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
        "max_output_chars": 2000, "schema": _max_schema()}
TOOL_POOL["weather_report"] = {
    "description": "Weather for a place the owner mentioned.",
    "risk": "read", "keywords": ["weather", "rain", "forecast"],
    "max_output_chars": 2000,
    "schema": {"type": "object", "properties": {
        "place": {"type": "string", "description": "city name"}}}}
TOOL_POOL["actuator_push"] = {
    "description": "Pushes the valve actuator to a position.",
    "risk": "act", "keywords": ["valve", "actuator"],
    "max_output_chars": 2000,
    "schema": {"type": "object", "properties": {
        "position": {"type": "number", "description": "0..100"}}}}
TOOL_POOL["broken_tool"] = {  # violates the hub-side revalidation
    "description": "D" + "o" * 200 + "es.", "risk": "read",
    "keywords": ["broken"], "max_output_chars": 2000,
    "schema": {"type": "object", "properties": {}}}

# ── in-memory state ───────────────────────────────────────────────────────
DEFAULT_CONFIG = {"backend": "openai",
                  "claude_code": {"model": "", "token": ""},
                  "openai": {"base_url": "https://api.example.com/v1",
                             "model": "gpt-5-mini", "price_in": 0.25,
                             "price_out": 2.0, "key": ""},
                  "caps": {"max_tools": 40, "builds_per_day": 5,
                           "spend_per_month_usd": 2.0}}


STATE = {
    "backend": "openai", "backend_ready": True, "local_llm_ready": False,
    "tools_version": 0, "live": [], "retired": [],
    "max_tools": 40, "builds_today": 0, "spend_month_usd": 0.0,
    "config": copy.deepcopy(DEFAULT_CONFIG),
    "proposals": {}, "builds": {}, "seq": 0,
    "fail": "",   # "" | slow | redirect | text | big | 429
    "posts": 0, "last_post": None, "requests": 0,
}
STATS = {"proposal_posts": 0, "last_post": None, "request_count": 0,
         "seen": []}   # every forged request path (test audit)


def _manifest(name: str) -> dict:
    t = TOOL_POOL[name]
    return {"name": name, "description": t["description"], "risk": t["risk"],
            "keywords": list(t["keywords"]),
            "max_output_chars": t["max_output_chars"],
            "input_schema": copy.deepcopy(t["schema"])}


def _rows() -> list[dict]:
    return [{"name": n, **_manifest(n), "version": STATE["tools_version"],
             "enabled": True, "secrets": {}, "calls": 0, "last_error": None}
            for n in STATE["live"] if n not in STATE["retired"]]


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
                                              "/tools", "/config")):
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
                "open_proposals": sum(1 for p in STATE["proposals"].values()
                                      if p["state"] == "open"),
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
        return _cfg_view()

    @app.put("/config")
    async def put_config(request: Request):
        body = await request.json()
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be an object"},
                                status_code=422)
        c = STATE["config"]
        if body.get("backend") in ("claude_code", "openai"):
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
                if k in c["caps"] and v is not None:
                    c["caps"][k] = v
                    if k == "max_tools":
                        STATE["max_tools"] = int(v)
        return _cfg_view()

    @app.post("/config/test")
    async def config_test(request: Request):
        if STATE["fail"] == "429":
            pass   # 429 is a proposals cap thing; test always answers here
        return {"ok": True, "latency_ms": 42, "error": None}

    @app.post("/proposals")
    async def new_proposal(request: Request):
        body = await request.json()
        STATS["proposal_posts"] += 1
        STATS["last_post"] = body
        if STATE["fail"] == "429":
            return JSONResponse({"error": "3 proposals open today (cap 3)"},
                                status_code=429)
        need = str((body or {}).get("need") or "").strip()
        if not need:
            return JSONResponse({"error": "need is required"},
                                status_code=422)
        STATE["seq"] += 1
        pid = f"p{STATE['seq']:04d}"
        STATE["proposals"][pid] = {
            "id": pid, "need": need,
            "examples": list((body or {}).get("examples") or []),
            "persona": str((body or {}).get("persona") or ""),
            "tools": list((body or {}).get("tools") or []),
            "state": "open", "build_id": None}
        return JSONResponse({"id": pid, "state": "open"}, status_code=201)

    @app.get("/proposals")
    async def list_proposals(state: str = ""):
        rows = [copy.deepcopy(p) for p in STATE["proposals"].values()]
        for p in rows:
            b = STATE["builds"].get(p.get("build_id") or "")
            p["build_state"] = b["state"] if b else None
        if state:
            rows = [p for p in rows if p["state"] == state]
        return sorted(rows, key=lambda p: p["id"])

    @app.get("/proposals/{pid}")
    async def get_proposal(pid: str):
        p = STATE["proposals"].get(pid)
        if not p:
            return JSONResponse({"error": "no such proposal"},
                                status_code=404)
        out = copy.deepcopy(p)
        b = STATE["builds"].get(p.get("build_id") or "")
        out["build_state"] = b["state"] if b else None
        return out

    @app.post("/proposals/{pid}/approve")
    async def approve(pid: str, request: Request):
        p = STATE["proposals"].get(pid)
        if not p or p["state"] != "open":
            return JSONResponse({"error": "not open"}, status_code=409)
        body = await request.body()
        try:
            note = (await request.json() or {}).get("need") if body else None
        except Exception:
            note = None
        if note:
            p["need"] = str(note)
        STATE["seq"] += 1
        bid = f"b{STATE['seq']:04d}"
        STATE["builds"][bid] = {"id": bid, "proposal_id": pid,
                                "state": "building",
                                "tool_name": "weather_report",
                                "manifest": _manifest("weather_report"),
                                "review": {"verdict": "pass", "findings": []},
                                "test_output": "2 passed", "cost_usd": 0.03,
                                "timings": {"build_s": 90}}
        p["state"], p["build_id"] = "approved", bid
        # the fake builds instantly: it lands in `approved` (= built + tests
        # + review passed, waiting for the owner's deploy). Tests that want
        # to watch an in-progress build patch the state via /__test/state.
        STATE["builds"][bid]["state"] = "approved"
        STATE["builds_today"] += 1
        return {"id": pid, "state": "approved", "build_id": bid}

    @app.post("/proposals/{pid}/reject")
    async def reject(pid: str):
        p = STATE["proposals"].get(pid)
        if not p or p["state"] != "open":
            return JSONResponse({"error": "not open"}, status_code=409)
        p["state"] = "rejected"
        return {"id": pid, "state": "rejected"}

    @app.get("/builds/{bid}")
    async def get_build(bid: str):
        b = STATE["builds"].get(bid)
        return b or JSONResponse({"error": "no such build"}, status_code=404)

    @app.get("/builds/{bid}/log")
    async def build_log(bid: str):
        b = STATE["builds"].get(bid)
        if not b:
            return JSONResponse({"error": "no such build"}, status_code=404)
        return {"lines": [f"[fake] build {bid}: drafted, tested, reviewed"]}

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
        if not b or b["state"] != "approved":
            return JSONResponse({"error": "not approved"}, status_code=409)
        b["state"] = "deployed"
        name = b["tool_name"]
        if name not in STATE["live"]:
            STATE["live"].append(name)
        STATE["retired"] = [n for n in STATE["retired"] if n != name]
        STATE["tools_version"] += 1
        _sync_mcp_tools()
        return {"id": bid, "state": "deployed",
                "tools_version": STATE["tools_version"]}

    @app.post("/builds/{bid}/cancel")
    async def cancel(bid: str):
        b = STATE["builds"].get(bid)
        if not b or b["state"] not in ("building", "approved"):
            return JSONResponse({"error": "not cancellable"},
                                status_code=409)
        b["state"] = "cancelled"
        return {"id": bid, "state": "cancelled"}

    @app.get("/tools")
    async def tools():
        _sync_mcp_tools()
        return _rows()

    @app.put("/tools/{name}")
    async def put_tool(name: str, request: Request):
        if name not in STATE["live"]:
            return JSONResponse({"error": "no such tool"}, status_code=404)
        body = await request.json()
        if isinstance(body, dict) and "enabled" in body:
            return JSONResponse({"error": "enabled has no effect in v1"},
                                status_code=422)
        return {"ok": True, "name": name}

    @app.delete("/tools/{name}")
    async def retire(name: str):
        if name not in STATE["live"]:
            return JSONResponse({"error": "no such tool"}, status_code=404)
        STATE["retired"].append(name)
        STATE["tools_version"] += 1
        _sync_mcp_tools()
        return {"ok": True, "name": name, "state": "retired"}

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
                STATE["proposals"].setdefault(pid, {"id": pid}).update(patch)
        if body.get("build"):
            for bid, patch in body["build"].items():
                STATE["builds"].setdefault(bid, {"id": bid}).update(patch)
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
            STATE["max_tools"] = 40
            STATE["proposals"] = {}
            STATE["builds"] = {}
            STATE["seq"] = 0
            STATE["tools_version"] = 0
            STATE["live"] = []
            STATE["retired"] = []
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
