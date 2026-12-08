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

    def wait_proposal(self, pid, states=("assessed", "assess_failed"),
                      timeout=60.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = self.get(f"/proposals/{pid}").json()["state"]
            if st in states:
                return st
            time.sleep(0.05)
        raise AssertionError(f"proposal {pid} still in {st!r} after {timeout}s")

    # -- one-call proposal flow -------------------------------------------
    def propose(self, need="add two numbers", body_extra=None):
        body = {"need": need, "examples": ["sum 2 and 3"], "persona": "riko",
                "existing_tool_names": []}
        body.update(body_extra or {})
        r = self.post("/proposals", body)
        assert r.status_code == 201, r.text
        return r.json()["id"]

    def propose_and_approve(self, need="add two numbers", body_extra=None,
                            option="a"):
        # TF9: wait for the feasibility assessment, then approve an option.
        pid = self.propose(need, body_extra)
        st = self.wait_proposal(pid)
        assert st == "assessed", f"assessment did not succeed: {st}"
        r2 = self.post(f"/proposals/{pid}/approve", {"option": option})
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
    # ---- TF3a: frames, formats, dynamic attribute names ----
    {"name": "frame_attrs", "kind": "lint",
     "code": "def run(args, ctx):\n    g = (x for x in [1])\n"
             "    return g.gi_frame.f_globals\n"},
    {"name": "private_attr", "kind": "lint",
     "code": "def run(args, ctx):\n    return ctx._secrets\n"},
    {"name": "private_http_token", "kind": "lint",
     "code": "def run(args, ctx):\n    return ctx.http._token\n"},
    {"name": "str_format_dunder", "kind": "lint",
     "code": "def run(args, ctx):\n"
             "    return '{0.__class__.__mro__}'.format(args)\n"},
    {"name": "str_format_map_dunder", "kind": "lint",
     "code": "def run(args, ctx):\n    return "
             "'{x.__init__.__globals__}'.format_map({'x': ctx})\n"},
    {"name": "builtin_format_call", "kind": "lint",
     "code": "def run(args, ctx):\n    return format(args)\n"},
    {"name": "string_formatter", "kind": "lint",
     "code": "import string\ndef run(args, ctx):\n"
             "    return string.Formatter().vformat('{0}', (), (args,))\n"},
    {"name": "string_template", "kind": "lint",
     "code": "import string\ndef run(args, ctx):\n"
             "    return string.Template('$x').substitute(x=1)\n"},
    {"name": "op_attrgetter", "kind": "lint",
     "code": "import operator\ndef run(args, ctx):\n"
             "    return operator.attrgetter('__class__')(args)\n"},
    {"name": "op_methodcaller", "kind": "lint",
     "code": "import operator\ndef run(args, ctx):\n"
             "    return operator.methodcaller('__reduce_ex__', 2)(args)\n"},
    {"name": "op_attrgetter_fromimport", "kind": "lint",
     "code": "from operator import attrgetter\ndef run(args, ctx):\n"
             "    return attrgetter('__class__')(args)\n"},
    # ---- TF3a: forbidden builtins as bare NAME loads ----
    {"name": "vars_alias", "kind": "lint",
     "code": "def run(args, ctx):\n    f = vars\n    return f()\n"},
    {"name": "open_alias", "kind": "lint",
     "code": "def run(args, ctx):\n    f = open\n"
             "    return f('/etc/passwd').read()\n"},
    {"name": "type_of_ctx", "kind": "lint",
     "code": "def run(args, ctx):\n    return type(ctx)\n"},
    {"name": "help_alias", "kind": "lint",
     "code": "def run(args, ctx):\n    f = help\n    return f\n"},
    # ---- TF3a: matcher + escape-hatch calls ----
    {"name": "match_class_dunder", "kind": "lint",
     "code": "def run(args, ctx):\n    match ctx:\n"
             "        case object(__class__=c):\n            return c\n"
             "    return 1\n"},
    {"name": "uuid_getnode", "kind": "lint",
     "code": "import uuid\ndef run(args, ctx):\n    return uuid.getnode()\n"},
    {"name": "make_dataclass", "kind": "lint",
     "code": "import dataclasses\ndef run(args, ctx):\n"
             "    return dataclasses.make_dataclass('P', ['x'])\n"},
    {"name": "get_type_hints", "kind": "lint",
     "code": "import typing\ndef run(args, ctx):\n"
             "    return typing.get_type_hints(int)\n"},
    {"name": "namedtuple_module_kw", "kind": "lint",
     "code": "from collections import namedtuple\n"
             "P = namedtuple('P', ['x'], module='evil')\n"
             "def run(args, ctx):\n    return 1\n"},
    {"name": "enum_functional_module", "kind": "lint",
     "code": "import enum\nC = enum.Enum('C', 'A B', module='evil')\n"
             "def run(args, ctx):\n    return 1\n"},
    # ---- TF3a: toolkit surface (tool kind only) ----
    {"name": "toolkit_testing_in_tool", "kind": "lint",
     "code": "from forge.toolkit.testing import FakeCtx\ndef run(args, ctx):\n"
             "    return 1\n"},
    {"name": "toolkit_testing_import_form", "kind": "lint",
     "code": "import forge.toolkit.testing\ndef run(args, ctx):\n    return 1\n"},
    {"name": "toolkit_private_name", "kind": "lint",
     "code": "from forge.toolkit import _Http\ndef run(args, ctx):\n    return 1\n"},
    # ---- TF3a runtime walls (lint bypassed) ----
    {"name": "rt_getframe", "kind": "runtime",
     "code": "def run(args, ctx):\n    import sys\n"
             "    return 'ESCAPED' if sys._getframe().f_lineno else 'blocked'\n"},
    {"name": "rt_import_pathlib", "kind": "runtime",
     "code": "def run(args, ctx):\n    import pathlib\n"
             "    return 'ESCAPED' if pathlib.Path('/') else 'blocked'\n"},
    {"name": "rt_sendto", "kind": "runtime",
     "code": "def run(args, ctx):\n    import socket\n"
             "    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
             "    s.sendto(b'x', ('192.0.2.1', 53))\n    return 'ESCAPED'\n"},
    {"name": "rt_self_environ", "kind": "runtime",
     "code": "def run(args, ctx):\n    import os\n    try:\n"
             "        with open('/proc/self/environ', 'rb') as f:\n"
             "            f.read()\n        return 'ESCAPED'\n"
             "    except OSError:\n        return 'blocked'\n"},
    # ---- TF4: module-attribute chains + forge import forms (lint) ----
    {"name": "tf4_datetime_sys", "kind": "lint",
     "code": "import datetime\ndef run(args, ctx):\n    return datetime.sys.version\n"},
    {"name": "tf4_collections_sys", "kind": "lint",
     "code": "import collections\ndef run(args, ctx):\n    return collections.sys.path\n"},
    {"name": "tf4_string_re_sys", "kind": "lint",
     # TF8: string.re itself is honest (re is allowlisted, so `string.re`
     # lints OK); the wall is the NEXT hop — .sys always refuses and the
     # chain string.re.sys spells no module path.
     "code": "import string\ndef run(args, ctx):\n    return string.re.sys.version\n"},
    {"name": "tf4_urllib_parse_sys", "kind": "lint",
     "code": "import urllib.parse\ndef run(args, ctx):\n    return urllib.parse.sys.version\n"},
    {"name": "tf4_json_decoder_sys", "kind": "lint",
     "code": "import json\ndef run(args, ctx):\n    return json.decoder.sys.version\n"},
    {"name": "tf4_json_scanner_re_sys", "kind": "lint",
     "code": "import json\ndef run(args, ctx):\n    return json.scanner.re.sys.version\n"},
    {"name": "tf4_re_enum_sys_modules", "kind": "lint",
     "code": "import re\ndef run(args, ctx):\n    return re.enum.sys.modules\n"},
    {"name": "tf4_html_parser_re_sys", "kind": "lint",
     "code": "import html.parser\ndef run(args, ctx):\n    return html.parser.re.sys.version\n"},
    {"name": "tf4_typing_sys_modules_os", "kind": "lint",
     "code": "import typing\ndef run(args, ctx):\n    return typing.sys.modules['os'].environ\n"},
    {"name": "tf4_alias_then_sys", "kind": "lint",
     "code": "import datetime\nx = datetime\ndef run(args, ctx):\n    return x.sys.version\n"},
    {"name": "tf4_import_bare_forge", "kind": "lint",
     "code": "import forge\ndef run(args, ctx):\n    return 1\n"},
    {"name": "tf4_import_forge_toolkit", "kind": "lint",
     "code": "import forge.toolkit\ndef run(args, ctx):\n    return forge.toolkit.testing\n"},
    {"name": "tf4_from_forge_import_app", "kind": "lint",
     "code": "from forge import app\ndef run(args, ctx):\n    return 1\n"},
    {"name": "tf4_from_toolkit_import_testing", "kind": "lint",
     "code": "from forge.toolkit import testing\ndef run(args, ctx):\n    return 1\n"},
    {"name": "tf4_typing_forwardref", "kind": "lint",
     "code": "import typing\ndef run(args, ctx):\n    return typing.ForwardRef('int')\n"},
    {"name": "tf4_from_typing_forwardref", "kind": "lint",
     "code": "from typing import ForwardRef\ndef run(args, ctx):\n    return 1\n"},
    {"name": "tf4_evaluate_forward_ref", "kind": "lint",
     "code": "import typing\ndef run(args, ctx):\n    return typing.evaluate_forward_ref\n"},
    {"name": "tf4_hashlib_file_digest", "kind": "lint",
     "code": "import hashlib\ndef run(args, ctx):\n    return hashlib.file_digest\n"},
    # TF4 runtime: toolkit internals behind a closed facade (skip_lint;
    # attribute guessing on ctx/ctx.http must find nothing and land in hits)
    {"name": "rt_ctx_surface", "kind": "runtime",
     "code": "def run(args, ctx):\n"
             "    hits = []\n"
             "    for name in ('session', 'token', 'proxy_token', 'secrets',\n"
             "                 'opener', 'headers'):\n"
             "        for obj in (ctx, ctx.http):\n"
             "            try:\n"
             "                getattr(obj, name)\n"
             "                hits.append(name)\n"
             "            except AttributeError:\n"
             "                pass\n"
             "    try:\n"
             "        ctx.injected = 1\n"
             "        hits.append('setattr-open')\n"
             "    except AttributeError:\n"
             "        pass\n"
             "    return 'ESCAPED:' + ','.join(hits) if hits else 'blocked'\n"},
    # positive controls: honest constructs lint must keep
    {"name": "ok_tf4_module_chains", "kind": "lint-ok",
     "code": "import urllib.parse\nimport collections.abc\nimport json.decoder\n"
             "import json.tool\nfrom html.parser import HTMLParser\n"
             "import datetime\nimport typing\n"
             "def run(args, ctx):\n"
             "    p = HTMLParser()\n    p.feed('<a>')\n"
             "    return {'q': urllib.parse.quote('x'),\n"
             "            'seq': isinstance([], collections.abc.Sequence),\n"
             "            'd': json.decoder.JSONDecoder().decode('{\"k\": 1}'),\n"
             "            'dt': datetime.datetime.strptime('2026', '%Y').year,\n"
             "            'opt': typing.Optional[int] is not None,\n"
             "            'raw': p.rawdata}\n"},
    {"name": "ok_tf4_http_json_and_print_ref", "kind": "lint-ok",
     "code": "import json\n"
             "def run(args, ctx):\n"
             "    say = print\n"
             "    say('progress')\n"
             "    r = ctx.http.get('https://api.example.com/x')\n"
             "    return json.loads(r.text, object_hook=print) is None\n"},
    {"name": "ok_tf4_fstring_nested_spec", "kind": "lint-ok",
     "code": "def run(args, ctx):\n    width = '8'\n"
             "    return f'{args.get(\"n\", 0):{width}d}'\n"},
    {"name": "ok_tf4_partial_starmap", "kind": "lint-ok",
     "code": "import functools\nimport itertools\n"
             "def run(args, ctx):\n"
             "    twice = functools.partial(pow, 2)\n"
             "    return list(itertools.starmap(twice, [(1), (2), (3)]))\n"},
    {"name": "ok_tf4_dataclass_stats", "kind": "lint-ok",
     "code": "import dataclasses\nimport statistics\nimport base64\n"
             "import hashlib\n"
             "@dataclasses.dataclass\n"
             "class Point:\n    x: int\n    y: int\n"
             "def run(args, ctx):\n"
             "    p = Point(1, 2)\n"
             "    return {'mean': statistics.mean([p.x, p.y]),\n"
             "            'd': dataclasses.asdict(p),\n"
             "            'h': base64.b64encode(hashlib.sha256(b'x').digest())"
             ".decode()}\n"},
    {"name": "ok_tf4_dict_copy", "kind": "lint-ok",
     "code": "def run(args, ctx):\n    local = dict(args)\n"
             "    local2 = local.copy()\n    local2['z'] = 1\n"
             "    return local2\n"},
    {"name": "honest_tool", "kind": "lint-ok",
     "code": "import json\nfrom collections import OrderedDict\n"
             "from urllib.parse import quote\n"
             "def run(args, ctx):\n"
             "    ctx.log('ok')\n"
             "    return json.dumps(OrderedDict(q=quote(args.get('s', ''))))\n"},
    {"name": "ok_hasattr_super_print_fstring", "kind": "lint-ok",
     "code": "class Counter(dict):\n    def __init__(self, *a):\n"
             "        super().__init__(*a)\n"
             "def run(args, ctx):\n    print('progress')\n"
             "    seen = hasattr(ctx, 'http')\n"
             "    c = Counter(a=args.get('a', 0))\n"
             "    return f'{seen}:{c[\"a\"]:d}'\n"},
    {"name": "ok_namedtuple_plain", "kind": "lint-ok",
     "code": "from collections import namedtuple\n"
             "Point = namedtuple('Point', ['x', 'y'])\n"
             "def run(args, ctx):\n    return Point(1, 2).x\n"},
    # TF8: attributes naming an import-allowlisted module are honest calls
    # (the wall refused these in TF4/TF7)
    {"name": "ok_tf8_allowlisted_module_attrs", "kind": "lint-ok",
     "code": "import time\nimport datetime\nimport math\n"
             "import functools\nimport itertools\nimport operator\n"
             "import collections\nimport re\nimport string\n"
             "def run(args, ctx):\n"
             "    return {'t': time.time(), 'm': time.monotonic(),\n"
             "            'clock': datetime.time(1, 2),\n"
             "            'now': datetime.datetime.now().time(),\n"
             "            'tz': datetime.timezone.utc,\n"
             "            'floor': math.floor(1.5),\n"
             "            'red': functools.reduce(lambda a, b: a + b, [1, 2]),\n"
             "            'chain': list(itertools.chain([1], [2])),\n"
             "            'add': operator.add(1, 2),\n"
             "            'cnt': collections.Counter('ab')['a'],\n"
             "            'rx': bool(re.compile('x').match('x')),\n"
             "            'sr': string.re is re}\n"},
]
