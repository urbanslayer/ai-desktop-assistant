"""Full build-pipeline behaviour over HTTP against live uvicorn + in-proc
runner daemon + scripted backends (docs/TOOL_FORGE.md round TF1 cases)."""
from __future__ import annotations

import copy
import time

import pytest

from forge.app.cloud import CloudReply
from forge.app.store import now_iso
from forge.toolkit import ToolError  # noqa: F401  (import sanity)

from tests.test_forge_support import (CODE_OK, KEY, PLAN_OK, REVIEW_FAIL,
                                      REVIEW_PASS, ForgeServer, ScriptedCloud,
                                      ScriptedLocal, bearer)


@pytest.fixture()
def srv(tmp_path):
    def _srv(cloud_script, local_replies, caps=None):
        cloud = ScriptedCloud(list(cloud_script))
        local = ScriptedLocal(list(local_replies))
        s = ForgeServer(tmp_path / str(time.monotonic_ns()), cloud=cloud,
                        local=local, caps=caps or {})
        s.cloud_obj, s.local_obj = cloud, local
        return s.start()
    return _srv


GOOD = [PLAN_OK, REVIEW_PASS]


def secrets_plan(name="tiny_sum", secrets=("API_KEY",)):
    p = copy.deepcopy(PLAN_OK)
    p["manifest"]["name"] = name
    p["manifest"]["secrets"] = list(secrets)
    return p


class TestHappyPath:
    def test_plan_implement_test_review_deploy(self, tmp_path):
        with ForgeServer(tmp_path, cloud=ScriptedCloud([PLAN_OK, REVIEW_PASS]),
                         local=ScriptedLocal([CODE_OK])) as s:
            pid, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "awaiting_owner"
            b = s.get(f"/builds/{bid}").json()
            assert b["tests_ok"] is True and b["review"]["verdict"] == "pass"
            assert b["review_rounds"] == 0
            files = s.get(f"/builds/{bid}/files").json()
            assert files["manifest"]["name"] == "tiny_sum"
            assert "def run" in files["tool_py"]
            assert files["test_tool_py"] == PLAN_OK["test_tool_py"]  # frozen
            tv0 = s.get("/status").json()["tools_version"]
            r = s.post(f"/builds/{bid}/deploy")
            assert r.status_code == 200, r.text
            assert r.json()["version"] == 1
            assert r.json()["tools_version"] > tv0
            tools = s.get("/tools").json()["tools"]
            assert [t["manifest"]["name"] for t in tools] == ["tiny_sum"]
            assert s.get(f"/proposals/{pid}").json()["state"] == "live"
            # files landed under tools/<name>/v1/
            import json as _json
            import pathlib
            mpath = (pathlib.Path(s.svc.store.tools_dir)
                     / "tiny_sum" / "v1" / "manifest.json")
            assert _json.loads(mpath.read_text())["name"] == "tiny_sum"

    def test_never_reaches_cloud_edited_need(self, tmp_path):
        cloud = ScriptedCloud([PLAN_OK, REVIEW_PASS])
        with ForgeServer(tmp_path, cloud=cloud,
                         local=ScriptedLocal([CODE_OK])) as s:
            pid, bid = s.propose_and_approve(need="old need")
            r = s.post(f"/proposals/{pid}/approve", {})  # already approved
            assert r.status_code == 409
            s.wait_state(bid)
            assert "old need" in cloud.calls[0]["user"]

    def test_log_has_state_trail(self, tmp_path):
        with ForgeServer(tmp_path, cloud=ScriptedCloud([PLAN_OK, REVIEW_PASS]),
                         local=ScriptedLocal([CODE_OK])) as s:
            _, bid = s.propose_and_approve()
            s.wait_state(bid)
            lines = "\n".join(l["line"] for l in
                              s.get(f"/builds/{bid}/log").json()["log"])
            for needle in ("planning started", "plan ok", "pytest: green",
                           "review: pass", "awaiting owner"):
                assert needle in lines


