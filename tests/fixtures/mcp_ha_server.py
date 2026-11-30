"""A tiny fake Home Assistant 'Model Context Protocol Server' for tests.

Mirrors the official integration's /api/mcp surface as captured live from
the owner's HA on 2026-11-30 (21 tools, serverInfo home-assistant):
domain-prefixed tool names (intent__HassTurnOn, light__HassLightSet,
homeassistant__GetLiveContext, …), one no-argument prompt 'Assist' (long
enough to cross the hub's per-server cap), streamable HTTP at /api/mcp.
Names/areas come from tests/fixtures/ha_live_context.txt (scrubbed live
capture) — an unexposed name (anything not in that file) fails the call
the way HA's Assist exposure check does, so passthrough tests see a real
error, never a made-up success.

    python tests/fixtures/mcp_ha_server.py --http <port>

Env hooks for tests (HA1):
  HA_DOWN=<marker-file>   refuse every request (502, like HA's reverse
                          proxy when HA is down) while the marker exists
  HA_CALL_LOG=<path>      append one JSON line {tool, arguments} per tool
                          call so tests can assert the meta-tool mapping

The 'whoami' tool echoes back the Authorization header it received so tests
can prove the hub expanded a ${NAME} placeholder before connecting.
"""
import argparse
import json
import os
import socketserver
import sys
from http.server import BaseHTTPRequestHandler

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer, Context
except ImportError:  # older layouts
    from mcp.server.fastmcp import FastMCP as MCPServer
    Context = None
try:  # ToolError text reaches the model verbatim; other exceptions are
      # hidden behind 'Error executing tool <name>' by the SDK
    from mcp.server.mcpserver.exceptions import ToolError
except ImportError:
    try:
        from mcp.server.fastmcp.exceptions import ToolError
    except ImportError:
        ToolError = RuntimeError

ASSIST_INSTRUCTIONS = (
    "Smart Home MCP: you control the owner's Home Assistant with the tools "
    "here. Prefer a tool call over guessing. Speak device names, never "
    "entity ids. "
    + "Filler keeps this prompt long so the hub must truncate it. " * 40
    + "END-OF-INSTRUCTIONS"
)

HERE = os.path.dirname(os.path.abspath(__file__))
LIVE_CONTEXT = open(os.path.join(HERE, "ha_live_context.txt"),
                    encoding="utf-8").read()


def _down() -> bool:
    marker = os.environ.get("HA_DOWN") or ""
    return bool(marker) and os.path.exists(marker)


def _record(tool: str, **args) -> None:
    log = os.environ.get("HA_CALL_LOG") or ""
    if not log:
        return
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"tool": tool, "arguments":
                             {k: v for k, v in args.items()
                              if v not in (None, "", 0, 0.0)}},
                            sort_keys=True) + "\n")


def _known(needle: str) -> bool:
    """HA's Assist exposure test, faked: a name nobody exposed gets an
    error, exactly like a raw call for an unexposed entity does."""
    return str(needle or "").lower() in LIVE_CONTEXT.lower()


def _exposed_or_raise(tool: str, *fields: str, **kw) -> None:
    for f in fields:
        val = str(kw.get(f) or "")
        if val and not _known(val):
            raise ToolError(
                f"Error: Unknown or non-exposed entity/area '{val}' "
                f"(not visible to Assist) — call {tool}'s context first")


