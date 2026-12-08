"""Admin surface: auth, status, config masking/merge, egress route, compose
contract shape, FakeCtx."""
from __future__ import annotations

import json

import pytest
import requests
import yaml

from forge.app.cloud import CloudReply, ScriptedCloud, ScriptedLocal
from forge.toolkit.testing import FakeCtx

from tests.test_forge_support import (CODE_OK, KEY, PLAN_OK, REVIEW_PASS,
                                      ForgeServer)


@pytest.fixture()
def srv(tmp_path):
    cloud = ScriptedCloud([PLAN_OK, REVIEW_PASS])
    with ForgeServer(tmp_path, cloud=cloud,
                     local=ScriptedLocal([CODE_OK])) as s:
        s.cloud_obj = cloud
        yield s


class TestAuth:
    def test_wrong_key_401(self, srv):
        r = requests.get(srv.base + "/proposals",
                         headers={"Authorization": "***"}, timeout=10)
        assert r.status_code == 401
        r2 = requests.get(srv.base + "/proposals", timeout=10)
        assert r2.status_code == 401

    def test_health_and_egress_are_public(self, srv):
        assert requests.get(srv.base + "/health", timeout=10).status_code == 200
        r = requests.post(srv.base + "/egress/nosuchtoken", json={}, timeout=10)
        assert r.status_code == 403 and "token" in r.json()["error"]

    def test_status_shape(self, srv):
        st = srv.get("/status").json()
        for k in ("backend", "backend_ready", "local_llm_ready", "tools_version",
                  "live_tools", "open_proposals", "builds_today",
                  "spend_month_usd", "caps", "queue"):
            assert k in st
        assert st["caps"]["open_proposals"] == 2
        assert st["backend"] == "claude-code"


class TestConfig:
    def test_secrets_masked(self, srv):
        r = srv.put("/config", {"claude_code": {"token": "tok-abc"}})
        assert r.status_code == 200
        cfg = r.json()["config"]
        assert cfg["claude_code"]["token"] == {"set": True}
        assert "tok-abc" not in r.text
        g = srv.get("/config").json()
        assert g["claude_code"]["token"] == {"set": True}

    def test_blank_unchanged_null_clears(self, srv):
        srv.put("/config", {"claude_code": {"token": "tok-abc"}})
        srv.put("/config", {"claude_code": {"token": "", "model": "opus"}})
        assert srv.svc.config()["claude_code"]["token"] == "tok-abc"
        assert srv.svc.config()["claude_code"]["model"] == "opus"
        srv.put("/config", {"claude_code": {"token": None}})
        assert srv.svc.config()["claude_code"]["token"] == ""

    def test_bad_caps_400(self, srv):
        assert srv.put("/config", {"caps": {"open_proposals": 0}}).status_code == 400
        assert srv.put("/config", {"caps": {"max_tools": 999}}).status_code == 400
        assert srv.put("/config", {"caps": {"bogus_cap": 1}}).status_code == 400
        assert srv.put("/config", {"backend": "gemini"}).status_code == 400
        assert srv.put("/config", {"openai": {"price_in": -1}}).status_code == 400

    def test_config_test_ok_and_error_scrubbed(self, tmp_path):
        cloud = ScriptedCloud([CloudReply({"ok": True})])
        with ForgeServer(tmp_path / "a", cloud=cloud,
                         local=ScriptedLocal([])) as s:
            r = s.post("/config/test")
            assert r.status_code == 200 and r.json()["ok"] is True
            assert r.json()["latency_ms"] >= 0

        class Bad:
            name, paid = "fake", True
            token = ""

            def complete(self, *a, **k):
                raise RuntimeError("boom")

        with ForgeServer(tmp_path / "b", cloud=None, local=None) as s2:
            s2.svc._cloud_override = Bad()
            r = s2.post("/config/test")
            assert r.json()["ok"] is False and "boom" in r.json()["error"]


