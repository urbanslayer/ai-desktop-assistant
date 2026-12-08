"""forge-runner sandbox driver: one tool call per process (docs/TOOL_FORGE.md).

Launched by the runner daemon as ``python -I -S driver.py <app_root>`` with
the request JSON on STDIN (TF3a: no job file on /tmp — concurrent calls share
the uid and could read each other's request). Order matters: read stdin
(no audit events, no limits), make the process non-dumpable (prctl, so peer
drivers with the same uid can't read /proc/<pid>/{environ,mem,fd}), resolve
the proxy, dup the real stdout to a private fd and point fd 1 at /dev/null
(a tool print/os.write can no longer forge the result line), lower rlimits,
import the toolkit, snapshot sys.modules, THEN the audit hook goes up, THEN
the tool module is exec'd and ``run(args, ctx)`` called. Secrets live only
in this process's memory (ctx reads them from the Ctx object, never from
os.environ). The result goes to the private stdout fd as one JSON line.

TF5 (secret leak via output): a tool can still push a secret VALUE out —
``raise ValueError(ctx.secret('K'))`` (error text), ``ctx.log(ctx.secret('K'))``
(logs) or ``return ctx.secret('K')`` (result) — and that text travels to
forge-api, the hub/LLM and the build logs. So every emitted payload has each
secret value replaced by ``[secret NAME]`` in result, error and every log
line, before ANY truncation (a cap that cuts a secret in half must not leave
an unredacted prefix behind). Values shorter than ``MIN_REDACT_LEN`` are not
redacted (see the constant), and the encodings a tool can build from the
allowlisted modules (base64, urlsafe base64, url-quoting) are redacted too.
``redacted: true`` marks any payload where something was replaced.

Audit-hook refusals (before the operation runs): subprocess.Popen (covers
os.popen), os.system/exec/spawn/fork/kill, file mutations (remove/rename/
mkdir/rmdir/chmod/link/symlink/truncate), ctypes, socket.connect/sendto/
sendmsg to anything but the egress proxy, socket.bind, sys._getframe,
code/function re-creation, open()/os.open() for writing, and any import of
a module the toolkit/driver did not already load (allowlist + CPython
internals + measured support modules) — the import event makes imports a
second wall behind the lint. Lint already refuses all of these statically;
the runtime is the second wall.
"""
import base64
import json
import os
import resource
import sys
import types
import urllib.parse

OUT_FD = 1  # main() replaces this with the dup of the real stdout

# TF5: a secret value shorter than this is statistically ordinary text
# ("id", "key", "v1"…); replacing it would shred honest output, so short
# secrets are deliberately NOT redacted (see MIN_REDACT_LEN in
# tests/test_forge_runtime.py, test_short_secret_is_not_redacted_documented).
MIN_REDACT_LEN = 4

# cap for error text (TF5: applied AFTER redaction, inside _emit)
ERROR_CAP = 400

# Support modules that the contract-allowlisted modules import lazily, after
# the hook is up (measured per-module on this interpreter): not lint-visible
# escapes — the lint still refuses importing them directly — they just keep
# honest ``import statistics``/``import uuid`` calls working under the wall.
_EXTRA_SUPPORT = frozenset({
    "numbers", "copy", "threading", "platform", "sysconfig",
    "importlib", "importlib.machinery", "importlib.util",
    "ast", "dis", "opcode", "inspect", "linecache", "token", "tokenize",
    # TF4: a first non-ASCII hostname triggers these lazily INSIDE the
    # toolkit (urllib idna handling) after the hook is up; pure helpers,
    # no escape surface
    "encodings", "encodings.idna", "stringprep",
})

# audit events for "the file system may change" / "processes may die"
_FS_EVENTS = ("os.remove", "os.rename", "os.mkdir", "os.rmdir", "os.chmod",
              "os.link", "os.symlink", "os.truncate", "os.kill")


def _read_request():
    chunks = []
    while True:
        b = os.read(0, 65536)
        if not b:
            break
        chunks.append(b)
    return json.loads(b"".join(chunks))


def _secret_variants(value):
    """The literal value plus every encoding a tool can build from the
    lint-allowlisted modules: standard/urlsafe base64 and url-quoting
    (percent-hex also in lowercase — some encoders emit it)."""
    vs = {value,
          base64.b64encode(value.encode()).decode(),
          base64.urlsafe_b64encode(value.encode()).decode()}
    for quoted in (urllib.parse.quote(value, safe=""),
                   urllib.parse.quote_plus(value)):
        vs.add(quoted)
        if "%" in quoted:
            vs.add(quoted.lower())
    return {v for v in vs if len(v) >= MIN_REDACT_LEN}