def build_server() -> MCPServer:
    server = MCPServer("homeassistant")

    @server.prompt(name="Assist")
    def assist() -> str:
        return ASSIST_INSTRUCTIONS

    def _auth(ctx) -> str:
        try:
            return str(ctx.request_context.request.headers.get("authorization"))
        except Exception:
            return "<none>"

    @server.tool()
    async def whoami(ctx: Context) -> str:
        return f"auth: {_auth(ctx)}"

    # ── the 21 tools of the live 2026-11-30 capture, real signatures ──
    @server.tool(name="homeassistant__GetLiveContext")
    async def live_context(name: str = "", area: str = "",
                           device_class: str = "", floor: str = "",
                           domain: str = "") -> str:
        _record("homeassistant__GetLiveContext", name=name, area=area,
                device_class=device_class, floor=floor, domain=domain)
        return json.dumps({"result": LIVE_CONTEXT})

    @server.tool(name="intent__HassTurnOn")
    async def turn_on(name: str = "", area: str = "", floor: str = "",
                      domain: str = "", device_class: str = "") -> str:
        _record("intent__HassTurnOn", name=name, area=area, floor=floor,
                domain=domain, device_class=device_class)
        _exposed_or_raise("intent__HassTurnOn", "name", "area",
                          name=name, area=area)
        return f"ok: turned on {name or area}"

    @server.tool(name="intent__HassTurnOff")
    async def turn_off(name: str = "", area: str = "", floor: str = "",
                       domain: str = "", device_class: str = "") -> str:
        _record("intent__HassTurnOff", name=name, area=area, floor=floor,
                domain=domain, device_class=device_class)
        _exposed_or_raise("intent__HassTurnOff", "name", "area",
                          name=name, area=area)
        return f"ok: turned off {name or area}"

    @server.tool(name="light__HassLightSet")
    async def light_set(name: str = "", area: str = "", floor: str = "",
                        domain: str = "", device_class: str = "",
                        brightness: int = 0, color: str = "",
                        temperature: int = 0) -> str:
        _record("light__HassLightSet", name=name, area=area, floor=floor,
                domain=domain, device_class=device_class,
                brightness=brightness, color=color, temperature=temperature)
        _exposed_or_raise("light__HassLightSet", "name", "area",
                          name=name, area=area)
        return "ok: light settings applied"

    @server.tool(name="climate__HassClimateSetTemperature")
    async def climate_set(name: str = "", area: str = "", floor: str = "",
                          domain: str = "", temperature: float = 0.0) -> str:
        _record("climate__HassClimateSetTemperature", name=name, area=area,
                floor=floor, domain=domain, temperature=temperature)
        _exposed_or_raise("climate__HassClimateSetTemperature", "name",
                          "area", name=name, area=area)
        return f"ok: temperature set to {temperature}"

    @server.tool(name="intent__HassSetPosition")
    async def set_position(name: str = "", area: str = "", position: int = 0,
                           device_class: str = "") -> str:
        _record("intent__HassSetPosition", name=name, area=area,
                position=position, device_class=device_class)
        _exposed_or_raise("intent__HassSetPosition", "name", "area",
                          name=name, area=area)
        return f"ok: position set to {position}"

    @server.tool(name="intent__HassStopMoving")
    async def stop_moving(name: str = "", area: str = "", floor: str = "",
                          device_class: str = "") -> str:
        _record("intent__HassStopMoving", name=name, area=area, floor=floor,
                device_class=device_class)
        return "ok: stopped"

    @server.tool(name="intent__HassCancelAllTimers")
    async def cancel_timers(area: str = "") -> str:
        _record("intent__HassCancelAllTimers", area=area)
        return "ok: timers cancelled"

    @server.tool(name="assist_satellite__HassBroadcast")
    async def broadcast(message: str = "", area: str = "") -> str:
        _record("assist_satellite__HassBroadcast", message=message, area=area)
        return f"ok: broadcast {message!r}"

    @server.tool(name="llm__GetDateTime")
    async def get_datetime() -> str:
        _record("llm__GetDateTime")
        return "2026-11-30T16:00:00+01:00"

    @server.tool(name="system_health__get_system_info")
    async def system_info() -> str:
        _record("system_health__get_system_info")
        return "Home Assistant 2026.11.3, healthy"

    @server.tool(name="config__get_config_entries")
    async def config_entries(domain: str = "", status: str = "") -> str:
        _record("config__get_config_entries", domain=domain, status=status)
        return json.dumps({"entries": [{"domain": "hue", "title": "Hue"}]})

    @server.tool(name="config__reload_config_entry")
    async def reload_config_entry(entry_id: str = "") -> str:
        _record("config__reload_config_entry", entry_id=entry_id)
        if not entry_id:
            raise ToolError("Error: entry_id is required")
        return f"ok: reloaded {entry_id}"

    @server.tool(name="config__search_integrations")
    async def search_integrations(query: str = "", type: str = "") -> str:
        _record("config__search_integrations", query=query, type=type)
        return json.dumps({"results": ["hue"]})

    @server.tool(name="search__search")
    async def search(query: str = "", type: str = "") -> str:
        _record("search__search", query=query, type=type)
        hit = "light.kitchen" if "kitchen" in query.lower() else ""
        return json.dumps({"results": [hit] if hit else []})

    @server.tool(name="homeassistant__search_actions")
    async def search_actions(query: str = "") -> str:
        _record("homeassistant__search_actions", query=query)
        return json.dumps({"actions": ["notify.mobile_app_phone"]})

    @server.tool(name="homeassistant__call_action")
    async def call_action(action: str = "", target: dict | None = None,
                          data: dict | None = None) -> str:
        _record("homeassistant__call_action", action=action,
                target=target or {}, data=data or {})
        if not action:
            raise ToolError("Error: action is required")
        return f"ok: ran {action}"

    @server.tool(name="homeassistant__render_template")
    async def render_template(template: str = "",
                              variables: dict | None = None) -> str:
        _record("homeassistant__render_template", template=template,
                variables=variables or {})
        return "rendered: 42"

    @server.tool(name="history__get_history")
    async def get_history(entity_ids: list[str] | None = None,
                          start_time: str = "", end_time: str = "",
                          period: float = 0) -> str:
        _record("history__get_history", entity_ids=entity_ids or [],
                start_time=start_time, end_time=end_time, period=period)
        if not entity_ids:
            raise ToolError("Error: at least one entity_id is required")
        return json.dumps({"history": [{"state": "on",
                                        "last_changed": "2026-11-30T10:00:00Z"}]})

    @server.tool(name="system_log__get_entries")
    async def log_entries(level: str = "", logger: str = "",
                          contains: str = "", limit: int = 0) -> str:
        _record("system_log__get_entries", level=level, logger=logger,
                contains=contains, limit=limit)
        return json.dumps({"entries": [{"level": "ERROR",
                                        "message": "fake boom"}]})

    @server.tool(name="hassio__get_logs")
    async def supervisor_logs(source: str = "", level: str = "",
                              contains: str = "", limit: int = 0) -> str:
        _record("hassio__get_logs", source=source, level=level,
                contains=contains, limit=limit)
        return "fake supervisor log"

    return server