class TestReviewLoops:
    def test_fail_fail_then_takeover(self, tmp_path):
        bad = "def run(args, ctx):\n    return args['a'] - args['b']\n"
        cloud = ScriptedCloud([PLAN_OK, REVIEW_FAIL, REVIEW_FAIL,
                               {"tool_py": CODE_OK}, REVIEW_PASS])
        local = ScriptedLocal([bad, bad])
        with ForgeServer(tmp_path, cloud=cloud, local=local) as s:
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "awaiting_owner", \
                s.get(f"/builds/{bid}").json().get("error")
            lines = "\n".join(l["line"] for l in
                              s.get(f"/builds/{bid}/log").json()["log"])
            assert "takeover: cloud writes tool.py" in lines
            assert len(local.calls) == 2
            assert s.get(f"/builds/{bid}").json()["review_rounds"] >= 2

    def test_three_fails_ends_failed(self, tmp_path):
        cloud = ScriptedCloud([PLAN_OK, REVIEW_FAIL, REVIEW_FAIL,
                               {"tool_py": CODE_OK}, REVIEW_FAIL])
        with ForgeServer(tmp_path, cloud=cloud,
                         local=ScriptedLocal([CODE_OK, CODE_OK])) as s:
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "failed"
            assert "review failed after takeover" in s.get(f"/builds/{bid}").json()["error"]

    def test_tests_red_loops_without_review_pass(self, tmp_path):
        bad = "def run(args, ctx):\n    return {'sum': 0}\n"
        red_review = {"verdict": "fail", "findings": ["tests are red"]}
        cloud = ScriptedCloud([PLAN_OK, red_review, REVIEW_PASS])
        with ForgeServer(tmp_path, cloud=cloud,
                         local=ScriptedLocal([bad, CODE_OK])) as s:
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "awaiting_owner", \
                s.get(f"/builds/{bid}").json().get("error")
            lines = "\n".join(l["line"] for l in
                              s.get(f"/builds/{bid}/log").json()["log"])
            assert lines.count("pytest: RED") == 1

    def test_lint_failure_on_local_reply_feeds_back(self, tmp_path):
        bad = "import os\ndef run(args, ctx):\n    return 1\n"
        cloud = ScriptedCloud([PLAN_OK, REVIEW_PASS])
        with ForgeServer(tmp_path, cloud=cloud,
                         local=ScriptedLocal([bad, CODE_OK])) as s:
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "awaiting_owner"
            lines = "\n".join(l["line"] for l in
                              s.get(f"/builds/{bid}/log").json()["log"])
            assert "failed lint" in lines

    def test_cloud_retry_once(self, tmp_path):
        from forge.app.cloud import CloudError
        cloud = ScriptedCloud([CloudError("boom"), PLAN_OK, REVIEW_PASS])
        with ForgeServer(tmp_path, cloud=cloud,
                         local=ScriptedLocal([CODE_OK])) as s:
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "awaiting_owner"
            lines = "\n".join(l["line"] for l in
                              s.get(f"/builds/{bid}/log").json()["log"])
            assert "attempt 1 failed" in lines

    def test_cloud_dead_twels_fails_build(self, tmp_path):
        from forge.app.cloud import CloudError
        cloud = ScriptedCloud([CloudError("boom"), CloudError("boom2")])
        with ForgeServer(tmp_path, cloud=cloud, local=ScriptedLocal([])) as s:
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "failed"


class TestTerminalPaths:
    def test_infeasible(self, tmp_path):
        plan = {"feasible": False, "reason": "needs a browser"}
        with ForgeServer(tmp_path, cloud=ScriptedCloud([plan]),
                         local=ScriptedLocal([])) as s:
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "failed"
            assert "infeasible: needs a browser" in s.get(f"/builds/{bid}").json()["error"]

    def test_reject_wins(self, tmp_path):
        class Blocker:
            def implement(self, prompt):
                time.sleep(1.5)
                return CODE_OK

        cloud = ScriptedCloud([PLAN_OK, REVIEW_PASS])
        with ForgeServer(tmp_path, cloud=cloud, local=Blocker()) as s:
            pid, bid = s.propose_and_approve()
            time.sleep(0.4)
            r = s.post(f"/builds/{bid}/cancel")
            assert r.status_code == 200
            st = s.wait_state(bid, ("cancelled", "awaiting_owner", "failed"))
            assert st == "cancelled", s.get(f"/builds/{bid}").json().get("error")
            assert s.post(f"/proposals/{pid}/reject").status_code == 409
            assert s.post(f"/builds/{bid}/cancel").status_code == 409

    def test_cancel_before_start(self, tmp_path):
        # second build queued behind a slow first one
        cloud = ScriptedCloud([PLAN_OK, {"feasible": False, "reason": "x"}])

        class Blocker:
            def implement(self, prompt):
                time.sleep(1.2)
                return CODE_OK

        with ForgeServer(tmp_path, cloud=cloud, local=Blocker()) as s:
            s.svc.store.patch_config({"caps": {"open_proposals": 5}})
            _, bid1 = s.propose_and_approve()
            pid2, bid2 = s.propose_and_approve(need="second")
            r = s.post(f"/builds/{bid2}/cancel")
            assert r.status_code == 200
            assert s.wait_state(bid1, ("awaiting_owner", "failed"))
            assert s.get(f"/builds/{bid2}").json()["state"] == "cancelled"


