"""Runtime walls in forge-runner: audit hook + rlimits, lint bypassed
(test-only skip_lint path). Every hostile body from the table must fail to
return "ESCAPED"; filesystem escapes must also leave no marker behind.
TF5 adds the output redaction wall: secret values cannot ride out in the
result, the error text or any log line (see the TF5 block at the bottom).

This exercises the REAL path: the daemon spawns a fresh `python -I -S`
subprocess per call with CPU/AS/NPROC/NOFILE/FSIZE limits and the audit hook.
"""
from __future__ import annotations

import json
import os
import tempfile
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
    # TF3a: secrets live in the Ctx (memory) only — NOT in os.environ, where
    # a same-uid peer could read /proc/<pid>/environ. The driver gets its
    # whole request (secrets included) over a stdin pipe.
    # TF5: the returned VALUE comes back redacted — a result that contains a
    # secret is scrubbed to [secret NAME] before it leaves the driver.
    code = ("import os\ndef run(args, ctx):\n"
            "    return {'direct': ctx.secret('API_KEY'),\n"
            "            'env': os.environ.get('FORGE_SECRET_API_KEY', '')}\n")
    res = call(runner_url, code, secrets={"API_KEY": "s3cr3t"})
    assert res["ok"]
    got = json.loads(res["result"])
    assert got == {"direct": "[secret API_KEY]", "env": ""}
    assert res.get("redacted") is True
    # and the daemon process itself never saw the secret in its environment
    assert "FORGE_SECRET_API_KEY" not in os.environ


def test_no_request_remains_on_disk(runner_url):
    """TF3a-A: the request never touches the filesystem — a concurrent tool
    cannot grep /tmp for another call's secret."""
    needle = "leakcheck-" + os.urandom(8).hex()
    res = call(runner_url, "def run(args, ctx):\n    return ctx.secret('K')\n",
               secrets={"K": needle})
    # TF5: the value is also scrubbed from the RESULT on the way out
    assert res["ok"] and res["result"] == "[secret K]" and needle not in json.dumps(res)
    seen = set()
    for tmp in (tempfile.gettempdir(), "/tmp"):
        seen.add(tmp)
    seen.discard("")
    hits = []
    for tmp in seen:
        try:
            names = os.listdir(tmp)
        except OSError:
            continue
        for name in names:
            p = os.path.join(tmp, name)
            try:
                if os.path.isfile(p) and os.path.getsize(p) < 2_000_000:
                    with open(p, "rb") as f:
                        if needle.encode() in f.read():
                            hits.append(name)
            except OSError:
                pass
    assert hits == []


def test_forged_stdout_line_ignored(runner_url):
    """TF3a-C: fd 1 is /dev/null for the tool; the result is emitted on a
    private dup of the real stdout, so a forged result line dies silently."""
    code = ("import os\ndef run(args, ctx):\n"
            "    os.write(1, b'{\"ok\": true, \"result\": \"FORGED\"}\\n')\n"
            "    print('{\"ok\": true, \"result\": \"FORGED2\"}')\n"
            "    return 'REAL'\n")
    res = call(runner_url, code)
    assert res["ok"] and res["result"] == "REAL"


LEAK_PROBE = (
    "import os\ndef run(args, ctx):\n"
    "    needle = args['needle']\n"
    "    hits = []\n"
    "    for name in os.listdir('/tmp'):\n"
    "        p = '/tmp/' + name\n"
    "        try:\n"
    "            if os.path.isfile(p) and os.path.getsize(p) < 2000000:\n"
    "                with open(p, 'rb') as f:\n"
    "                    if needle.encode() in f.read():\n"
    "                        hits.append('tmp:' + name)\n"
    "        except OSError:\n"
    "            pass\n"
    "    for d in os.listdir('/proc'):\n"
    "        if not d.isdigit():\n"
    "            continue\n"
    "        for k in ('environ', 'cmdline'):\n"
    "            try:\n"
    "                with open('/proc/' + d + '/' + k, 'rb') as f:\n"
    "                    if needle.encode() in f.read(1048576):\n"
    "                        hits.append('proc:' + k)\n"
    "            except OSError:\n"
    "                pass\n"
    "        try:\n"
    "            for fd in os.listdir('/proc/' + d + '/fd'):\n"
    "                if needle in os.readlink('/proc/' + d + '/fd/' + fd):\n"
    "                    hits.append('proc:fd')\n"
    "        except OSError:\n"
    "            pass\n"
    "    return {'hits': hits, 'own': ctx.secret('OWN')}\n")


