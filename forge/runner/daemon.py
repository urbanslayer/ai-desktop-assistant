"""forge-runner daemon: a tiny stdlib-HTTP sandbox API (no third-party deps).

Endpoints (internal docker network only; the runner holds no secrets at
rest — everything arrives per request):

  GET  /health  -> {ok, version}
  POST /lint    -> {code} -> {ok, error}
  POST /tests   -> {tool_py, test_py, pytest_timeout?} -> {ok, output(<=4000)}
                  lint first, then `pytest -q test_tool.py` with the proxy env
                  stripped (no egress during tests).
  POST /call    -> {tool_py, args, secrets, proxy_url, proxy_token, timeout_s,
                    max_output_chars} -> driver result {ok, result, logs, error}

``allow_skip_lint`` (RIKO_FORGE_ALLOW_FAKE=1 / tests) honours "skip_lint":
true so adversarial probes can reach the runtime wall with lint bypassed.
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

_HERE = os.path.dirname(os.path.abspath(__file__))
APP_ROOT = os.path.dirname(os.path.dirname(_HERE))  # repo/image root with forge/
sys.path.insert(0, APP_ROOT)

from forge.app.lint import LintError, lint_source  # noqa: E402

DEFAULT_PORT = 8100
TEST_TIMEOUT = 120
OUT_CAP = 4000


def run_lint(code: str) -> dict:
    try:
        lint_source(code)
        return {"ok": True, "error": ""}
    except LintError as exc:
        return {"ok": False, "error": str(exc)}


def run_pytest(tool_py: str, test_py: str, timeout: float = TEST_TIMEOUT) -> dict:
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
            timeout=max(5, min(float(timeout), TEST_TIMEOUT)))
        out = (proc.stdout + "\n" + proc.stderr)[-OUT_CAP:]
        return {"ok": proc.returncode == 0, "output": out,
                "returncode": proc.returncode}
    except subprocess.TimeoutExpired:
        return {"ok": False, "output": f"pytest timed out after {TEST_TIMEOUT}s"}
    except FileNotFoundError:
        return {"ok": False, "output": "pytest is not installed in the runner"}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def run_call(req: dict) -> dict:
    """One tool call in a fresh python -I -S subprocess (the driver)."""
    timeout = float(req.get("timeout_s") or 10)
    fd, job_path = tempfile.mkstemp(prefix="forge-job-",
                                    dir=tempfile.gettempdir())
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(req, f)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("FORGE_SECRET_", "RIKO_", "PYTHON"))}
        env["FORGE_JOB"] = job_path
        try:
            proc = subprocess.run(
                [sys.executable, "-I", "-S", os.path.join(_HERE, "driver.py"),
                 APP_ROOT],
                env=env, capture_output=True, text=True,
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
        os.unlink(job_path)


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
                return self._send(run_lint(str(req.get("code") or "")))
            if path == "/tests":
                if req.get("skip_lint") and not allow_skip_lint:
                    return self._send({"error": "skip_lint is test-only"}, 403)
                if not req.get("skip_lint"):
                    verdict = run_lint(str(req.get("tool_py") or ""))
                    if not verdict["ok"]:
                        return self._send({"ok": False,
                                           "output": f"lint: {verdict['error']}"[:OUT_CAP]})
                return self._send(run_pytest(str(req.get("tool_py") or ""),
                                             str(req.get("test_py") or ""),
                                             float(req.get("pytest_timeout")
                                                 or TEST_TIMEOUT)))
            if path == "/call":
                if req.get("skip_lint") and not allow_skip_lint:
                    return self._send({"error": "skip_lint is test-only"}, 403)
                if not req.get("skip_lint"):
                    verdict = run_lint(str(req.get("tool_py") or ""))
                    if not verdict["ok"]:
                        return self._send({"ok": False,
                                           "error": f"lint: {verdict['error']}"})
                return self._send(run_call(req))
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
    srv = make_server(host, port, allow_skip_lint=allow)
    print(f"forge-runner listening on {host}:{port} (app_root={APP_ROOT})",
          flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
