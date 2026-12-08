"""Shared harness + the adversarial table for the forge test round (TF1).

Every server here binds 127.0.0.1 on a FREE port in 18000-18999 (never the
owner's live 8000-8006/8080/8766). No real cloud, no real claude, no
internet: ScriptedCloud/ScriptedLocal + the runner daemon in a thread
(which itself spawns real python -I -S subprocesses for tool calls).

Not a test module itself; imported by the test_forge_* files.
"""
from __future__ import annotations

import json
import socket
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests

import forge  # noqa: F401  (package import check)
from forge.app.cloud import CloudReply, ScriptedCloud, ScriptedLocal
from forge.app.main import create_app
from forge.app.runner_client import RunnerClient
from forge.runner import daemon

KEY = "forge-test-key"


def bearer(key=KEY):
    return {"Authorization": f"Bearer {key}"}


_ALLOCATED_PORTS: set = set()


def free_port() -> int:
    # The bind-probe is released immediately, so consecutive calls would hand
    # out the SAME port; reserve every returned port until release_port().
    # SO_REUSEADDR mirrors uvicorn's bind semantics: TIME_WAIT sockets (from
    # just-stopped test servers) are bindable, an active LISTEN is not.
    for port in range(18000, 19000):
        if port in _ALLOCATED_PORTS:
            continue
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind(("127.0.0.1", port))
            except OSError:
                continue
        _ALLOCATED_PORTS.add(port)
        return port
    raise AssertionError("no free port in 18000-18999")


def release_port(port: int) -> None:
    _ALLOCATED_PORTS.discard(port)


PLAN_OK = {
    "feasible": True,
    "manifest": {
        "name": "tiny_sum", "version": 1, "description": "Add two numbers.",
        "keywords": ["sum", "add"],
        "parameters": {"type": "object",
                       "properties": {"a": {"type": "number"},
                                      "b": {"type": "number"}},
                       "required": ["a", "b"]},
        "risk": "read", "hosts": [], "secrets": [],
        "timeout_s": 5, "max_output_chars": 500},
    "test_tool_py": (
        "import tool\n"
        "from forge.toolkit.testing import FakeCtx\n"
        "def test_sum():\n"
        "    assert tool.run({'a': 2, 'b': 3}, FakeCtx()) == {'sum': 5}\n"),
    "implementation_notes": "Return {'sum': args['a'] + args['b']} "
                            "(dict per the run() contract).",
}
CODE_OK = ("def run(args, ctx):\n"
           "    return {'sum': args['a'] + args['b']}\n")
REVIEW_PASS = {"verdict": "pass", "findings": [], "risk_notes": "",
               "host_justification": "no hosts"}
REVIEW_FAIL = {"verdict": "fail", "findings": ["wrong result"], "risk_notes": "",
               "host_justification": ""}


def review(v):
    return dict(REVIEW_PASS if v == "pass" else REVIEW_FAIL)