class _Raw(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class _Stub(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        self.send_response(404)
        self.end_headers()

    log_message = lambda *a: None  # noqa: E731


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--http", type=int)
    args = ap.parse_args()
    if args.http:
        import uvicorn
        uvicorn.run(_asgi_app(), host="127.0.0.1", port=args.http,
                    log_level="warning")
        return
    server = build_server()
    with _Raw(("127.0.0.1", 0), _Stub) as stub:
        port = stub.server_address[1]
    server.run(transport="streamable-http", host="127.0.0.1", port=port,
               streamable_http_path="/api/mcp")


def _asgi_app():
    """The MCP ASGI app at /api/mcp (the live integration's path), also
    answering the legacy /api/mcp/assist spelling. When HA_DOWN names a
    marker file, every HTTP request gets the same 502 the owner's reverse
    proxy returned while Home Assistant itself was down — the marker is
    re-checked per request, so a test can lift it mid-flight."""
    app = build_server().streamable_http_app(streamable_http_path="/api/mcp")

    async def proxy(scope, receive, send):
        if scope.get("type") == "http":
            path = str(scope.get("path") or "").rstrip("/")
            if path == "/api/mcp/assist":
                scope = dict(scope, path="/api/mcp")
            elif path not in ("/api/mcp", "/api/mcp/"):
                body = b'{"detail":"not found"}'
                await send({"type": "http.response.start", "status": 404,
                            "headers": [(b"content-type",
                                         b"application/json")]})
                await send({"type": "http.response.body", "body": body})
                return
            if _down():
                body = b'{"detail":"502 Bad Gateway"}'
                await send({"type": "http.response.start", "status": 502,
                            "headers": [(b"content-type",
                                         b"application/json")]})
                await send({"type": "http.response.body", "body": body})
                return
        await app(scope, receive, send)

    return proxy


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