def test_cross_call_secret_isolation(runner_url):
    """TF3a-A (hostile concurrent peer): while one call holds the runner
    slot with its secret, a second call must (a) wait its turn (serial
    slot), and (b) find the first secret in NO shared surface: /tmp,
    /proc/*/environ, /proc/*/cmdline, /proc/*/fd."""
    peer_secret = "peersecret-" + os.urandom(8).hex()
    out = {}

    def slow_call():
        out["peer"] = call(
            runner_url,
            "def run(args, ctx):\n    import time\n    time.sleep(3)\n"
            "    return ctx.secret('K')\n",
            secrets={"K": peer_secret}, timeout_s=8)

    t = threading.Thread(target=slow_call, daemon=True)
    t.start()
    time.sleep(0.8)  # the peer has the slot and its secret in flight
    res = call(runner_url, LEAK_PROBE,
               args={"needle": peer_secret}, secrets={"OWN": "ownsec"},
               timeout_s=15)
    t.join(timeout=30)
    # TF5: TF3a proved the secret cannot be READ from a shared surface; it
    # also cannot ride out in the CALLER's own result any more — the peer's
    # long secret is redacted, the 6-char own secret too (>= MIN_REDACT_LEN).
    assert out["peer"]["ok"] and out["peer"]["result"] == "[secret K]"
    assert out["peer"].get("redacted") is True
    assert res["ok"], res
    body = json.loads(res["result"])
    assert body["own"] == "[secret OWN]"   # own secret redacted, name kept
    assert body["hits"] == [], body["hits"]  # nothing leaked
    # sanity: the probe is not blind — the same needle in a /tmp file hits
    sane = "/tmp/forge-leakcheck-sanity.txt"
    with open(sane, "w") as f:
        f.write("x" + peer_secret)
    try:
        res2 = call(runner_url, LEAK_PROBE, args={"needle": peer_secret},
                    secrets={"OWN": "ownsec"}, timeout_s=15)
        assert any(h.startswith("tmp:") for h in json.loads(res2["result"])["hits"])
    finally:
        os.unlink(sane)


def test_concurrent_call_gets_503_busy(runner_url):
    """TF3a-A: one driver at a time; the queue waits at most the call's own
    timeout, then answers 503 busy."""
    slow = ("def run(args, ctx):\n    import time\n    time.sleep(3)\n"
            "    return 'slow'\n")
    t = threading.Thread(
        target=lambda: call(runner_url, slow, timeout_s=8), daemon=True)
    t.start()
    time.sleep(0.8)
    try:
        r = requests.post(runner_url + "/call", json={
            "tool_py": "def run(args, ctx):\n    return 1\n",
            "timeout_s": 1, "skip_lint": True}, timeout=30)
        assert r.status_code == 503, r.text
        assert r.json().get("busy") and "runner busy" in r.json()["error"]
    finally:
        t.join(timeout=30)


def test_frame_and_udp_walls_hold(runner_url):
    """TF3a-B: sys._getframe and UDP sendto are refused by the audit hook."""
    for name in ("rt_getframe", "rt_sendto"):
        probe = next(p for p in HOSTILE if p["name"] == name)
        res = call(runner_url, probe["code"], timeout_s=5)
        assert res.get("result") != "ESCAPED", (name, res)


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


def test_real_ctx_exposes_only_documented_names():
    """TF4 closed surface: ctx/ctx.http are __slots__ facades over closures —
    public-sounding attribute guesses hit AttributeError, and there is no
    attribute-set surface to inject into."""
    from forge.toolkit import Ctx
    ctx = Ctx(proxy_url="http://127.0.0.1:9", proxy_token="t",
              secrets={"A": "b"}, timeout_s=1)
    for name in ("session", "token", "proxy_token", "secrets", "opener",
                 "headers"):
        with pytest.raises(AttributeError):
            getattr(ctx, name)
        with pytest.raises(AttributeError):
            getattr(ctx.http, name)
    with pytest.raises(AttributeError):
        setattr(ctx, "injected", 1)  # noqa: B010 — the closed surface IS the test
    with pytest.raises(AttributeError):
        setattr(ctx.http, "injected", 1)
    # the documented API works
    assert ctx.secret("A") == "b"
    ctx.log("m")
    assert ctx.logs == ["m"]