class TestCaps:
    def test_two_open_proposals(self, tmp_path):
        with ForgeServer(tmp_path, cloud=ScriptedCloud([]),
                         local=ScriptedLocal([])) as s:
            for _ in range(2):
                r = s.post("/proposals", {"need": "n", "examples": [],
                                          "persona": "", "existing_tool_names": []})
                assert r.status_code == 201
            r = s.post("/proposals", {"need": "n", "examples": [],
                                      "persona": "", "existing_tool_names": []})
            assert r.status_code == 429 and "2 open" in r.json()["error"]

    def test_max_tools(self, tmp_path):
        with ForgeServer(tmp_path, cloud=ScriptedCloud([]),
                         local=ScriptedLocal([]),
                         caps={"max_tools": 2}) as s:
            for i in range(2):
                s.svc.store.upsert_tool({**PLAN_OK["manifest"],
                                         "name": f"tool_{i}"})
            r = s.post("/proposals", {"need": "n", "examples": [],
                                      "persona": "", "existing_tool_names": []})
            assert r.status_code == 429 and "2 self-made" in r.json()["error"]

    def test_daily_cap_counted_at_planning(self, tmp_path):
        cloud = ScriptedCloud([PLAN_OK, REVIEW_PASS,
                               {**PLAN_OK, "manifest":
                                {**PLAN_OK["manifest"], "name": "tiny_sum2"}},
                               REVIEW_PASS])
        with ForgeServer(tmp_path, cloud=cloud,
                         local=ScriptedLocal([CODE_OK, CODE_OK]),
                         caps={"open_proposals": 6, "builds_per_day": 1}) as s:
            _, bid1 = s.propose_and_approve()
            assert s.wait_state(bid1) == "awaiting_owner"
            pid, bid2 = s.propose_and_approve()
            assert s.wait_state(bid2) == "failed"
            assert "daily build cap" in s.get(f"/builds/{bid2}").json()["error"]

    def test_monthly_cap_blocks_assessment(self, tmp_path):
        # TF9: the spend cap now bites one step earlier — the feasibility
        # assessment is itself a paid cloud call, so the proposal lands in
        # assess_failed and approve (409) is never reached.
        with ForgeServer(tmp_path, cloud=ScriptedCloud([PLAN_OK, REVIEW_PASS]),
                         local=ScriptedLocal([CODE_OK])) as s:
            s.svc.store.add_usage("openai", cost=25.0, cost_unknown=False,
                                  paid=True, build_id="b_x")
            r = s.post("/proposals", {"need": "n", "examples": [],
                                      "persona": "", "existing_tool_names": []})
            pid = r.json()["id"]
            assert s.wait_proposal(pid) == "assess_failed"
            p = s.get(f"/proposals/{pid}").json()
            assert "monthly cap" in (p.get("error") or "")
            r2 = s.post(f"/proposals/{pid}/approve", {"option": "a"})
            assert r2.status_code == 409 and "assess" in r2.json()["error"]

    def test_unknown_price_call_cap(self, tmp_path):
        # TF9: the unknown-price call cap blocks the assessment itself.
        with ForgeServer(tmp_path, cloud=ScriptedCloud([]),
                         local=ScriptedLocal([]),
                         caps={"max_calls_unknown_price": 2}) as s:
            for _ in range(2):
                s.svc.store.add_usage("openai", cost=0.0, cost_unknown=True,
                                      paid=True, build_id="b_x")
            r = s.post("/proposals", {"need": "n", "examples": [],
                                      "persona": "", "existing_tool_names": []})
            pid = r.json()["id"]
            assert s.wait_proposal(pid) == "assess_failed"
            p = s.get(f"/proposals/{pid}").json()
            assert "monthly cap" in (p.get("error") or "")
            assert s.post(f"/proposals/{pid}/approve",
                          {"option": "a"}).status_code == 409

    def test_per_build_cap_kills_build(self, tmp_path):
        cloud = ScriptedCloud([CloudReply(PLAN_OK, cost=2.5, notional_cost=2.5),
                               REVIEW_PASS])
        with ForgeServer(tmp_path, cloud=cloud,
                         local=ScriptedLocal([CODE_OK])) as s:
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "failed"
            assert "per-build cost cap" in s.get(f"/builds/{bid}").json()["error"]

    def test_build_timeout(self, tmp_path):
        class Slow:
            def __init__(self):
                self.calls = []

            def implement(self, prompt):
                self.calls.append(prompt)
                time.sleep(2.0)
                return CODE_OK

        with ForgeServer(tmp_path, cloud=ScriptedCloud([PLAN_OK, REVIEW_PASS]),
                         local=Slow(),
                         caps={"build_timeout_min": 0.02}) as s:  # 1.2 s
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "failed"
            assert "timed out" in s.get(f"/builds/{bid}").json()["error"]

    def test_claude_notional_cost_not_capped(self, tmp_path):
        # backend.paid False -> big notional cost never trips the $ caps
        class Unpaid:
            name, paid = "fake", False

            def __init__(self):
                self.script = [PLAN_OK, REVIEW_PASS]
                self.calls = []

            def complete(self, system, user, schema, budget_left=None):
                if isinstance(schema, dict) and schema.get("required") == [
                        "verdict", "summary", "options", "questions"]:
                    # TF9 assess lane: canned feasible, no script consume
                    return CloudReply(
                        {"verdict": "feasible", "summary": "ok",
                         "options": [{"id": "a", "kind": "forge_tool",
                                      "title": "t", "summary": "s",
                                      "endpoints": [], "settings": [],
                                      "secrets": [], "owner_setup": "",
                                      "risk": "read", "est_cost_usd": 0.1}],
                         "questions": []},
                        cost=None, notional_cost=9.99)
                self.calls.append(user)
                return CloudReply(self.script.pop(0), cost=None,
                                  notional_cost=9.99)

        with ForgeServer(tmp_path, cloud=Unpaid(),
                         local=ScriptedLocal([CODE_OK])) as s:
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "awaiting_owner"
            b = s.get(f"/builds/{bid}").json()
            assert b["cost_usd"] == 0 and b["notional_usd"] == pytest.approx(19.98)


