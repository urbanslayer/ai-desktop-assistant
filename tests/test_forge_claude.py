"""claude-code backend: pinned argv, token hygiene, envelope parsing.

The real CLI is NEVER run here (it would spend the owner's subscription).
The JSON envelope fixture below is CONTRACT-BUILT from `claude --help` facts
captured on the host for @anthropic-ai/claude-code 2.1.3xx
(--output-format json envelope fields + --json-schema structured_output);
marked in TF1 notes: the reviewer re-probes it against one live call.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess as sp

import pytest

from forge.app import cloud
from forge.app.cloud import CLAUDE_CLI, ClaudeCodeBackend, CloudReply
from forge.app.cloud import claude_argv

# contract-built envelope (documented fields of `claude -p --output-format
# json --json-schema …`):
ENVELOPE_OK = {
    "type": "result", "subtype": "success", "is_error": False,
    "duration_ms": 5123, "duration_api_ms": 4890, "num_turns": 1,
    "result": "done", "session_id": "c0ffee00-beef",
    "total_cost_usd": 0.0421,
    "usage": {"input_tokens": 1200, "output_tokens": 340,
              "cache_read_input_tokens": 0},
    "structured_output": {"verdict": "pass", "findings": [],
                          "risk_notes": "", "host_justification": ""},
}
SCHEMA = {
    "type": "object",
    "properties": {"verdict": {"type": "string", "enum": ["pass", "fail"]},
                   "findings": {"type": "array", "items": {"type": "string"}},
                   "risk_notes": {"type": "string"},
                   "host_justification": {"type": "string"}},
    "required": ["verdict", "findings", "risk_notes"],
}

KEYSTR = "cla" + "ude-oau" + "th-LONGfakevalue-nogitpush"


class FakeProc:
    def __init__(self, out="", err="", rc=0):
        self.stdout, self.stderr, self.returncode = out, err, rc


def backend_with(proc, capture: dict):
    def runner(argv, prompt, env, cwd, timeout):
        capture.update(argv=argv, prompt=prompt, env=env, cwd=cwd,
                       timeout=timeout)
        return proc
    return ClaudeCodeBackend(KEYSTR, runner=runner)


def one(proc, budget=1.5):
    cap: dict = {}
    b = backend_with(proc, cap)
    reply = b.complete("SYS", "USER", SCHEMA, budget_left=budget)
    return reply, cap


class TestArgvPinned:
    def test_exact_argv(self):
        argv = claude_argv(SCHEMA, "sonnet", 1.5)
        assert argv[0] == CLAUDE_CLI
        assert argv[1:] == ["-p", "--output-format", "json", "--json-schema",
                            json.dumps(SCHEMA, separators=(",", ":")),
                            "--tools", "", "--strict-mcp-config",
                            "--no-session-persistence", "--model", "sonnet",
                            "--max-budget-usd", "1.5000"], \
            "argv shape is a contract: change deliberately"

    def test_no_budget_flag_when_none(self):
        assert "--max-budget-usd" not in claude_argv(SCHEMA, "sonnet", None)

    def test_prompt_on_stdin_channel(self):
        _, cap = one(FakeProc(out=json.dumps(ENVELOPE_OK)))
        assert "SYS" in cap["prompt"] and "USER" in cap["prompt"]
        assert "SYS" not in " ".join(cap["argv"])


class TestTokenHygiene:
    def test_token_only_in_subprocess_env(self):
        _, cap = one(FakeProc(out=json.dumps(ENVELOPE_OK)))
        assert cap["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == KEYSTR
        assert set(cap["env"]) == {"PATH", "HOME", "CLAUDE_CODE_OAUTH_TOKEN"}
        assert cap["env"]["HOME"] != os.path.expanduser("~")
        assert os.path.isabs(cap["cwd"]) and "forge-claude-cwd-" in cap["cwd"]
        assert not os.path.exists(cap["cwd"])  # throwaway dir removed

    def test_env_carries_no_ambient_secrets(self):
        os.environ["UNRELATED_SECRET_X"] = "v"
        _, cap = one(FakeProc(out=json.dumps(ENVELOPE_OK)))
        assert "UNRELATED_SECRET_X" not in cap["env"]
        assert "RIKO_FORGE_KEY" not in cap["env"]

    def test_token_scrubbed_from_errors(self):
        proc = FakeProc(out="", err=f"auth failed for {KEYSTR}", rc=1)
        with pytest.raises(Exception) as ei:
            one(proc)
        assert KEYSTR not in str(ei.value) and "auth failed" in str(ei.value)

    def test_token_never_logged(self, caplog):
        with caplog.at_level(logging.DEBUG):
            one(FakeProc(out=json.dumps(ENVELOPE_OK)))
        assert KEYSTR not in caplog.text

    def test_missing_token_raises(self):
        b = ClaudeCodeBackend("")
        with pytest.raises(Exception, match="token"):
            b.complete("p", "s", SCHEMA, None)


class TestEnvelope:
    def test_success_reply(self):
        reply, _ = one(FakeProc(out=json.dumps(ENVELOPE_OK)))
        assert isinstance(reply, CloudReply)
        assert reply.data == ENVELOPE_OK["structured_output"]
        assert reply.cost is None          # subscription: nothing billable
        assert reply.notional_cost == pytest.approx(0.0421)

    def test_is_error_raises(self):
        env = dict(ENVELOPE_OK, is_error=True)
        with pytest.raises(Exception, match="subtype"):
            one(FakeProc(out=json.dumps(env)))

    def test_nonzero_rc(self):
        with pytest.raises(Exception, match="exited 2"):
            one(FakeProc(out=json.dumps(ENVELOPE_OK), rc=2))

    def test_non_json_output(self):
        with pytest.raises(Exception, match="non-JSON"):
            one(FakeProc(out="i am not json"))

    def test_result_json_fallback(self):
        env = dict(ENVELOPE_OK)
        env.pop("structured_output")
        env["result"] = json.dumps(ENVELOPE_OK["structured_output"])
        reply, _ = one(FakeProc(out=json.dumps(env)))
        assert reply.data["verdict"] == "pass"

    def test_schema_validation_of_reply(self):
        env = json.loads(json.dumps(ENVELOPE_OK))
        env["structured_output"]["verdict"] = "maybe"
        with pytest.raises(Exception, match="enum"):
            one(FakeProc(out=json.dumps(env)))

    def test_no_structured_output_at_all(self):
        env = dict(ENVELOPE_OK)
        env.pop("structured_output")
        with pytest.raises(Exception, match="structured_output"):
            one(FakeProc(out=json.dumps(env)))

    def test_garbage_cost_is_zero(self):
        env = dict(ENVELOPE_OK, total_cost_usd="lots")
        reply, _ = one(FakeProc(out=json.dumps(env)))
        assert reply.notional_cost == 0.0

    def test_timeout_maps_to_cloud_error(self):
        def boom(argv, prompt, env, cwd, timeout):
            raise sp.TimeoutExpired(cmd="claude", timeout=timeout)
        b = ClaudeCodeBackend(KEYSTR, runner=boom)
        with pytest.raises(Exception):
            b.complete("p", "s", SCHEMA, 1.0)

    def test_name_and_paid_flag(self):
        b = ClaudeCodeBackend(KEYSTR)
        assert b.name == "claude-code" and b.paid is False