def make_secret_redactor(secrets):
    """TF5: return ``redact(text) -> (text, changed)`` replacing every
    occurrence of each secret value (and its base64/url-quoted forms, see
    _secret_variants) with ``[secret NAME]``. Values shorter than
    MIN_REDACT_LEN are skipped (documented trade-off). Longest variants are
    replaced first so an overlapping shorter variant can never survive
    inside an already-replaced longer one. Shared with the daemon's /tests
    (build pytest output) — generic, although builds carry no secrets."""
    terms = []
    for name, value in (secrets or {}).items():
        name, value = str(name), str(value)
        if len(value) < MIN_REDACT_LEN:
            continue
        marker = f"[secret {name}]"
        terms.extend((v, marker) for v in _secret_variants(value))
    terms.sort(key=lambda t: -len(t[0]))

    def redact(text):
        changed = False
        for variant, marker in terms:
            if variant in text:
                text = text.replace(variant, marker)
                changed = True
        return text, changed

    return redact


# per-process, bound from the request in main(); identity until then
def _no_redaction(text):
    return text, False


_redact = _no_redaction


def _emit(payload, max_out=None):
    """One JSON line out. TF5 order matters: redact secret values in
    result/error/every log line FIRST, then apply caps (error ERROR_CAP,
    result max_out) — a cap that cut a secret in half would otherwise leave
    an unredacted prefix. ``redacted: true`` whenever anything was replaced."""
    changed = False
    for key in ("result", "error"):
        value = payload.get(key)
        if isinstance(value, str):
            value, ch = _redact(value)
            changed = changed or ch
            if key == "error":
                value = value[:ERROR_CAP]
            payload[key] = value
    logs = payload.get("logs")
    if isinstance(logs, list):
        out_logs = []
        for line in logs:
            if isinstance(line, str):
                line, ch = _redact(line)
                changed = changed or ch
            out_logs.append(line)
        payload["logs"] = out_logs
    if max_out is not None and isinstance(payload.get("result"), str):
        text = payload["result"]
        payload["truncated"] = len(text) > max_out
        payload["result"] = text[:max_out]
    if changed:
        payload["redacted"] = True
    os.write(OUT_FD, (json.dumps(payload, ensure_ascii=False, default=str)
                      + "\n").encode())


def _set_non_dumpable():
    """prctl(PR_SET_DUMPABLE, 0) BEFORE the audit hook goes up: peers with
    the same uid can then no longer read this driver's
    /proc/<pid>/{environ,mem,fd}. A failure is logged, never fatal."""
    try:
        import ctypes
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(4, 0, 0, 0, 0) != 0:  # 4 = PR_SET_DUMPABLE
            raise OSError(ctypes.get_errno(), "prctl returned non-zero")
    except Exception as exc:
        sys.stderr.write("forge-driver: prctl(PR_SET_DUMPABLE,0) failed: "
                         f"{type(exc).__name__}\n")


