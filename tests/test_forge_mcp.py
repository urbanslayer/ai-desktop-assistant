"""/mcp over streamable HTTP with the REAL mcp client SDK against live uvicorn
on a scratch port (acceptance: mcp 2.x snake_case API)."""
from __future__ import annotations

import asyncio
import contextlib
import copy
import json

import pytest
import requests

from forge.app.cloud import ScriptedCloud, ScriptedLocal

from tests.test_forge_support import (CODE_OK, KEY, PLAN_OK, REVIEW_PASS,
                                      ForgeServer, free_port)

PLAN_WRITE = copy.deepcopy(PLAN_OK)
PLAN_WRITE["manifest"].update({"name": "sum_store", "risk": "act",
                               "hosts": ["api.example.com"],
                               "description": "Add two numbers and post the sum."})


@contextlib.asynccontextmanager
async def mcp_session(base):
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    headers = {"Authorization": f"Bearer {KEY}"}
    async with httpx2.AsyncClient(headers=headers) as http:
        async with streamable_http_client(base + "/mcp", http_client=http) as streams:
            async with ClientSession(streams[0], streams[1]) as session:
                await session.initialize()
                yield session


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def deployed(request):
    """one server: tiny_sum (read) + sum_store (write, hosts) both live."""
    import tempfile
    tmp = tempfile.mkdtemp(prefix="forge-mcp-test-")
    cloud = ScriptedCloud([PLAN_OK, REVIEW_PASS, PLAN_WRITE, REVIEW_PASS])
    local = ScriptedLocal([CODE_OK, CODE_OK])
    with ForgeServer(tmp, cloud=cloud, local=local) as s:
        _, bid1 = s.propose_and_approve()
        assert s.wait_state(bid1) == "awaiting_owner"
        assert s.post(f"/builds/{bid1}/deploy").status_code == 200
        _, bid2 = s.propose_and_approve()
        st = s.wait_state(bid2)
        if st == "failed":
            pytest.fail(f"second build failed: {s.get(f'/builds/{bid2}').json()['error']}")
        assert s.post(f"/builds/{bid2}/deploy").status_code == 200
        yield s


class TestListTools:
    def test_both_tools_with_annotations(self, deployed):
        async def go():
            async with mcp_session(deployed.base) as c:
                return await c.list_tools()
        res = run(go())
        names = [t.name for t in res.tools]
        assert names == ["sum_store", "tiny_sum"]
        by = {t.name: t for t in res.tools}
        assert by["tiny_sum"].annotations.read_only_hint is True
        assert by["tiny_sum"].annotations.destructive_hint is False
        assert by["tiny_sum"].annotations.open_world_hint is False
        assert by["sum_store"].annotations.read_only_hint is False
        assert by["sum_store"].annotations.open_world_hint is True
        assert by["tiny_sum"].input_schema["properties"]["a"]["type"] == "number"
        assert by["tiny_sum"].description == "Add two numbers."

    def test_disabled_absent_and_re_enabled(self, deployed):
        assert deployed.put("/tools/tiny_sum", {"enabled": False}).status_code == 200

        async def go():
            async with mcp_session(deployed.base) as c:
                r1 = await c.list_tools()
                with pytest.raises(Exception) as ei:
                    await c.call_tool("tiny_sum", {"a": 1, "b": 1})
                return r1, ei.value
        res, err = run(go())
        assert "tiny_sum" not in [t.name for t in res.tools]
        assert "tiny_sum" in str(err)
        assert deployed.put("/tools/tiny_sum", {"enabled": True}).status_code == 200

    def test_retired_absent(self, deployed):
        assert deployed.delete("/tools/sum_store").status_code == 200

        async def go():
            async with mcp_session(deployed.base) as c:
                return await c.list_tools()
        res = run(go())
        assert [t.name for t in res.tools] == ["tiny_sum"]


class TestCallTool:
    def test_call_runs_in_runner(self, deployed):
        async def go():
            async with mcp_session(deployed.base) as c:
                return await c.call_tool("tiny_sum", {"a": 2, "b": 3})
        res = run(go())
        assert res.is_error is False
        assert json.loads(res.content[0].text) == {"sum": 5}

    def test_unknown_tool_errors(self, deployed):
        async def go():
            async with mcp_session(deployed.base) as c:
                with pytest.raises(Exception) as ei:
                    await c.call_tool("nope_no_tool", {})
                return ei.value
        assert "unknown" in str(run(go()))

    def test_runtime_failure_is_error_result(self, deployed):
        async def go():
            async with mcp_session(deployed.base) as c:
                return await c.call_tool("tiny_sum", {"a": "x"})
        res = run(go())
        assert res.is_error is True
        assert "KeyError" in res.content[0].text or "error" in res.content[0].text
        t = [x for x in deployed.get("/tools").json()["tools"]
             if x["manifest"]["name"] == "tiny_sum"][0]
        assert t["calls"] >= 1 and t["last_error"]


class TestAuthAndShape:
    def test_mcp_requires_bearer(self, deployed):
        r = requests.post(deployed.base + "/mcp", json={}, timeout=10)
        assert r.status_code == 401
        r2 = requests.get(deployed.base + "/health", timeout=10)
        assert r2.status_code == 200  # health stays open
