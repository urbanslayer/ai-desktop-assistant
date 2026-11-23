"""Per-backend MCP streamable-HTTP endpoints (/mcp/linux|proxmox|opnsense).

Each endpoint is a lowlevel ``Server`` whose tool handlers run against the
shared backend ``ClientSession`` held by the supervisor: ``tools/list`` is
filtered by the effective allowlist and ``tools/call`` refuses anything else
with an MCP error. Annotations and descriptions pass through untouched (the
Tool objects are forwarded as-is).

The endpoint is **tools-only** (docs/HOMELAB.md policy): resources and
prompts are NOT proxied to the backends at all, so the server advertises no
resources/prompts capability and ``resources/*`` requests are answered with
"method not found" by the MCP layer. The read-only-by-allowlist rule applies
to tools; nothing may bypass it by reading a backend resource.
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
    ListToolsResult,
    CallToolRequestParams,
    PaginatedRequestParams,
)

from .backends import BackendSupervisor, allowed_tools
from .config import is_configured

POLICY_ERROR = "tool not allowed by riko-ops policy"

audit_logger = logging.getLogger("riko-ops.audit")


def tool_result_failed(result: Any) -> bool:
    """True when a tools/call result is an MCP tool error.

    mcp>=2 renamed the CallToolResult flag to snake_case ``is_error``; the
    old camelCase ``isError`` attribute no longer exists on the pydantic
    model, so ``getattr(result, "isError", False)`` silently reads False and
    errors were logged as ok. Check the current name first, legacy second.
    """
    flag = getattr(result, "is_error", None)
    if flag is None:
        flag = getattr(result, "isError", False)
    return bool(flag)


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
                  not tool_result_failed(result),
                  (time.perf_counter() - start) * 1000)
            return result

        # tools-only on purpose: no on_list_resources / on_read_resource
        # handlers, so the server advertises no resources capability and the
        # MCP layer refuses resources/* with "method not found" — backend
        # resources are never proxied (docs/HOMELAB.md read-only policy).
        return Server(
            f"riko-ops-{self.name}",
            instructions=("riko-ops read-only gateway: tools are proxied to a "
                          "homelab backend with a riko-ops allowlist applied; "
                          "resources and prompts are not offered."),
            on_list_tools=on_list_tools,
            on_call_tool=on_call_tool,
        )
