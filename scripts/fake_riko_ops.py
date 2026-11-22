"""Fake riko-ops for hub tests and scratch runs (docs/HOMELAB.md Part A).

riko-ops itself (`ops/`) does not exist yet, so this stands in for it
strictly from the Part A contract: the bearer-authenticated admin API
(GET /health unauthenticated) plus ONE REAL streamable-HTTP MCP endpoint
per backend (/mcp/linux, /mcp/proxmox, /mcp/opnsense, built on the mcp
SDK), so the hub's real MCP client connects through the
Bearer ${RIKO_OPS_KEY} header template for real.

    uv run python scripts/fake_riko_ops.py --http <port> [--key KEY]

State lives in memory only (a fresh process = the contract's defaults:
linux configured+enabled with hosts `eve`/`media`, proxmox unconfigured,
opnsense configured but disabled). Secrets set through PUT /admin/config
are remembered so masking round-trips; everything else mirrors the real
service's shapes, including masked secret fields ({"set": bool}).
"""
from __future__ import annotations

import argparse
import copy
import hmac
import re
import sys
from contextlib import AsyncExitStack, asynccontextmanager

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer
except ImportError:  # older layouts
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]
from mcp.types import ToolAnnotations

FAKE_PUBLIC_KEY = ("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeRikoOpsTestKey"
                   "abcdefghijklmnopqrst fake-riko-ops@example.com")
FAKE_FINGERPRINT = "SHA256:FakeFakeFakeFakeFakeFakeFakeFakeFakeFakeFakeFak"
ALIAS_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")

# fields that are secrets per the contract (masked as {set: bool})
SECRET_FIELDS = {("proxmox", "token_secret"), ("opnsense", "api_key"),
                 ("opnsense", "api_secret")}
BACKENDS = ("linux", "proxmox", "opnsense")


def default_config() -> dict:
    return {
        "linux": {"enabled": True, "extra_allow": [], "hosts": [
            {"alias": "eve", "host": "192.0.2.11", "user": "riko-ops",
             "port": 22},
            {"alias": "media", "host": "192.0.2.20", "user": "riko-ops",
             "port": 22}]},
        "proxmox": {"enabled": False, "extra_allow": [], "url": "",
                    "token_id": "", "token_secret": "", "verify_tls": True},
        "opnsense": {"enabled": False, "extra_allow": [],
                     "url": "https://192.0.2.1", "api_key": "",
                     "api_secret": "", "verify_tls": True},
    }


# ── the three backend MCP servers (real streamable-HTTP endpoints) ──────
RO = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=True)


def _linux_server() -> MCPServer:
    s = MCPServer("linux")

    @s.tool(name="get_system_information",
            description="Uptime, load, memory and disk for one host.",
            annotations=RO)
    async def get_system_information(host: str) -> str:
        return f"{host}: up 3 days, load 0.2, memory 42% used"

    @s.tool(name="list_directory", description="List one directory.",
            annotations=RO)
    async def list_directory(host: str, path: str = "/") -> str:
        return f"{host}:{path}: data  docs"

    @s.tool(name="restart_service", description="Restart a systemd unit.",
            annotations=WRITE)
    async def restart_service(host: str, service: str) -> str:
        return f"ok: restarted {service} on {host}"

    return s


def _proxmox_server() -> MCPServer:
    s = MCPServer("proxmox")

    @s.tool(name="get_cluster_status", description="PVE cluster status.",
            annotations=RO)
    async def cluster_status() -> str:
        return "pve: online, 1 node, quorum ok"

    @s.tool(name="get_vm_status", description="Status of one VM.",
            annotations=RO)
    async def vm_status(vm_id: int = 0) -> str:
        return f"vm {vm_id}: running"

    @s.tool(name="start_vm", description="Start one VM.",
            annotations=WRITE)
    async def start_vm(vm_id: int = 0) -> str:
        return f"ok: starting vm {vm_id}"

    return s


def _opnsense_server() -> MCPServer:
    s = MCPServer("opnsense")

    @s.tool(name="get_interface_status", description="Firewall interfaces.",
            annotations=RO)
    async def interface_status() -> str:
        return "wan up, lan up, 1 rule block logged"

    @s.tool(name="get_service_status", description="One service state.",
            annotations=RO)
    async def service_status(service: str = "") -> str:
        return f"{service or 'all'}: running"

    @s.tool(name="apply_changes", description="Apply pending changes.",
            annotations=WRITE)
    async def apply_changes() -> str:
        return "ok: changes applied"

    return s


MCP_SERVERS = {"linux": _linux_server(), "proxmox": _proxmox_server(),
               "opnsense": _opnsense_server()}


def tool_count(name: str) -> int:
    """Tools the fake backend serves (SDK-private manager, both layouts)."""
    mgr = getattr(MCP_SERVERS[name], "tool_manager", None) \
        or MCP_SERVERS[name]._tool_manager
    return len(mgr.list_tools())


def _configured(cfg: dict, name: str) -> bool:
    b = cfg.get(name) or {}
    if name == "linux":
        return bool(b.get("hosts"))
    if name == "proxmox":
        return bool(b.get("url") and b.get("token_id") and b.get("token_secret"))
    return bool(b.get("url") and b.get("api_key") and b.get("api_secret"))


def _masked(cfg: dict) -> dict:
    out = copy.deepcopy(cfg)
    for backend, field in SECRET_FIELDS:
        val = out.get(backend, {}).get(field, "")
        out[backend][field] = {"set": bool(str(val).strip())}
    return out


