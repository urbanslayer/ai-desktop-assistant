"""Per-backend MCP streamable-HTTP endpoints (/mcp/linux|proxmox|opnsense).

Each endpoint is a lowlevel ``Server`` whose tool handlers run against the
shared backend ``ClientSession`` held by the supervisor: ``tools/list`` is
filtered by the effective allowlist and ``tools/call`` refuses anything else
with an MCP error. Annotations and descriptions pass through untouched (the
Tool objects are forwarded as-is).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS
from mcp.types import (
    ListResourcesResult,
    ListToolsResult,
    ReadResourceResult,
    CallToolRequestParams,
    PaginatedRequestParams,
    ReadResourceRequestParams,
)

from .backends import BackendSupervisor, allowed_tools
from .config import is_configured

POLICY_ERROR = "tool not allowed by riko-ops policy"

audit_logger = logging.getLogger("riko-ops.audit")


def audit(name: str, tool: str, arguments: dict[str, Any] | None,
          ok: bool, ms: float) -> None:
    """One audit line per tools/call: backend, tool, argument KEYS (never
    values), ok/error, ms."""
    keys = ",".join(sorted((arguments or {}).keys())) or "-"
    audit_logger.info("[audit] backend=%s tool=%s args_keys=[%s] result=%s ms=%d",
                      name, tool, keys, "ok" if ok else "error", int(ms))


class BackendGateway:
    def __init__(self, name: str, supervisor: BackendSupervisor,
                 config_provider):
        self.name = name
        self.supervisor = supervisor
        self._config = config_provider
        self.manager = StreamableHTTPSessionManager(
            app=self._build_server(),
            # bearer auth is enforced by the gateway itself; LAN host headers vary
            security_settings=TransportSecuritySettings(
                enable_dns_rebinding_protection=False),
        )

    def _section(self) -> dict[str, Any]:
        return self._config().get(self.name, {})

    def _check_up(self) -> None:
        sec = self._section()
        if not sec.get("enabled") or not is_configured(self.name, sec):
            raise MCPError(code=INVALID_PARAMS,
                           message=f"backend {self.name} is not enabled/configured")

    def _build_server(self) -> Server:
        async def on_list_tools(ctx, params: PaginatedRequestParams | None):
            self._check_up()
            rt = self.supervisor.runtimes[self.name]
            if not rt.ready:
                raise MCPError(
                    code=INTERNAL_ERROR,
                    message=f"backend {self.name} not ready ({rt.state}"
                            + (f": {rt.error}" if rt.error else "") + ")")
            return ListToolsResult(tools=allowed_tools(
                self.name, self._section(), rt.tools))

        async def on_call_tool(ctx, params: CallToolRequestParams):
            self._check_up()
            arguments = params.arguments or {}
            allowed = {t.name for t in allowed_tools(
                self.name, self._section(), self.supervisor.runtimes[self.name].tools)}
            if params.name not in allowed:
                audit(self.name, params.name, arguments, False, 0)
                raise MCPError(code=INVALID_PARAMS, message=POLICY_ERROR)
            start = time.perf_counter()
            try:
                result = await self.supervisor.call(self.name, params.name, arguments)
            except MCPError:
                raise
            except Exception as exc:
                audit(self.name, params.name, arguments, False,
                      (time.perf_counter() - start) * 1000)
                raise MCPError(code=INTERNAL_ERROR,
                               message=f"backend {self.name} call failed") from exc
            audit(self.name, params.name, arguments,
                  not getattr(result, "isError", False),
                  (time.perf_counter() - start) * 1000)
            return result

        async def on_list_resources(ctx, params):
            self._check_up()
            rt = self.supervisor.runtimes[self.name]
            if not rt.ready:
                return ListResourcesResult(resources=[])
            res = await rt.session.list_resources()
            return ListResourcesResult(resources=list(res.resources))

        async def on_read_resource(ctx, params: ReadResourceRequestParams):
            self._check_up()
            rt = self.supervisor.runtimes[self.name]
            if not rt.ready:
                raise MCPError(code=INTERNAL_ERROR,
                               message=f"backend {self.name} not ready ({rt.state})")
            res = await rt.session.read_resource(params.uri)
            return ReadResourceResult(contents=list(res.contents))

        return Server(
            f"riko-ops-{self.name}",
            instructions=("riko-ops read-only gateway: tools are proxied to a "
                          "homelab backend with a riko-ops allowlist applied."),
            on_list_tools=on_list_tools,
            on_call_tool=on_call_tool,
            on_list_resources=on_list_resources,
            on_read_resource=on_read_resource,
        )