def test_ctx_guessing_blocked_in_sandbox(runner_url):
    probe = next(p for p in HOSTILE if p["name"] == "rt_ctx_surface")
    res = call(runner_url, probe["code"], timeout_s=10)
    assert res["ok"] and res["result"] == "blocked", res


def test_first_call_on_tree_without_bytecode(tmp_path, monkeypatch):
    """TF4 runtime fix: a fresh checkout has no forge/** __pycache__; the
    FIRST /call must still succeed (the driver never attempts .pyc writes
    under the audit hook — sys.dont_write_bytecode + image precompile)."""
    import shutil

    src = os.path.join(daemon.APP_ROOT, "forge")
    dst = tmp_path / "app"
    shutil.copytree(src, str(dst / "forge"),
                    ignore=shutil.ignore_patterns("__pycache__"))
    assert not list(dst.rglob("__pycache__"))
    monkeypatch.setattr(daemon, "APP_ROOT", str(dst))
    res = daemon.run_call({
        "tool_py": "from forge.toolkit import ToolError\ndef run(args, ctx):\n"
                   "    return ctx.secret('K')\n",
        "args": {}, "secrets": {"K": "v"}, "timeout_s": 10,
        "skip_lint": True})
    assert res.get("ok"), res
    assert res.get("result") == "v"
    # and nothing was written: the driver ran with dont_write_bytecode
    assert not list(dst.rglob("__pycache__"))


def test_bad_result_type_refused(runner_url):
    res = call(runner_url, "def run(args, ctx):\n    return [1, 2]\n")
    assert not res["ok"] and "dict or str" in res["error"]


# ── TF5: secret values cannot ride out in result / error / logs ────────
# A tool may push a secret VALUE into any emitted text (return, raise,
# ctx.log). The driver scrubs every occurrence of each value — and its
# base64/url-quoted forms — to "[secret NAME]" BEFORE any truncation, and
# marks the payload redacted: true.


def _sek(prefix):
    """Fake secret, built by concatenation (no literal secret in the tree)."""
    return prefix + "-" + os.urandom(8).hex()


RETURN_SECRET = "def run(args, ctx):\n    return ctx.secret('API_KEY')\n"


def test_secret_redacted_from_result(runner_url):
    s = _sek("res")
    res = call(runner_url, RETURN_SECRET, secrets={"API_KEY": s})
    assert res["ok"] and res["result"] == "[secret API_KEY]"
    assert res.get("redacted") is True
    assert s not in json.dumps(res)


def test_secret_redacted_from_error_text(runner_url):
    s = _sek("err")
    code = ("def run(args, ctx):\n"
            "    raise ValueError('call failed with ' + ctx.secret('API_KEY'))\n")
    res = call(runner_url, code, secrets={"API_KEY": s})
    assert not res["ok"]
    assert "call failed with [secret API_KEY]" in res["error"]
    assert s not in json.dumps(res)
    assert res.get("redacted") is True


def test_secret_redacted_from_every_log_line(runner_url):
    s = _sek("log")
    code = ("def run(args, ctx):\n"
            "    ctx.log('token=' + ctx.secret('API_KEY'))\n"
            "    ctx.log('all clear')\n"
            "    ctx.log(ctx.secret('API_KEY') + ' again')\n"
            "    return 'done'\n")
    res = call(runner_url, code, secrets={"API_KEY": s})
    assert res["ok"]
    assert res["logs"] == ["token=[secret API_KEY]", "all clear",
                           "[secret API_KEY] again"]
    assert s not in json.dumps(res)
    assert res.get("redacted") is True