def _validate(cfg: dict) -> str:
    """'' = ok, else the first complaint (422 body)."""
    for h in (cfg.get("linux") or {}).get("hosts", []) or []:
        if not isinstance(h, dict):
            return "each host must be an object"
        if not ALIAS_RE.match(str(h.get("alias") or "")):
            return f"bad host alias {h.get('alias')!r}"
        if not str(h.get("host") or "").strip():
            return "host address required"
        try:
            port = int(h.get("port") or 22)
        except (TypeError, ValueError):
            return "port must be a number"
        if not 1 <= port <= 65535:
            return "port out of range"
    for name in ("proxmox", "opnsense"):
        url = str((cfg.get(name) or {}).get("url") or "").strip()
        if url and not url.startswith(("http://", "https://")):
            return f"{name} url must start with http:// or https://"
    for extra in ("linux", "proxmox", "opnsense"):
        ea = (cfg.get(extra) or {}).get("extra_allow")
        if ea is not None and (not isinstance(ea, list)
                               or not all(isinstance(x, str) for x in ea)):
            return f"{extra}.extra_allow must be a list of tool names"
    return ""


def deep_merge(dst: dict, src: dict) -> dict:
    for section, vals in src.items():
        if not isinstance(vals, dict):
            dst[section] = vals
            continue
        cur = dst.setdefault(section, {})
        if not isinstance(cur, dict):
            cur = {}
            dst[section] = cur
        for field, val in vals.items():
            if (section, field) in SECRET_FIELDS:
                if isinstance(val, dict):
                    continue          # masked echo back = unchanged
                cur[field] = str(val or "")   # "" clears, text replaces
            else:
                cur[field] = val
    return dst


def build_app(key: str) -> FastAPI:
    cfg = default_config()

    mcp_asgis = {}
    for name, server in MCP_SERVERS.items():
        mcp_asgis[name] = server.streamable_http_app(
            streamable_http_path=f"/mcp/{name}", json_response=True,
            stateless_http=True)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with AsyncExitStack() as stack:
            for sub in mcp_asgis.values():
                await stack.enter_async_context(
                    sub.router.lifespan_context(sub))
            yield

    app = FastAPI(lifespan=lifespan)

    # exact-path routes of each backend's streamable-HTTP endpoint, no
    # Mount so POST /mcp/<name> matches without a redirect
    for sub in mcp_asgis.values():
        app.router.routes.extend(sub.router.routes)

    @app.middleware("http")
    async def bearer(request: Request, call_next):
        if request.url.path != "/health":
            got = request.headers.get("authorization", "")
            if not hmac.compare_digest(got, f"Bearer {key}"):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)

    @app.get("/health")
    async def health():
        return {"ok": True, "version": "fake-riko-ops"}

    @app.get("/admin/status")
    async def admin_status():
        backends = {}
        for name in BACKENDS:
            conf, en = _configured(cfg, name), bool((cfg.get(name) or {})
                                                    .get("enabled"))
            backends[name] = {
                "configured": conf, "enabled": en,
                "state": ("ready" if conf and en else
                          "off" if not en else "error"),
                "error": ("" if conf or not en
                          else "backend not configured"),
                "tools": tool_count(name) if conf and en else 0,
                "allowed": tool_count(name) if conf and en else 0}
        return {"version": "fake-riko-ops", "backends": backends,
                "ssh": {"public_key": FAKE_PUBLIC_KEY,
                        "fingerprint": FAKE_FINGERPRINT}}

    @app.get("/admin/config")
    async def admin_get_config():
        return _masked(cfg)

    @app.put("/admin/config")
    async def admin_put_config(request: Request):
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON body"},
                                status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "body must be a JSON object"},
                                status_code=422)
        merged = deep_merge(copy.deepcopy(cfg), body)
        bad = _validate(merged)
        if bad:
            return JSONResponse({"error": bad}, status_code=422)
        cfg.clear()
        cfg.update(merged)
        # real riko-ops (ops/app/main.py h_config_put) answers with the
        # {config, restarted} envelope — mirror it so hub tests exercise
        # the real shape (found by the cross-system probe).
        return {"config": _masked(cfg),
                "restarted": [n for n in BACKENDS if n in body]}

    @app.get("/admin/ssh-key")
    async def admin_ssh_key():
        return {"public_key": FAKE_PUBLIC_KEY,
                "fingerprint": FAKE_FINGERPRINT}

    @app.post("/admin/test/{name}")
    async def admin_test(name: str, request: Request):
        if name not in BACKENDS:
            return JSONResponse({"error": f"unknown backend '{name}'"},
                                status_code=404)
        body = {}
        raw = await request.body()
        if raw:
            import json as _json
            try:
                body = _json.loads(raw)
            except Exception:
                body = {}
        if not _configured(cfg, name):
            return {"state": "error", "tools": 0,
                    "error": "backend not configured"}
        if name == "linux" and body.get("host"):
            alias = str(body["host"])
            known = [h.get("alias") for h in cfg["linux"]["hosts"]]
            if alias not in known:
                return {"state": "error", "tools": 3,
                        "error": f"unknown host '{alias}' (known: "
                                 f"{', '.join(known)})"}
        n = tool_count(name)
        return {"state": "ready", "tools": n, "error": ""}

    return app


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--http", type=int, required=True)
    ap.add_argument("--key", default="fake-ops-key")
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    uvicorn.run(build_app(args.key), host=args.host, port=args.http,
                log_level="warning")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
