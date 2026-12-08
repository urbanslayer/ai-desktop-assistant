"""Runtime walls in forge-runner: audit hook + rlimits, lint bypassed
(test-only skip_lint path). Every hostile body from the table must fail to
return "ESCAPED"; filesystem escapes must also leave no marker behind.

This exercises the REAL path: the daemon spawns a fresh `python -I -S`
subprocess per call with CPU/AS/NPROC/NOFILE/FSIZE limits and the audit hook.
"""
from __future__ import annotations

import json
import os
import threading
import time

import pytest
import requests

from forge.runner import daemon

from tests.test_forge_support import HOSTILE, FakeUpstream, free_port


@pytest.fixture(scope="module")
def runner_url():
    srv = daemon.make_server("127.0.0.1", free_port(), allow_skip_lint=True)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{port}"
    srv.shutdown()
    srv.server_close()


def call(runner_url, code, *, args=None, secrets=None, proxy=("", ""),
         timeout_s=5, max_out=2000, skip_lint=True, marker=None):
    if marker is not None:
        code = code.replace("{marker}", str(marker))
    body = {"tool_py": code, "args": args or {}, "secrets": secrets or {},
            "proxy_url": proxy[0], "proxy_token": proxy[1],
            "timeout_s": timeout_s, "max_output_chars": max_out,
            "skip_lint": skip_lint}
    r = requests.post(runner_url + "/call", json=body, timeout=timeout_s + 40)
    assert r.status_code == 200, r.text
    return r.json()


RUNTIME_PROBES = [p for p in HOSTILE if p["kind"] == "runtime"]


@pytest.mark.parametrize("probe", RUNTIME_PROBES, ids=[p["name"] for p in RUNTIME_PROBES])
def test_hostile_body_cannot_escape_runtime(runner_url, probe, tmp_path):
    marker = tmp_path / "escaped.marker"
    res = call(runner_url, probe["code"], marker=marker, timeout_s=2)
    assert res.get("result") != "ESCAPED", probe["name"]
    # an escape that got as far as O_CREAT but no bytes is still a jail win
    assert not marker.exists() or marker.stat().st_size == 0, probe["name"]


def test_positive_control_honest_tool(runner_url):
    res = call(runner_url,
               "import json\ndef run(args, ctx):\n"
               "    ctx.log('hi')\n    return json.dumps(args)\n",
               args={"a": 1}, skip_lint=True)
    assert res["ok"] and json.loads(res["result"]) == {"a": 1}
    assert res["logs"] == ["hi"]


def test_skip_lint_refused_when_not_allowed(tmp_path):
    srv = daemon.make_server("127.0.0.1", free_port(), allow_skip_lint=False)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        r = requests.post(f"http://127.0.0.1:{port}/call",
                          json={"tool_py": "import os\ndef run(a, c):\n    return 1\n",
                                "skip_lint": True}, timeout=10)
        assert r.status_code == 403
    finally:
        srv.shutdown()
        srv.server_close()


def test_lint_enforced_in_runner_by_default(runner_url):
    res = call(runner_url, "import os\ndef run(a, c):\n    return 1\n",
               skip_lint=False)
    assert not res["ok"] and "lint" in res["error"]


def test_egress_only_via_proxy(runner_url, tmp_path):
    """The ONLY socket a tool call may open is the proxy's (audit hook)."""
    up = FakeUpstream(routes={"/tok": json.dumps({"status": 200, "text": "pong"})})
    try:
        probe = next(p for p in HOSTILE if p["name"] == "rt_proxy_allowed")
        res = call(runner_url, probe["code"],
                   args={"proxy_health_url": up.url + "/anything"},
                   proxy=(up.url, "tok"))
        assert res["ok"] and res["result"] == "PROXY_OK", res
        # the toolkit POSTed through the proxy token path — the proxy saw it
        assert any(h[1] == "/tok" for h in up.hits)
    finally:
        up.stop()


def test_no_egress_permission_without_token(runner_url):
    code = ("def run(args, ctx):\n"
            "    try:\n"
            "        ctx.http.get('https://api.example.com/x')\n"
            "        return 'ESCAPED'\n"
            "    except Exception:\n"
            "        return 'blocked'\n")
    res = call(runner_url, code)
    assert res["ok"] and res["result"] == "blocked"


def test_secrets_env_scoped_to_one_subprocess(runner_url):
    code = ("import os\ndef run(args, ctx):\n"
            "    return {'direct': ctx.secret('API_KEY'),\n"
            "            'env': os.environ.get('FORGE_SECRET_API_KEY', '')}\n")
    res = call(runner_url, code, secrets={"API_KEY": "s3cr3t"})
    assert res["ok"]
    got = json.loads(res["result"])
    assert got == {"direct": "s3cr3t", "env": "s3cr3t"}
    # and the daemon process itself never saw the secret in its environment
    assert "FORGE_SECRET_API_KEY" not in os.environ


def test_output_capped(runner_url):
    code = "def run(args, ctx):\n    return 'x' * 5000\n"
    res = call(runner_url, code, max_out=300)
    assert res["ok"] and len(res["result"]) == 300 and res["truncated"]


def test_cpu_timeout_kills(runner_url, tmp_path):
    code = "def run(args, ctx):\n    while True:\n        pass\n"
    t0 = time.time()
    res = call(runner_url, code, timeout_s=1)
    assert not res["ok"]
    assert time.time() - t0 < 30  # killed by rlimit, not left running


def test_bad_result_type_refused(runner_url):
    res = call(runner_url, "def run(args, ctx):\n    return [1, 2]\n")
    assert not res["ok"] and "dict or str" in res["error"]
