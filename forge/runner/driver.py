"""forge-runner sandbox driver: one tool call per process (docs/TOOL_FORGE.md).

Launched by the runner daemon as ``python -I -S driver.py <app_root>`` with
FORGE_JOB=<request.json> in its environment. Order matters: the request file
is read with os.open/read (no audit events, no size limits), THEN rlimits
are lowered, THEN the audit hook goes up, THEN the tool module is exec'd and
``run(args, ctx)`` called. Nothing is written to disk; the result goes to
stdout as one JSON line.

Audit-hook refusals (before the operation runs): subprocess.Popen (covers
os.popen), os.exec*/os.spawn*/os.fork, ctypes, socket.connect to anything but
the egress proxy, and open() for writing. fork-based paths (os.system) die on
RLIMIT_NPROC=0. Lint already refuses all of these statically; the runtime is
the second wall.
"""
import json
import os
import resource
import sys
import types

JOB = os.environ.get("FORGE_JOB", "")


def _read_request():
    fd = os.open(JOB, os.O_RDONLY)
    chunks = []
    while True:
        b = os.read(fd, 65536)
        if not b:
            break
        chunks.append(b)
    os.close(fd)
    return json.loads(b"".join(chunks))


def _emit(payload):
    os.write(1, (json.dumps(payload, ensure_ascii=False, default=str) + "\n").encode())


def main():
    req = _read_request()
    timeout_s = float(req.get("timeout_s") or 10)
    max_out = int(req.get("max_output_chars") or 2000)
    app_root = sys.argv[1] if len(sys.argv) > 1 else "/app"

    # secrets arrive in the request body and live only in THIS subprocess env
    secrets = {str(k): str(v) for k, v in (req.get("secrets") or {}).items()}
    for k, v in secrets.items():
        os.environ[f"FORGE_SECRET_{k}"] = v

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

    cpu = int(max(1, timeout_s))
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
        resource.setrlimit(resource.RLIMIT_AS, (256 * 2**20,) * 2)
        resource.setrlimit(resource.RLIMIT_NPROC, (0, 0))
        resource.setrlimit(resource.RLIMIT_NOFILE, (32, 32))
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    except (ValueError, OSError):
        pass  # e.g. a test harness without permission to lower a limit

    def audit(event, args):
        if event == "subprocess.Popen":
            raise RuntimeError("runtime guard: subprocesses are forbidden")
        if event in ("os.system", "os.exec", "os.spawn", "os.fork"):
            raise RuntimeError(f"runtime guard: {event} is forbidden")
        if event.startswith("ctypes"):
            raise RuntimeError("runtime guard: ctypes is forbidden")
        if event == "socket.connect":
            # audit args are (socket_object, address); the address is the
            # first tuple in the argument list (measured on 3.12)
            addr = next((a for a in args[1:] if isinstance(a, tuple)), None)
            if not (proxy_ip and isinstance(addr, tuple) and len(addr) >= 2
                    and str(addr[0]) == proxy_ip and int(addr[1]) == proxy_port):
                raise RuntimeError("runtime guard: only the egress proxy may be dialed")
        if event == "open":
            mode = str(args[1]) if len(args) > 1 else ""
            if any(c in mode for c in "wax+A+"):
                raise RuntimeError("runtime guard: file writing is forbidden")

    sys.addaudithook(audit)
    sys.path.insert(0, app_root)

    from forge.toolkit import Ctx, ToolError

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
              secrets=secrets, timeout_s=timeout_s)
    try:
        result = run(req.get("args") or {}, ctx)
    except ToolError as exc:
        _emit({"ok": False, "error": str(exc)[:400], "logs": ctx.logs})
        return
    except Exception as exc:
        _emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:400],
               "logs": ctx.logs})
        return
    if not isinstance(result, (dict, str)):
        _emit({"ok": False, "error": f"run() returned {type(result).__name__}, "
               "must be dict or str", "logs": ctx.logs})
        return
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)
    truncated = len(text) > max_out
    _emit({"ok": True, "result": text[:max_out], "truncated": truncated,
           "logs": ctx.logs})


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # driver-level failure (bad request, OOM, …)
        try:
            _emit({"ok": False, "error": f"runner: {type(exc).__name__}"})
        except Exception:
            pass
        sys.exit(2)