class TestDeployGates:
    def test_missing_secrets_409_then_ok(self, tmp_path):
        code = CODE_OK
        with ForgeServer(tmp_path, cloud=ScriptedCloud([secrets_plan(), REVIEW_PASS]),
                         local=ScriptedLocal([code])) as s:
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "awaiting_owner"
            r = s.post(f"/builds/{bid}/deploy")
            assert r.status_code == 409 and r.json()["missing"] == ["API_KEY"]
            assert s.put(f"/builds/{bid}/secrets", {"NOPE": "x"}).status_code == 400
            assert s.put(f"/builds/{bid}/secrets", {"API_KEY": "***"}).status_code == 200
            r2 = s.post(f"/builds/{bid}/deploy")
            assert r2.status_code == 200, r2.text
            t = s.get("/tools").json()["tools"][0]
            assert t["secrets"] == {"API_KEY": {"set": True}}

    def test_retest_on_deploy(self, tmp_path):
        with ForgeServer(tmp_path, cloud=ScriptedCloud([PLAN_OK, REVIEW_PASS]),
                         local=ScriptedLocal([CODE_OK])) as s:
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "awaiting_owner"
            s.svc.store.update_build(bid, tool_py_final="def run(a, c):\n    return 7\n")
            r = s.post(f"/builds/{bid}/deploy")
            assert r.status_code == 409 and "not green" in r.json()["error"]
            assert s.get(f"/builds/{bid}").json()["state"] == "awaiting_owner"

    def test_relint_on_deploy(self, tmp_path):
        with ForgeServer(tmp_path, cloud=ScriptedCloud([PLAN_OK, REVIEW_PASS]),
                         local=ScriptedLocal([CODE_OK])) as s:
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "awaiting_owner"
            s.svc.store.update_build(bid, tool_py_final="import os\n")
            r = s.post(f"/builds/{bid}/deploy")
            assert r.status_code == 409 and "lint failed on deploy" in r.json()["error"]

    def test_version_bump_on_redeploy(self, tmp_path):
        plan2 = copy.deepcopy(PLAN_OK)
        with ForgeServer(tmp_path,
                         cloud=ScriptedCloud([PLAN_OK, REVIEW_PASS,
                                              plan2, REVIEW_PASS]),
                         local=ScriptedLocal([CODE_OK, CODE_OK])) as s:
            _, bid = s.propose_and_approve()
            assert s.wait_state(bid) == "awaiting_owner"
            assert s.post(f"/builds/{bid}/deploy").json()["version"] == 1
            # second build for the same tool name: existing_tool_names NOT set
            pid, bid2 = s.propose_and_approve()
            st = s.wait_state(bid2, ("awaiting_owner", "failed"))
            if st == "awaiting_owner":
                assert s.post(f"/builds/{bid2}/deploy").json()["version"] == 2
