"""The forge toolkit: the only API a self-made tool may use (docs/TOOL_FORGE.md).

A tool is `def run(args: dict, ctx) -> dict | str`. This module is stdlib-only
and import-safe under `python -I -S` (no site-packages), because the runner
executes every tool call exactly that way. `ctx.http` never talks to the
internet itself: it calls forge-api's allowlisting egress proxy, so the only
route out of the sandbox stays policy-checked. `ctx.secret` values live only
in memory (TF3a: never os.environ) and are never logged by the toolkit.

TF4 closed surface: Ctx and its ctx.http facade use ``__slots__`` holding ONLY
the documented public names; everything else (secrets, proxy URL/token,
timeout) lives in closures, so attribute guessing on ctx/ctx.http
(``ctx.secrets``, ``ctx.http.token``, ``ctx.http.session``, …) can only hit
AttributeError. The lint already refuses ``_``-prefixed access; this closes
the public-looking guesses too.

TF9 brokered protocols: ``ctx.imap/smtp/ssh/smb(endpoint_id)`` return
facades for the endpoint the owner approved — the runner STILL has no
network. Each op POSTs to forge-api with the same per-call token as the
egress proxy; forge-api opens the connection, holds the endpoint
credentials (their values never enter the runner), applies the address
rules, caps ops/bytes and redacts secret values from every result. One
connection per op; a new object per ``ctx.imap(ep)`` call.

The canonical ``CLIENT_OPS`` table is the single source for the facade
methods, the FakeCtx fakes, the server-side op/access gate and the
capability sheet — nothing to drift apart.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

MAX_RESPONSE_BYTES = 1_000_000  # contract: ctx.http response size cap 1 MB
MAX_BROKER_BYTES = 64 * 1024    # TF9: per broker op result, read direction
MAX_BROKER_PAYLOAD = 1024 * 1024  # TF9: per broker op payload, write direction

__all__ = ["Ctx", "ToolError", "CLIENT_OPS"]


class ToolError(RuntimeError):
    """A user-visible tool failure (bad args, refused egress, missing secret)."""


class _Response:
    __slots__ = ("status", "headers", "text", "truncated")

    def __init__(self, status: int, headers: dict, text: str, truncated: bool = False):
        self.status = status
        self.headers = headers
        self.text = text
        self.truncated = truncated

    def json(self):
        return json.loads(self.text)


class _Http:
    """GET/POST through the forge-api egress proxy (per-call token).

    TF4: a facade — its ONLY attributes are the documented ``get``/``post``
    (``__slots__``). URL, token and timeout are closure-bound, so a tool
    cannot walk into toolkit internals (``ctx.http.session``,
    ``ctx.http._token``, …) by guessing names.
    """

    __slots__ = ("get", "post")

    def __init__(self, proxy_url: str, token: str, timeout_s: float):
        base = proxy_url.rstrip("/")

        def _call(method: str, url: str, headers=None, body=None):
            if not token:
                raise ToolError("this tool has no egress permission (no proxy token)")
            target = f"{base}/{token}"
            payload = json.dumps({
                "method": method, "url": url,
                "headers": headers or {}, "body": body,
            }).encode()
            req = urllib.request.Request(target, data=payload, method="POST",
                                         headers={"content-type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=timeout_s + 5) as resp:
                    data = json.loads(resp.read(MAX_RESPONSE_BYTES + 64 * 1024))
            except urllib.error.HTTPError as exc:
                try:
                    data = json.loads(exc.read(64 * 1024))
                except Exception:
                    raise ToolError(f"egress proxy error ({exc.code})") from None
            except Exception as exc:
                raise ToolError(f"egress proxy unreachable: {type(exc).__name__}") from None
            if data.get("error"):
                raise ToolError(str(data["error"]))
            return _Response(int(data.get("status") or 0),
                             dict(data.get("headers") or {}),
                             str(data.get("text") or ""),
                             bool(data.get("truncated")))

        def get(url: str, headers=None) -> _Response:
            return _call("GET", url, headers, None)

        def post(url: str, json_body=None, headers=None) -> _Response:
            body = json.dumps(json_body) if json_body is not None else None
            h = dict(headers or {})
            if json_body is not None:
                h.setdefault("content-type", "application/json")
            return _call("POST", url, h, body)

        self.get = get
        self.post = post


# ---------------------------------------------------------------------------
# TF9: canonical brokered-client table (proto -> op -> {args, access, doc}).
# ``access`` is the MINIMUM endpoint access the op needs; forge-api enforces
# it, along with the endpoint match, the per-call op budget and the byte
# caps. The docs below are what the capability sheet renders (generated).
# ---------------------------------------------------------------------------

def _op(args: dict, access: str, doc: str) -> dict:
    return {"args": args, "access": access, "doc": doc}


CLIENT_OPS: dict[str, dict[str, dict]] = {
    "imap": {
        "folders": _op({}, "read",
                       "folders() -> {'folders': [{'name', 'flags'}]} — list "
                       "mail folders."),
        "search": _op({"folder": "INBOX", "since": "", "from_contains": "",
                       "subject_contains": "", "unseen": False, "limit": 20},
                      "read",
                      "search(folder='INBOX', since='', from_contains='', "
                      "subject_contains='', unseen=False, limit=20) -> "
                      "{'messages': [{'uid', 'date', 'from', 'subject', "
                      "'size'}]} — since is YYYY-MM-DD, limit <= 50."),
        "fetch": _op({"folder": "INBOX", "uid": 0, "part": "text",
                      "max_bytes": 32768}, "read",
                      "fetch(folder='INBOX', uid=0, part='text', max_bytes="
                      "32768) -> {'text', 'truncated'} — part 'headers' or "
                      "'text', max_bytes <= 65536."),
        "set_seen": _op({"folder": "INBOX", "uid": 0, "seen": True}, "write",
                        "set_seen(folder='INBOX', uid=0, seen=True) -> {'ok'} "
                        "— mark seen/unseen (endpoint needs access=write)."),
        "move": _op({"folder": "INBOX", "uid": 0, "dest": "Archive"}, "write",
                    "move(folder='INBOX', uid=0, dest='Archive') -> {'ok'} — "
                    "move a message by uid (endpoint needs access=write)."),
    },
    "smtp": {
        "send": _op({"to": [], "subject": "", "text": ""}, "write",
                    "send(to, subject, text) -> {'ok'} — to is one address or "
                    "up to 5, each must be on the endpoint's recipient "
                    "allowlist; subject <= 200 chars, text <= 20000."),
    },
    "ssh": {
        "run": _op({"command": "", "timeout": 10}, "write",
                   "run(command, timeout=10) -> {'exit', 'stdout', 'stderr'} "
                   "— command must match the endpoint's prefix allowlist; "
                   "stdout/stderr capped at 64KB each."),
        "sftp_list": _op({"path": ".", "limit": 200}, "write",
                         "sftp_list(path='.', limit=200) -> {'entries': "
                         "[{'name', 'size', 'is_dir'}]}."),
        "sftp_read": _op({"path": "", "max_bytes": 65536}, "write",
                         "sftp_read(path, max_bytes=65536) -> {'text', "
                         "'truncated'}."),
        "sftp_write": _op({"path": "", "data": ""}, "write",
                          "sftp_write(path, data) -> {'ok', 'bytes'} — data "
                          "up to 1MB."),
    },
    "smb": {
        "list": _op({"share": "", "path": "", "limit": 200}, "read",
                    "list(share, path='', limit=200) -> {'entries': "
                    "[{'name', 'size', 'is_dir'}]}."),
        "read": _op({"share": "", "path": "", "max_bytes": 65536}, "read",
                    "read(share, path, max_bytes=65536) -> {'text', "
                    "'truncated'}."),
        "write": _op({"share": "", "path": "", "data": ""}, "write",
                     "write(share, path, data) -> {'ok', 'bytes'} — data up "
                     "to 1MB (endpoint needs access=write)."),
        "delete": _op({"share": "", "path": ""}, "write",
                      "delete(share, path) -> {'ok'} (endpoint needs "
                      "access=write)."),
    },
}


EP_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def _make_facade(proto: str, endpoint: str, invoke):
    """Build a per-endpoint facade from CLIENT_OPS: methods are bound
    functions in a ``__slots__`` instance (same TF4 pattern as _Http), so a
    tool can only CALL the documented ops and touch nothing else."""
    spec = CLIENT_OPS[proto]
    cls = type(f"_Facade_{proto}", (), {"__slots__": tuple(spec)})
    fac = cls()
    for op, meta in spec.items():
        defaults = meta["args"]

        def _bind(op=op, defaults=defaults):
            def fn(**kw):
                unknown = set(kw) - set(defaults)
                if unknown:
                    raise ToolError(
                        f"{proto}.{op} got unknown argument(s): "
                        + ", ".join(sorted(unknown)))
                args = dict(defaults)
                args.update(kw)
                return invoke(op, args)
            fn.__name__ = op
            fn.__qualname__ = f"{proto}.{op}"
            fn.__doc__ = meta["doc"]
            return fn
        setattr(fac, op, _bind())
    return fac


class Ctx:
    """What a tool sees: ctx.http, ctx.secret, ctx.log (and ctx.logs) —
    plus, since TF9, the brokered protocol clients ctx.imap / ctx.smtp /
    ctx.ssh / ctx.smb.

    TF3a: secrets live only in this object (memory) — never in os.environ,
    where a same-uid peer could read /proc/<pid>/environ.
    TF4: ``__slots__`` exposes only the documented members; the secret dict
    itself is closure-bound, so no attribute guess (public- or
    private-sounding) reaches it from a tool.
    TF9: endpoint (brokered) credentials are NOT in this object at all —
    forge-api holds them and never sends the values to the runner.
    """

    __slots__ = ("http", "logs", "secret", "log", "imap", "smtp", "ssh", "smb")

    def __init__(self, proxy_url: str = "", proxy_token: str = "",
                 secrets: dict[str, str] | None = None,
                 timeout_s: float = 20.0, broker_url: str = ""):
        self.http = _Http(proxy_url, proxy_token, timeout_s)
        self.logs: list[str] = []
        _secrets = dict(secrets or {})  # closure storage, not an attribute
        logs = self.logs

        def secret(name: str) -> str:
            try:
                return _secrets[name]
            except KeyError:
                raise ToolError(f"secret {name!r} is not set") from None

        def log(message: str) -> None:
            logs.append(str(message)[:500])

        self.secret = secret
        self.log = log

        # -- TF9 broker plumbing (closure-bound, like everything else) ------
        broker_base = broker_url.rstrip("/")

        def _broker(endpoint: str, op: str, args: dict) -> dict:
            if not (broker_base and proxy_token):
                raise ToolError("this tool has no brokered endpoints "
                                "(the plan declared none)")
            target = f"{broker_base}/broker/{proxy_token}"
            payload = json.dumps({"endpoint": endpoint, "op": op,
                                  "args": args}).encode()
            req = urllib.request.Request(target, data=payload, method="POST",
                                         headers={"content-type":
                                                  "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=timeout_s + 15) as resp:
                    data = json.loads(
                        resp.read(MAX_BROKER_PAYLOAD + 64 * 1024))
            except urllib.error.HTTPError as exc:
                try:
                    data = json.loads(exc.read(64 * 1024))
                except Exception:
                    raise ToolError(f"broker error ({exc.code})") from None
            except Exception as exc:
                raise ToolError(f"broker unreachable: {type(exc).__name__}") from None
            if data.get("error"):
                raise ToolError(str(data["error"]))
            result = data.get("data")
            return result if isinstance(result, dict) else {}

        def _client(proto: str):
            def make(endpoint: str):
                if not isinstance(endpoint, str) or not EP_ID_RE.fullmatch(endpoint):
                    raise ToolError(f"{proto} needs an endpoint id from the "
                                    "plan (lowercase name)")
                return _make_facade(proto, endpoint,
                                    lambda op, args, _e=endpoint, _p=proto:
                                    _broker(_e, _p + "." + op, args))
            make.__name__ = proto
            make.__doc__ = (f"{proto}(endpoint_id) — the {proto.upper()} "
                            "client for one approved endpoint id.")
            return make

        self.imap = _client("imap")
        self.smtp = _client("smtp")
        self.ssh = _client("ssh")
        self.smb = _client("smb")