def main():
    global OUT_FD, _redact
    # TF4: a fresh checkout has no forge/** bytecode; letting the interpreter
    # write .pyc files around/after the audit hook goes up died on the FIRST
    # /call ("file writing is forbidden" while importing forge.toolkit —
    # TF3b probe finding). Never write bytecode from this process; the runner
    # image precompiles everything at build time (Dockerfile.runner).
    sys.dont_write_bytecode = True
    req = _read_request()          # stdin pipe: nothing lands on disk
    _set_non_dumpable()
    timeout_s = float(req.get("timeout_s") or 10)
    max_out = int(req.get("max_output_chars") or 2000)
    app_root = sys.argv[1] if len(sys.argv) > 1 else "/app"

    # secrets live only in THIS process's memory (TF3a: never os.environ —
    # /proc/*/environ is another same-uid process's reading material)
    secrets = {str(k): str(v) for k, v in (req.get("secrets") or {}).items()}
    # TF5: everything we emit (result/error/logs) is scrubbed of these
    # values — a tool can otherwise print a secret via return/log/raise.
    _redact = make_secret_redactor(secrets)

    # resolve the proxy endpoint BEFORE rlimits/hook so the audit hook knows
    # the one address this process may dial ("" = no egress permission)
    proxy_ip = None
    proxy_port = None
    proxy_url = str(req.get("proxy_url") or "")
    if proxy_url and req.get("proxy_token"):
        import urllib.parse
        import socket
        u = urllib.parse.urlsplit(proxy_url)
        proxy_ip = socket.gethostbyname(u.hostname or "")
        proxy_port = u.port or (443 if u.scheme == "https" else 80)

    # stdout protocol: the result goes on the duped private fd; fd 1 (what a
    # tool sees as print()) points at /dev/null, so a forged result line
    # written by the tool is discarded, not parsed by the daemon.
    OUT_FD = os.dup(1)
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    os.close(devnull)

    cpu = int(max(1, timeout_s))
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
        resource.setrlimit(resource.RLIMIT_AS, (256 * 2**20,) * 2)
        resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
        resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    except (ValueError, OSError):
        pass  # e.g. a test harness without permission to lower a limit

    sys.path.insert(0, app_root)
    from forge.toolkit import Ctx, ToolError

    # everything importable at runtime is already in this snapshot (or in
    # _EXTRA_SUPPORT / the lint allowlist / CPython "_"-internals). TF4:
    # snapshot BEFORE importing forge.app.lint — the lint's import-time
    # module-attribute walk pulls in many more stdlib modules (pathlib,
    # argparse, random, …), and the wall must not silently grow because of
    # that (rt_import_pathlib).
    boot_modules = frozenset(sys.modules)

    from forge.app.lint import ALLOWED_MODULES
    # TF4: importing lint runs its module-attribute walk, which pulls many
    # more stdlib modules into sys.modules (pathlib, argparse, random, …).
    # `import X` for an X already in sys.modules fires NO audit event, so
    # the wall could not refuse them — drop everything the toolkit did not
    # load itself; the importable universe stays boot ∪ allowlist ∪ extras.
    # (rt_import_pathlib pins this.)
    for _leaked in [m for m in sys.modules
                    if m not in boot_modules and not m.startswith("forge")]:
        del sys.modules[_leaked]

    def _import_ok(module):
        # TF4: only the BOOT snapshot counts for "already loaded" — a plain
        # `module in sys.modules` check would let the lint's import-time
        # walk (or any earlier wall-less phase) smuggle modules in.
        if module in boot_modules:
            return True
        top = module.split(".", 1)[0]
        if top.startswith("_") or top == "forge":
            return True
        if top in ALLOWED_MODULES or module == "urllib.parse":
            return True
        return module in _EXTRA_SUPPORT or top in _EXTRA_SUPPORT

    def _addr_ok(args):
        # audit args carry the socket object first, then the address tuple
        addr = next((a for a in args[1:] if isinstance(a, tuple)), None)
        return bool(proxy_ip and isinstance(addr, tuple) and len(addr) >= 2
                    and str(addr[0]) == proxy_ip and int(addr[1]) == proxy_port)

    def audit(event, args):
        if event == "subprocess.Popen":
            raise RuntimeError("runtime guard: subprocesses are forbidden")
        if event in ("os.system", "os.exec", "os.spawn", "os.fork") \
                or event in _FS_EVENTS:
            raise RuntimeError(f"runtime guard: {event} is forbidden")
        if event.startswith("ctypes"):
            raise RuntimeError("runtime guard: ctypes is forbidden")
        if event == "socket.connect" or event in ("socket.sendto", "socket.sendmsg"):
            # UDP sendto/sendmsg to a foreign peer is as good as connect()
            if not _addr_ok(args):
                raise RuntimeError("runtime guard: only the egress proxy may be dialed")
        if event == "socket.bind":
            raise RuntimeError("runtime guard: socket.bind is forbidden")
        if event == "sys._getframe":
            raise RuntimeError("runtime guard: frame introspection is forbidden")
        if event in ("code.__new__", "function.__new__"):
            raise RuntimeError(f"runtime guard: {event} is forbidden")
        if event == "open":
            # io.open fires (path, mode, flags); os.open fires (path, None,
            # flags) — the int flags arg covers both shapes; refuse ANY
            # write-ish flag, not just mode strings.
            mode = next((a for a in args[1:] if isinstance(a, str)), "")
            if any(c in mode for c in "wax+A+"):
                raise RuntimeError("runtime guard: file writing is forbidden")
            writey = (os.O_WRONLY | os.O_RDWR | os.O_CREAT
                      | os.O_APPEND | os.O_TRUNC)
            for a in args[1:]:
                if isinstance(a, int) and ((a & os.O_ACCMODE) != os.O_RDONLY
                                           or a & writey):
                    raise RuntimeError("runtime guard: file writing is forbidden")
        if event == "import":
            if not _import_ok(str(args[0])):
                raise RuntimeError(f"runtime guard: import {args[0]!r} is forbidden")

    sys.addaudithook(audit)

    mod = types.ModuleType("tool")
    mod.__dict__["__name__"] = "tool"
    sys.modules["tool"] = mod
    code = compile(str(req.get("tool_py") or ""), "tool.py", "exec")
    exec(code, mod.__dict__)  # driver's own exec: the hook has no exec event
    run = getattr(mod, "run", None)
    if not callable(run):
        _emit({"ok": False, "error": "tool.py defines no run()"})
        return

    ctx = Ctx(proxy_url=proxy_url, proxy_token=str(req.get("proxy_token") or ""),
              secrets=secrets, timeout_s=timeout_s,
              broker_url=proxy_url)   # TF9: /broker/<token> lives on the
                                      # same forge-api base as /egress
    try:
        result = run(req.get("args") or {}, ctx)
    except ToolError as exc:
        # TF5: full text to _emit — redaction happens BEFORE the ERROR_CAP
        # cut, so a straddling secret cannot survive as a prefix.
        _emit({"ok": False, "error": str(exc), "logs": ctx.logs})
        return
    except Exception as exc:
        _emit({"ok": False, "error": f"{type(exc).__name__}: {exc}",
               "logs": ctx.logs})
        return
    if not isinstance(result, (dict, str)):
        _emit({"ok": False, "error": f"run() returned {type(result).__name__}, "
               "must be dict or str", "logs": ctx.logs})
        return
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    # TF5: redaction-then-truncation lives in _emit(max_out=...)
    _emit({"ok": True, "result": text, "logs": ctx.logs}, max_out=max_out)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # driver-level failure (bad request, OOM, …)
        try:
            _emit({"ok": False, "error": f"runner: {type(exc).__name__}"})
        except Exception:
            pass
        sys.exit(2)