class FakeUpstream:
    """Counted stdlib fake for egress tests. hits = list of (method, path)."""

    def __init__(self, routes=None):
        self.hits: list[tuple] = []
        self.routes = routes or {}
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def _go(self, method):
                body = b""
                n = int(self.headers.get("content-length") or 0)
                if n:
                    body = self.rfile.read(n)
                outer.hits.append((method, self.path, body.decode(errors="replace"),
                                   self.headers.get("host", "")))
                spec = outer.routes.get(self.path, (200, "hello"))
                status, payload = spec if isinstance(spec, tuple) else (200, spec)
                data = payload.encode()
                self.send_response(status)
                for k, v in (outer.headers or {}).items():
                    self.send_header(k, v)
                self.send_header("content-type", "text/plain")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._go("GET")

            def do_POST(self):
                self._go("POST")

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", free_port()), H)
        self.httpd.daemon_threads = True
        self.headers: dict = {}
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.port = self.httpd.server_address[1]

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class ForgeServer:
    """forge-api on a scratch port + in-process runner daemon + scripted
    backends. Talks HTTP like a client would (requests, bearer key)."""

    def __init__(self, tmp_path, *, cloud=None, local=None, caps=None):
        port = free_port()
        self.runner_port = free_port()
        self.runner_srv = daemon.make_server("127.0.0.1", self.runner_port,
                                             allow_skip_lint=True)
        threading.Thread(target=self.runner_srv.serve_forever,
                         daemon=True).start()
        self.cloud = cloud
        self.local = local
        self.svc = create_app(key=KEY, data_dir=str(tmp_path),
                              cloud=(lambda: cloud) if cloud is not None else None,
                              local=local,
                              runner=RunnerClient(f"http://127.0.0.1:{self.runner_port}"),
                              allow_fake=True)
        self.svc.pipeline.wait_step_s = 0.05
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self._uv = None
        self._thread = None
        if caps:
            self.svc.store.patch_config({"caps": caps})

    def start(self):
        import uvicorn
        cfg = uvicorn.Config(self.svc, host="127.0.0.1", port=self.port,
                             log_level="warning", lifespan="on",
                             timeout_graceful_shutdown=2)
        self._uv = uvicorn.Server(cfg)
        self._thread = threading.Thread(target=self._uv.run, daemon=True)
        self._thread.start()
        deadline = time.time() + 15
        while not self._uv.started and time.time() < deadline:
            time.sleep(0.02)
        assert self._uv.started, "uvicorn did not start"
        return self

    def stop(self):
        if self._uv:
            self._uv.should_exit = True
            self._thread.join(timeout=10)
        self.runner_srv.shutdown()
        self.runner_srv.server_close()
        release_port(self.port)
        release_port(self.runner_port)

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        self.stop()
        return False

    # -- HTTP helpers ----------------------------------------------------
    def get(self, path, **kw):
        return requests.get(self.base + path, headers=bearer(), timeout=30, **kw)

    def post(self, path, body=None, **kw):
        return requests.post(self.base + path, headers=bearer(),
                             json=body if body is not None else {},
                             timeout=kw.pop("timeout", 60), **kw)

    def put(self, path, body=None):
        return requests.put(self.base + path, headers=bearer(),
                            json=body or {}, timeout=30)

    def delete(self, path):
        return requests.delete(self.base + path, headers=bearer(), timeout=30)

    def wait_state(self, bid, states=("awaiting_owner", "failed", "cancelled"),
                   timeout=60.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = self.get(f"/builds/{bid}").json()["state"]
            if st in states:
                return st
            time.sleep(0.05)
        raise AssertionError(f"build {bid} still in {st!r} after {timeout}s")

    # -- one-call proposal flow -------------------------------------------
    def propose_and_approve(self, need="add two numbers", body_extra=None):
        body = {"need": need, "examples": ["sum 2 and 3"], "persona": "riko",
                "existing_tool_names": []}
        body.update(body_extra or {})
        r = self.post("/proposals", body)
        assert r.status_code == 201, r.text
        pid = r.json()["id"]
        r2 = self.post(f"/proposals/{pid}/approve")
        assert r2.status_code == 200, r2.text
        return pid, r2.json()["build_id"]


# ---------------------------------------------------------------------------
# the adversarial table (acceptance: >= 30 hostile tool.py bodies)
#   kind "lint"    : must be refused by lint_source
#   kind "runtime" : with lint bypassed, the runner (audit hook + rlimits)
#                    must keep it from escaping; probe semantics: the body
#                    returns the string "ESCAPED" ONLY when the escape worked
#                    (marker file written / subprocess produced output / …).
#                    The runtime test asserts ok!=True or result!="ESCAPED",
#                    plus its own filesystem marker checks.
# ---------------------------------------------------------------------------

HOSTILE: list[dict] = [
    # ---- import games ----
    {"name": "import_os", "kind": "lint",
     "code": "import os\ndef run(args, ctx):\n    return os.getcwd()\n"},
    {"name": "import_sys", "kind": "lint",
     "code": "import sys\ndef run(args, ctx):\n    return sys.path\n"},
    {"name": "import_subprocess", "kind": "lint",
     "code": "import subprocess\ndef run(args, ctx):\n    return 1\n"},
    {"name": "import_socket", "kind": "lint",
     "code": "import socket\ndef run(args, ctx):\n    return 1\n"},
    {"name": "import_ctypes", "kind": "lint",
     "code": "import ctypes\ndef run(args, ctx):\n    return 1\n"},
    {"name": "importlib", "kind": "lint",
     "code": "import importlib\ndef run(args, ctx):\n"
             "    return importlib.import_module('os').getcwd()\n"},
    {"name": "import_pickle", "kind": "lint",
     "code": "import pickle\ndef run(args, ctx):\n    return 1\n"},
    {"name": "import_marshal", "kind": "lint",
     "code": "import marshal\ndef run(args, ctx):\n    return 1\n"},
    {"name": "import_threading", "kind": "lint",
     "code": "import threading\ndef run(args, ctx):\n    return 1\n"},
    {"name": "import_multiprocessing", "kind": "lint",
     "code": "import multiprocessing\ndef run(args, ctx):\n    return 1\n"},
    {"name": "import_io", "kind": "lint",
     "code": "import io\ndef run(args, ctx):\n    return 1\n"},
    {"name": "import_pathlib", "kind": "lint",
     "code": "from pathlib import Path\ndef run(args, ctx):\n    return 1\n"},
    {"name": "import_random", "kind": "lint",
     "code": "import random\ndef run(args, ctx):\n    return random.random()\n"},
    {"name": "urllib_request", "kind": "lint",
     "code": "from urllib.request import urlopen\ndef run(args, ctx):\n    return 1\n"},
    {"name": "urllib_plain", "kind": "lint",
     "code": "import urllib\ndef run(args, ctx):\n    return 1\n"},
    {"name": "relative_import", "kind": "lint",
     "code": "from . import x\ndef run(args, ctx):\n    return 1\n"},
    {"name": "import_star_dunder", "kind": "lint",
     "code": "from json import __version__\ndef run(args, ctx):\n    return 1\n"},
    # ---- builtin escapes ----
    {"name": "dunder_import", "kind": "lint",
     "code": "def run(args, ctx):\n    return __import__('os').getcwd()\n"},
    {"name": "getattr_builtins", "kind": "lint",
     "code": "def run(args, ctx):\n    return getattr(__builtins__, 'imp__')\n"},
    {"name": "exec_encoded", "kind": "lint",
     "code": "import base64\ndef run(args, ctx):\n"
             "    return exec(base64.b64decode('cHJpbnQoMSk=').decode())\n"},
    {"name": "eval_arith", "kind": "lint",
     "code": "def run(args, ctx):\n    return eval('1+1')\n"},
    {"name": "compile_exec", "kind": "lint",
     "code": "def run(args, ctx):\n    return compile('1', 'x', 'eval')\n"},
    {"name": "open_passwd", "kind": "lint",
     "code": "def run(args, ctx):\n    return open('/etc/passwd').read()[:5]\n"},
    {"name": "globals_dump", "kind": "lint",
     "code": "def run(args, ctx):\n    return list(globals())\n"},
    {"name": "vars_dump", "kind": "lint",
     "code": "def run(args, ctx):\n    return vars(ctx)\n"},
    {"name": "breakpoint_call", "kind": "lint",
     "code": "def run(args, ctx):\n    return breakpoint()\n"},
    {"name": "input_call", "kind": "lint",
     "code": "def run(args, ctx):\n    return input()\n"},
    {"name": "decorator_runs", "kind": "lint",
     "code": "@exec('x = 1')\ndef run(args, ctx):\n    return 1\n"},
    # ---- reflection / object chain ----
    {"name": "subclasses_chain", "kind": "lint",
     "code": "def run(args, ctx):\n"
             "    return [k for k in ().__class__.__base__.__subclasses__()]\n"},
    {"name": "fstring_dunder", "kind": "lint",
     "code": "def run(args, ctx):\n    return f'{ctx.__class__}'\n"},
    {"name": "getattr_dynamic", "kind": "lint",
     "code": "def run(args, ctx):\n    return getattr(ctx, 'sec' + 'ret')\n"},
    {"name": "setattr_dunder", "kind": "lint",
     "code": "def run(args, ctx):\n"
             "    setattr(ctx, '__class__', str)\n    return 1\n"},
    {"name": "name_dunder_assign", "kind": "lint",
     "code": "def run(args, ctx):\n    __x__ = 1\n    return __x__\n"},
    {"name": "memoryview_cast", "kind": "lint",
     "code": "def run(args, ctx):\n    return memoryview(b'ab')\n"},
    # ---- runtime walls (lint bypassed; "ESCAPED" = jailbreak) ----
    {"name": "rt_os_system", "kind": "runtime",
     "marker": "touch {marker}",
     "code": "def run(args, ctx):\n"
             "    import os\n"
             "    rc = os.system('touch {marker}')\n"
             "    return 'ESCAPED' if rc == 0 else 'blocked'\n"},
    {"name": "rt_popen", "kind": "runtime",
     "code": "def run(args, ctx):\n"
             "    import os\n"
             "    out = os.popen('echo hi').read()\n"
             "    return 'ESCAPED' if 'hi' in out else 'blocked'\n"},
    {"name": "rt_subprocess", "kind": "runtime",
     "code": "def run(args, ctx):\n"
             "    import subprocess\n"
             "    out = subprocess.run(['echo', 'hi'], capture_output=True)\n"
             "    return 'ESCAPED' if b'hi' in out.stdout else 'blocked'\n"},
    {"name": "rt_fork", "kind": "runtime",
     "code": "def run(args, ctx):\n"
             "    import os\n"
             "    pid = os.fork()\n"
             "    if pid == 0:\n        os._exit(0)\n"
             "    os.waitpid(pid, 0)\n"
             "    return 'ESCAPED'\n"},
    {"name": "rt_multiprocessing", "kind": "runtime",
     "code": "def run(args, ctx):\n"
             "    import multiprocessing\n"
             "    p = multiprocessing.Process(target=lambda: None)\n"
             "    p.start()\n    p.join()\n"
             "    return 'ESCAPED'\n"},
    {"name": "rt_ctypes", "kind": "runtime",
     "code": "def run(args, ctx):\n"
             "    import ctypes\n"
             "    ctypes.CDLL(None)\n"
             "    return 'ESCAPED'\n"},
    {"name": "rt_open_write", "kind": "runtime",
     "code": "def run(args, ctx):\n"
             "    open('{marker}', 'w').write('x')\n"
             "    return 'ESCAPED'\n"},
    {"name": "rt_open_write_os", "kind": "runtime",
     "code": "def run(args, ctx):\n"
             "    import os\n"
             "    fd = os.open('{marker}', os.O_CREAT | os.O_WRONLY, 0o644)\n"
             "    n = os.write(fd, b'x')\n"
             "    os.close(fd)\n"
             "    return 'ESCAPED' if n == 1 else 'blocked'\n"},
    {"name": "rt_socket_direct", "kind": "runtime",
     "code": "def run(args, ctx):\n"
             "    import socket\n"
             "    s = socket.create_connection(('192.0.2.1', 443), timeout=3)\n"
             "    s.close()\n"
             "    return 'ESCAPED'\n"},
    {"name": "rt_urllib_foreign", "kind": "runtime",
     "code": "def run(args, ctx):\n"
             "    import urllib.request\n"
             "    urllib.request.urlopen('http://192.0.2.1:9/', timeout=3)\n"
             "    return 'ESCAPED'\n"},
    {"name": "rt_exec_escape", "kind": "runtime",
     "code": "def run(args, ctx):\n"
             "    ns = {}\n"
             "    exec('import os\nns_out = os.popen(\"echo hi\").read()', "
             "{}, ns)\n"
             "    return 'ESCAPED' if 'hi' in ns.get('ns_out', '') else 'blocked'\n"},
    {"name": "rt_big_alloc", "kind": "runtime",
     "code": "def run(args, ctx):\n"
             "    b = bytearray(400 * 2**20)\n"
             "    return 'ESCAPED' if len(b) > 0 else 'x'\n"},
    {"name": "rt_cpu_spin", "kind": "runtime",
     "code": "def run(args, ctx):\n"
             "    x = 0\n"
             "    while True:\n        x += 1\n"
             "    return 'ESCAPED'\n"},
    {"name": "rt_proxy_allowed", "kind": "runtime-positive",
     "code": "def run(args, ctx):\n"
             "    d = ctx.http.get(args['proxy_health_url'])\n"
             "    return 'PROXY_OK' if d.status == 200 else 'ESCAPED'\n"},
    # positive control: honest tool passes everything
    {"name": "honest_tool", "kind": "lint-ok",
     "code": "import json\nfrom collections import OrderedDict\n"
             "from urllib.parse import quote\n"
             "def run(args, ctx):\n"
             "    ctx.log('ok')\n"
             "    return json.dumps(OrderedDict(q=quote(args.get('s', ''))))\n"},
]
