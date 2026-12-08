"""/mcp — streamable-HTTP MCP endpoint for the live self-made tools.

tools/list = enabled live tools (manifest description/inputSchema, annotation
readOnlyHint = risk=="read"); tools/call goes through the runner sandbox.
Disabled and retired tools are absent from both.
"""
from __future__ import annotations

import json

from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.exceptions import MCPError
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS
from mcp.types import (Tool, ToolAnnotations, ListToolsResult,
                       CallToolResult, TextContent)

from .spec import ID_RE


class ForgeMcp:
    def __init__(self, service):
        self.svc = service
        self.manager = StreamableHTTPSessionManager(
            app=self._build(),
            security_settings=TransportSecuritySettings(
                enable_dns_rebinding_protection=False),
        )

    def _live(self):
        return {t["name"]: t for t in self.svc.store.list_tools(live_only=True)}

    def _build(self) -> Server:
        async def on_list_tools(ctx, params):
            tools = []
            for name in sorted(self._live()):
                m = self._live()[name]["manifest"]
                tools.append(Tool(
                    name=m["name"], description=m["description"],
                    input_schema=m["parameters"],
                    annotations=ToolAnnotations(
                        read_only_hint=m["risk"] == "read",
                        destructive_hint=False, open_world_hint=bool(m["hosts"]))))
            return ListToolsResult(tools=tools)

        async def on_call_tool(ctx, params):
            name = params.name
            if not ID_RE.fullmatch(name or "") or name not in self._live():
                raise MCPError(code=INVALID_PARAMS,
                               message=f"unknown or disabled tool {name!r}")
            args = params.arguments or {}
            if not isinstance(args, dict):
                raise MCPError(code=INVALID_PARAMS, message="arguments must be an object")
            res = await self.svc.call_tool(name, args)
            if res.get("ok"):
                text = str(res.get("result") or "")
                return CallToolResult(content=[TextContent(type="text", text=text)],
                                      is_error=False)
            return CallToolResult(
                content=[TextContent(type="text",
                                     text=str(res.get("error") or "tool call failed"))],
                is_error=True)

        return Server("riko-forge",
                      instructions=("riko-forge: Riko's self-made tools, sandboxed; "
                                    "every tool here was built, tested and approved."),
                      on_list_tools=on_list_tools, on_call_tool=on_call_tool)