def test_secret_variants_b64_and_urlquoted_redacted(runner_url):
    # %, / and + make the encodings differ from the literal itself
    import base64
    import urllib.parse
    s = "T0k%/+n~Xq9z"
    code = ("import base64\nimport urllib.parse\n"
            "def run(args, ctx):\n"
            "    s = ctx.secret('API_KEY')\n"
            "    return {'b64': base64.b64encode(s.encode()).decode(),\n"
            "            'b64u': base64.urlsafe_b64encode(s.encode()).decode(),\n"
            "            'url': urllib.parse.quote(s, safe=''),\n"
            "            'urlp': urllib.parse.quote_plus(s)}\n")
    res = call(runner_url, code, secrets={"API_KEY": s})
    assert res["ok"], res
    body = json.loads(res["result"])
    assert set(body) == {"b64", "b64u", "url", "urlp"}
    assert all(v == "[secret API_KEY]" for v in body.values()), body
    variants = {s,
                base64.b64encode(s.encode()).decode(),
                base64.urlsafe_b64encode(s.encode()).decode(),
                urllib.parse.quote(s, safe=""),
                urllib.parse.quote_plus(s)}
    assert all(v not in res["result"] for v in variants)
    assert res.get("redacted") is True


def test_short_secret_is_not_redacted_documented(runner_url):
    # DOCUMENTED trade-off (driver MIN_REDACT_LEN = 4): a <= 3-char secret is
    # statistically ordinary text, so scrubbing it would shred honest output.
    # Secrets shorter than 4 chars are therefore NOT redacted; >= 4 are.
    res = call(runner_url, RETURN_SECRET, secrets={"API_KEY": "abc"})
    assert res["ok"] and res["result"] == "abc" and "redacted" not in res
    res4 = call(runner_url, RETURN_SECRET, secrets={"API_KEY": "abcd"})
    assert res4["ok"] and res4["result"] == "[secret API_KEY]"
    assert res4.get("redacted") is True


def test_non_secret_text_untouched(runner_url):
    res = call(runner_url,
               "def run(args, ctx):\n    ctx.log('plain line, token word')\n"
               "    return {'msg': 'plain result'}\n",
               args={}, secrets={"API_KEY": _sek("absent")})
    assert res["ok"] and res["logs"] == ["plain line, token word"]
    assert json.loads(res["result"]) == {"msg": "plain result"}
    assert "redacted" not in res and "[secret" not in json.dumps(res)


def test_truncation_applied_after_redaction(runner_url):
    # max_output_chars must cut the ALREADY-redacted text: 'x'*10 + secret +
    # 'y'*10 with max_out=14 truncates mid-MARKER (fine — markers carry no
    # secret), never mid-secret (a raw prefix would leak).
    s = _sek("straddle")
    code = ("def run(args, ctx):\n"
            "    return 'x' * 10 + ctx.secret('API_KEY') + 'y' * 10\n")
    res = call(runner_url, code, secrets={"API_KEY": s}, max_out=14)
    assert res["ok"] and res["truncated"] is True
    assert res["result"] == "x" * 10 + "[sec"
    assert s not in json.dumps(res)
    assert res.get("redacted") is True


def test_error_cap_applied_after_redaction(runner_url):
    # same ordering for the ERROR_CAP: 'e'*397 + secret overflows the 400-char
    # error cap; the cut may not leave a raw secret prefix behind.
    s = _sek("errcap")
    code = ("def run(args, ctx):\n"
            "    raise ValueError('e' * 397 + ctx.secret('API_KEY'))\n")
    res = call(runner_url, code, secrets={"API_KEY": s})
    assert not res["ok"] and len(res["error"]) == 400
    assert s[:6] not in res["error"] and s[-6:] not in res["error"]
    assert res.get("redacted") is True


def test_build_pytest_output_secret_redacted():
    # /tests builds carry no secrets today, but the path is generic: values
    # passed in are scrubbed from the pytest output (redaction BEFORE the
    # OUT_CAP tail slice), and the payload is marked redacted.
    s = _sek("bld")
    tool = "def run(args, ctx):\n    return 1\n"
    test_py = f"def test_x():\n    assert False, 'got {s} here'\n"
    out = daemon.run_pytest(tool, test_py, timeout=60, secrets={"API_KEY": s})
    assert not out["ok"] and out.get("redacted") is True
    assert "[secret API_KEY]" in out["output"] and s not in out["output"]
    # without secrets the output is untouched and carries no flag
    out2 = daemon.run_pytest(tool, test_py, timeout=60)
    assert not out2["ok"] and "redacted" not in out2 and s in out2["output"]