class TestToolsApi:
    def test_tool_put_and_404s(self, srv):
        _, bid = srv.propose_and_approve()
        srv.wait_state(bid)
        srv.post(f"/builds/{bid}/deploy")
        assert srv.put("/tools/tiny_sum", {"enabled": False}).json()["enabled"] is False
        assert srv.put("/tools/tiny_sum", {"secrets": {"X": "1"}}).status_code == 400
        assert srv.put("/tools/nothing", {"enabled": True}).status_code == 404
        assert srv.delete("/tools/tiny_sum").status_code == 200
        assert srv.delete("/tools/tiny_sum").status_code == 404
        assert srv.get("/tools").json()["tools"] == []

    def test_secret_clear(self, srv):
        import copy
        import pathlib
        import tempfile
        plan = copy.deepcopy(PLAN_OK)
        plan["manifest"]["secrets"] = ["API_KEY"]
        srv2_cloud = ScriptedCloud([plan, REVIEW_PASS])
        with ForgeServer(pathlib.Path(tempfile.mkdtemp(prefix="forge-adm-x2-")),
                         cloud=srv2_cloud,
                         local=ScriptedLocal([CODE_OK])) as s:
            _, bid = s.propose_and_approve()
            s.wait_state(bid)
            s.put(f"/builds/{bid}/secrets", {"API_KEY": "abc"})
            s.post(f"/builds/{bid}/deploy")
            assert s.put("/tools/tiny_sum", {"secrets": {"API_KEY": None}}).status_code == 200
            t = s.get("/tools").json()["tools"][0]
            assert t["secrets"]["API_KEY"]["set"] is False


class TestProposalValidation:
    def test_400_shapes(self, srv):
        assert srv.post("/proposals", {"need": ""}).status_code == 400
        assert srv.post("/proposals", {"need": "x" * 401}).status_code == 400
        assert srv.post("/proposals", {"need": "ok"}).status_code == 201
        assert srv.get("/proposals/zz!").status_code == 400
        assert srv.get("/proposals/p999").status_code == 404
        assert srv.post("/builds/b999/deploy").status_code == 404
        assert srv.post("/proposals/p999/approve").status_code == 409


class TestComposeShape:
    """forge/compose.yaml keeps the sandbox contract (docs/TOOL_FORGE.md)."""

    def test_runner_hardening(self):
        import pathlib
        p = pathlib.Path(__file__).resolve().parent.parent / "forge" / "compose.yaml"
        doc = yaml.safe_load(p.read_text())
        runner = doc["services"]["forge-runner"]
        assert runner["read_only"] is True
        assert "/tmp" in runner["tmpfs"]
        assert runner["cap_drop"] == ["ALL"]
        assert "no-new-privileges:true" in runner["security_opt"]
        assert runner["pids_limit"] == 64
        assert runner["mem_limit"] in ("512m", "512M")
        assert "ports" not in runner
        assert runner["networks"] == ["forge-internal"]
        assert str(runner["user"]) == "10001:10001"
        nets = doc["networks"]
        assert nets["forge-internal"]["internal"] is True
        api = doc["services"]["forge-api"]
        assert api["environment"]["RIKO_FORGE_RUNNER_URL"] == "http://forge-runner:8100"
        assert "8006" in api["ports"][0]
        assert "riko-forge-data" in doc["volumes"]


class TestFakeCtx:
    def test_canned_responses(self):
        ctx = FakeCtx(responses={"https://x.test/a": {"status": 200, "text": "pong"},
                            "https://x.test/n": [{"status": 200, "text": "1"},
                                                 {"status": 201, "text": "2"}]},
                      secrets={"K": "v"})
        assert ctx.http.get("https://x.test/a").text == "pong"
        assert ctx.secret("K") == "v"
        assert ctx.http.get("https://x.test/n").text == "1"
        assert ctx.http.get("https://x.test/n").text == "2"
        with pytest.raises(AssertionError):
            ctx.http.get("https://unconfigured.test/")
        ctx.log("hello")
        assert ctx.logs == ["hello"]
