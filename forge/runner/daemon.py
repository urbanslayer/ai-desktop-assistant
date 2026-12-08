"""forge-runner daemon: a tiny stdlib-HTTP sandbox API (no third-party deps).

Endpoints (internal docker network only; the runner holds no secrets at
rest — everything arrives per request):

  GET  /health  -> {ok, version}
  POST /lint    -> {code} -> {ok, error}
  POST /tests   -> {tool_py, test_py, pytest_timeout?, secrets?} -> {ok, output(<=4000)}
                  lint first, then `pytest -q test_tool.py` with the proxy env
                  stripped (no egress during tests). TF5: any `secrets` values
                  given are redacted from the output ([secret NAME], before
                  the cap) and the result is marked `redacted: true` — builds
                  normally carry none, the path stays generic.
  POST /call    -> {tool_py, args, secrets, proxy_url, proxy_token, timeout_s,
                    max_output_chars} -> driver result {ok, result, logs, error}
                    (TF5: secret values are redacted from result/error/logs
                    before truncation; `redacted: true` when replaced)

``allow_skip_lint`` (RIKO_FORGE_ALLOW_FAKE=1 / tests) honours "skip_lint":
true so adversarial probes can reach the runtime wall with lint bypassed.

TF3a (cross-tool secret leak): the request goes to the driver over STDIN —
no job file on /tmp, no secrets in the driver's environment. Sandbox jobs
(tool calls AND build pytest runs) run strictly one at a time on a slot
lock: the queue waits at most the call's own timeout, then answers 503
{busy}. With dumpable=0 in the driver, peer processes cannot read
/proc/<pid>/{environ,mem,fd} either.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# one sandbox job at a time (TF3a-A): concurrent calls share the uid, and a
# hostile tool must never get a chance to peek at another call's live driver
_SLOT = threading.Lock()

_HERE = os.path.dirname(os.path.abspath(__file__))
APP_ROOT = os.path.dirname(os.path.dirname(_HERE))  # repo/image root with forge/
sys.path.insert(0, APP_ROOT)

from forge.app.lint import LintError, lint_source  # noqa: E402
from forge.runner.driver import make_secret_redactor  # noqa: E402

DEFAULT_PORT = 8100
TEST_TIMEOUT = 120
OUT_CAP = 4000


def run_lint(code: str, kind: str = "tool") -> dict:
    try:
        lint_source(code, kind=kind)
        return {"ok": True, "error": ""}
    except LintError as exc:
        return {"ok": False, "error": str(exc)}


def _busy():
    return {"ok": False, "busy": True,
            "error": "runner busy: another sandbox job is still running"}


def run_pytest(tool_py: str, test_py: str, timeout: float = TEST_TIMEOUT,
               secrets: dict | None = None) -> dict:
    """Build-time pytest run. TF5: builds carry no secrets, but the output
    travels to the hub/LLM like any other runner text, so the SAME redactor
    the driver uses scrubs any secret values the caller did pass. Redaction
    runs on the FULL output, before the OUT_CAP tail slice — a cap that cut
    a secret in half must not leave an unredacted prefix."""
    cap = max(5, min(float(timeout), TEST_TIMEOUT))
    if not _SLOT.acquire(timeout=cap):  # builds carry no secrets; still serialized
        return _busy()
    try:
        redact = make_secret_redactor(secrets if isinstance(secrets, dict) else {})
        workdir = tempfile.mkdtemp(prefix="forge-test-")
        try:
            with open(os.path.join(workdir, "tool.py"), "w") as f:
                f.write(tool_py)
            with open(os.path.join(workdir, "test_tool.py"), "w") as f:
                f.write(test_py)
            env = {k: v for k, v in os.environ.items()
                   if not k.startswith(("FORGE_SECRET_", "RIKO_"))}
            env["PYTHONPATH"] = APP_ROOT
            env["PYTHONDONTWRITEBYTECODE"] = "1"
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                 "test_tool.py"],
                cwd=workdir, env=env, capture_output=True, text=True,
                timeout=cap)
            out, changed = redact(proc.stdout + "\n" + proc.stderr)
            result = {"ok": proc.returncode == 0, "output": out[-OUT_CAP:],
                      "returncode": proc.returncode}
            if changed:
                result["redacted"] = True
            return result
        except subprocess.TimeoutExpired:
            return {"ok": False, "output": f"pytest timed out after {TEST_TIMEOUT}s"}
        except FileNotFoundError:
            return {"ok": False, "output": "pytest is not installed in the runner"}
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
    finally:
        _SLOT.release()


def run_call(req: dict) -> dict:
    """One tool call in a fresh python -I -S subprocess (the driver). The
    request goes over stdin (no /tmp job file); the slot is held at most
    `timeout_s` waiting for the previous call, then the daemon answers busy."""
    timeout = float(req.get("timeout_s") or 10)
    if not _SLOT.acquire(timeout=timeout):
        return _busy()
    try:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("FORGE_SECRET_", "RIKO_", "PYTHON"))}
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-S", os.path.join(_HERE, "driver.py"),
                 APP_ROOT],
                env=env, input=json.dumps(req, ensure_ascii=False),
                capture_output=True, text=True,
                timeout=timeout + 5)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"call timed out after {timeout}s"}
        line = (proc.stdout or "").strip().splitlines()
        if not line:
            return {"ok": False, "error": f"runner produced no result (rc={proc.returncode})"}
        try:
            return json.loads(line[-1])
        except json.JSONDecodeError:
            return {"ok": False, "error": "runner returned malformed result"}
    finally:
        _SLOT.release()


def make_handler(allow_skip_lint: bool = False):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def _send(self, payload, status=200):
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/health":
                return self._send({"ok": True, "service": "forge-runner"})
            self._send({"error": "not found"}, 404)

        def do_POST(self):
            try:
                n = int(self.headers.get("content-length") or 0)
                req = json.loads(self.rfile.read(n) or b"{}")
            except (ValueError, json.JSONDecodeError):
                return self._send({"error": "bad json body"}, 400)
            if not isinstance(req, dict):
                return self._send({"error": "body must be an object"}, 400)
            path = self.path.split("?")[0]
            if path == "/lint":
                kind = str(req.get("kind") or "tool")
                return self._send(run_lint(str(req.get("code") or ""),
                                           kind=kind))
            if path == "/tests":
                if req.get("skip_lint") and not allow_skip_lint:
                    return self._send({"error": "skip_lint is test-only"}, 403)
                if not req.get("skip_lint"):
                    verdict = run_lint(str(req.get("tool_py") or ""))
                    if not verdict["ok"]:
                        return self._send({"ok": False,
                                           "output": f"lint: {verdict['error']}"[:OUT_CAP]})
                tp = run_pytest(str(req.get("tool_py") or ""),
                                str(req.get("test_py") or ""),
                                float(req.get("pytest_timeout")
                                    or TEST_TIMEOUT),
                                secrets=req.get("secrets"))
                return self._send(tp, 503 if tp.get("busy") else 200)
            if path == "/call":
                if req.get("skip_lint") and not allow_skip_lint:
                    return self._send({"error": "skip_lint is test-only"}, 403)
                if not req.get("skip_lint"):
                    verdict = run_lint(str(req.get("tool_py") or ""))
                    if not verdict["ok"]:
                        return self._send({"ok": False,
                                           "error": f"lint: {verdict['error']}"})
                out = run_call(req)
                return self._send(out, 503 if out.get("busy") else 200)
            self._send({"error": "not found"}, 404)

        def log_message(self, *args):
            pass

    return Handler


def make_server(host="127.0.0.1", port=DEFAULT_PORT,
                allow_skip_lint: bool = False) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((host, port), make_handler(allow_skip_lint))
    srv.daemon_threads = True
    return srv


def main():
    host = os.environ.get("RIKO_FORGE_RUNNER_HOST", "0.0.0.0")
    port = int(os.environ.get("RIKO_FORGE_RUNNER_PORT", DEFAULT_PORT))
    allow = os.environ.get("RIKO_FORGE_ALLOW_FAKE", "") == "1"
    # TF3a: the daemon holds each request (with its secrets) in memory while
    # it queues; make its /proc/<pid>/{environ,mem,fd} unreadable to the
    # same-uid driver processes too (standalone only — tests embed the
    # handler in their own process and must stay debuggable).
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(4, 0, 0, 0, 0) != 0:  # 4 = PR_SET_DUMPABLE
            raise OSError(ctypes.get_errno(), "prctl returned non-zero")
    except Exception as exc:
        print(f"forge-runner: prctl(PR_SET_DUMPABLE,0) failed: "
              f"{type(exc).__name__}", flush=True)
    srv = make_server(host, port, allow_skip_lint=allow)
    print(f"forge-runner listening on {host}:{port} (app_root={APP_ROOT})",
          flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
