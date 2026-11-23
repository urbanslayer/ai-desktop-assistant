"""Gateway MCP surface over real streamable HTTP (ephemeral localhost port):
initialize, filtered tools/list, proxied call, policy refusal, audit line."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import AsyncExitStack

import httpx2 as httpx
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError

from ops.app.main import create_app
from ops.tests import helpers as H

KEY = "gwkey123"

CFG = {
    "linux": {"enabled": True, "hosts": [
        {"alias": "eve", "host": "192.0.2.10", "user": "user"}]},
    "proxmox": {"enabled": True, "url": "https://pve.example.com:8006",
                "token_id": "user@pve!ops", "token_secret": "s",
                "verify_tls": False},
    "opnsense": {"enabled": True, "url": "https://192.0.2.1", "api_key": "k",
                 "api_secret": "s", "verify_tls": False},
}


class Server:
    """riko-ops on an ephemeral port with all three fake backends."""

    def __init__(self, tmp_path, extra_env=None):
        self.svc = create_app(
            key=KEY, data_dir=str(tmp_path),
            backend_cmds={n: [H.PY, H.FAKE_BACKEND]
                          for n in ("linux", "proxmox", "opnsense")},
            extra_env=extra_env)
        self.svc._cfg = {k: {**self.svc._cfg[k], **v} for k, v in CFG.items()}
        self.uv = None
        self.task = None

    async def __aenter__(self):
        config = uvicorn.Config(self.svc, host="127.0.0.1", port=0,
                                log_level="warning", lifespan="on")
        self.uv = uvicorn.Server(config)
        self.task = asyncio.create_task(self.uv.serve())
        while not self.uv.started:
            await asyncio.sleep(0.05)
        port = self.uv.servers[0].sockets[0].getsockname()[1]
        self.base = f"http://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *exc):
        self.uv.should_exit = True
        await self.task
        return False

    async def wait_ready(self, timeout=40):
        end = time.time() + timeout
        while time.time() < end:
            if all(r.state == "ready" for r in self.svc.supervisor.runtimes.values()):
                return
            await asyncio.sleep(0.1)
        raise AssertionError({n: (r.state, r.error)
                              for n, r in self.svc.supervisor.runtimes.items()})

    async def mcp(self, path):
        """Return (ClientSession, cleanup-stack, InitializeResult)."""
        stack = AsyncExitStack()
        hc = await stack.enter_async_context(
            httpx.AsyncClient(headers=H.bearer(KEY), timeout=30))
        r, w = await stack.enter_async_context(
            streamable_http_client(self.base + path, http_client=hc))
        session = await stack.enter_async_context(ClientSession(r, w))
        init = await session.initialize()
        return session, stack, init


def test_gateway_list_filter_call_refuse(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="riko-ops.audit")

    async def amain():
        async with Server(tmp_path) as srv:
            await srv.wait_ready()
            # linux endpoint: annotation-filtered list + proxied call
            session, stack, _init = await srv.mcp("/mcp/linux")
            try:
                tools = (await session.list_tools()).tools
                assert [t.name for t in tools] == ["ok_tool"]
                ann = tools[0].annotations
                assert ann is not None and ann.read_only_hint is True
                res = await session.call_tool("ok_tool", {"secretvalue": "zz"})
                assert res.content[0].text == "echo:ok_tool"
                assert not res.is_error
                with pytest.raises(MCPError) as ei:
                    await session.call_tool("denied_tool", {})
                assert "tool not allowed by riko-ops policy" in str(ei.value)
            finally:
                await stack.aclose()
            # opnsense endpoint: curated list hides both fake tools
            session, stack, _init = await srv.mcp("/mcp/opnsense")
            try:
                assert (await session.list_tools()).tools == []
                with pytest.raises(MCPError) as ei:
                    await session.call_tool("ok_tool", {})
                assert "not allowed" in str(ei.value)
            finally:
                await stack.aclose()
            # extra_allow widens the effective list live
            srv.svc._cfg["linux"]["extra_allow"] = ["denied_tool"]
            session, stack, _init = await srv.mcp("/mcp/linux")
            try:
                names = {t.name for t in (await session.list_tools()).tools}
                assert names == {"ok_tool", "denied_tool"}
            finally:
                await stack.aclose()
        audit = "\n".join(rec.getMessage() for rec in caplog.records
                          if rec.name == "riko-ops.audit")
        assert "backend=linux tool=ok_tool args_keys=[secretvalue] result=ok" in audit
        assert "backend=linux tool=denied_tool" in audit and "result=error" in audit
        assert "zz" not in audit  # argument values never leak into the audit

    asyncio.run(amain())


def test_audit_error_result(tmp_path, caplog):
    """Regression: mcp 2.x renamed CallToolResult.isError -> is_error; the
    audit line must log result=error for a backend tool ERROR result
    (the old getattr(..., "isError", False) silently logged ok)."""
    caplog.set_level(logging.INFO, logger="riko-ops.audit")

    async def amain():
        async with Server(tmp_path, extra_env={"linux": {
                "FAKE_TOOLS": "ok_tool,error_tool",
                "FAKE_ERROR": "error_tool"}}) as srv:
            await srv.wait_ready()
            session, stack, _init = await srv.mcp("/mcp/linux")
            try:
                res = await session.call_tool("error_tool", {"host": "eve"})
                assert res.is_error is True
                assert res.content[0].text == "error:error_tool"
            finally:
                await stack.aclose()
        audit = "\n".join(rec.getMessage() for rec in caplog.records
                          if rec.name == "riko-ops.audit")
        assert ("backend=linux tool=error_tool args_keys=[host] result=error"
                in audit)

    asyncio.run(amain())


def test_resources_not_proxied(tmp_path):
    """The gateway is tools-only: no resources capability is advertised and
    resources/list + resources/read are refused (the fake backend does serve
    a resources capability itself — the gateway must not forward it)."""
    async def amain():
        async with Server(tmp_path) as srv:
            await srv.wait_ready()
            session, stack, init = await srv.mcp("/mcp/linux")
            try:
                caps = init.capabilities
                assert caps.resources is None
                assert caps.prompts is None
                with pytest.raises(MCPError) as ei:
                    await session.list_resources()
                assert "not found" in str(ei.value).lower()
                with pytest.raises(MCPError) as ei:
                    await session.read_resource("file:///etc/passwd")
                assert "not found" in str(ei.value).lower()
            finally:
                await stack.aclose()
    asyncio.run(amain())


def test_unknown_backend_404_and_mcp_auth(tmp_path):
    async def amain():
        async with Server(tmp_path) as srv:
            async with httpx.AsyncClient(headers=H.bearer(KEY)) as hc:
                r = await hc.get(srv.base + "/mcp/grafana")
                assert r.status_code == 404
            async with httpx.AsyncClient() as hc:  # no auth header
                r = await hc.post(srv.base + "/mcp/linux")
                assert r.status_code == 401
            # unauthenticated /health still open
            async with httpx.AsyncClient() as hc:
                r = await hc.get(srv.base + "/health")
                assert r.status_code == 200
    asyncio.run(amain())
