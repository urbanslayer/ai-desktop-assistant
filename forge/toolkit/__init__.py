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
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

MAX_RESPONSE_BYTES = 1_000_000  # contract: ctx.http response size cap 1 MB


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


class Ctx:
    """What a tool sees: ctx.http, ctx.secret, ctx.log (and ctx.logs).

    TF3a: secrets live only in this object (memory) — never in os.environ,
    where a same-uid peer could read /proc/<pid>/environ.
    TF4: ``__slots__`` exposes only the four documented members; the secret
    dict itself is closure-bound, so no attribute guess (public- or
    private-sounding) reaches it from a tool.
    """

    __slots__ = ("http", "logs", "secret", "log")

    def __init__(self, proxy_url: str = "", proxy_token: str = "",
                 secrets: dict[str, str] | None = None,
                 timeout_s: float = 20.0):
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
