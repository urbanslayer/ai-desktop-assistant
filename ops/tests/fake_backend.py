"""Tiny fake stdio MCP backend for tests (built with the mcp SDK itself).

Behaviour driven by env so one script covers all scenarios:
  FAKE_TOOLS   comma list of names (default: ok_tool, denied_tool)
  FAKE_RO      comma list of names to annotate readOnlyHint=true
               (default: everything in FAKE_TOOLS except denied_tool)
  FAKE_DIE     "init"  -> exit before answering initialize
               "first" -> exit right after becoming ready
  FAKE_HANG    "first" -> after becoming ready, stop answering (ping hangs)
  FAKE_ERROR   comma list of names whose tools/call returns an ERROR result
               (is_error=True) instead of the ok echo

Each tools/call echoes the tool name so tests can assert the round trip; a
second call within the same session proves the held ClientSession is reused.
"""

import asyncio
import os
import sys
import time

from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import (
    CallToolResult,
    ListResourcesResult,
    ListToolsResult,
    TextContent,
    Tool,
    ToolAnnotations,
)

TOOLS = [t for t in os.environ.get("FAKE_TOOLS", "ok_tool,denied_tool").split(",") if t]
RO = set((os.environ.get("FAKE_RO") or ",".join(
    t for t in TOOLS if t != "denied_tool")).split(","))
DIE = os.environ.get("FAKE_DIE", "")
HANG = os.environ.get("FAKE_HANG", "")
ERROR = set(t for t in os.environ.get("FAKE_ERROR", "").split(",") if t)

calls = 0
ready_once = asyncio.Event()


def _tools():
    out = []
    for name in TOOLS:
        out.append(Tool(name=name, title=name, description=f"fake tool {name}",
                        input_schema={"type": "object"},
                        annotations=ToolAnnotations(read_only_hint=(name in RO))
                        if name in RO else None))
    return out


async def main() -> None:
    async def on_list_tools(ctx, params):
        return ListToolsResult(tools=_tools())

    async def on_call_tool(ctx, params):
        global calls
        calls += 1
        if DIE == "first" and calls == 1:
            os._exit(3)  # child dies mid-call -> supervisor sees crash
        if HANG == "first" and calls == 1:
            time.sleep(3600)  # block the whole server loop: pings go unanswered
        if params.name in ERROR:
            return CallToolResult(content=[TextContent(
                type="text", text=f"error:{params.name}")], is_error=True)
        return CallToolResult(content=[TextContent(type="text",
                                                   text=f"echo:{params.name}")],
                              is_error=False)

    async def on_list_resources(ctx, params):
        return ListResourcesResult(resources=[])

    server = Server("fake-backend", on_list_tools=on_list_tools,
                    on_call_tool=on_call_tool,
                    on_list_resources=on_list_resources)
    if DIE == "init":
        os._exit(2)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())
        if HANG == "first":
            ready_once.set()
            await asyncio.get_event_loop().create_future()  # never resolves


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, EOFError):
        sys.exit(0)
