"""The forge toolkit: the only API a self-made tool may use (docs/TOOL_FORGE.md).

A tool is `def run(args: dict, ctx) -> dict | str`. This module is stdlib-only
and import-safe under `python -I -S` (no site-packages), because the runner
executes every tool call exactly that way. `ctx.http` never talks to the
internet itself: it calls forge-api's allowlisting egress proxy, so the only
route out of the sandbox stays policy-checked. `ctx.secret` values are read
from this process's environment and never logged by the toolkit.
"""
from __future__ import annotations

import json
import os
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
    """GET/POST through the forge-api egress proxy (per-call token)."""

    def __init__(self, proxy_url: str, token: str, timeout_s: float):
        self._url = proxy_url.rstrip("/")
        self._token = token
        self._timeout = timeout_s

    def _call(self, method: str, url: str, headers=None, body=None):
        if not self._token:
            raise ToolError("this tool has no egress permission (no proxy token)")
        target = f"{self._url}/{self._token}"
        payload = json.dumps({
            "method": method, "url": url,
            "headers": headers or {}, "body": body,
        }).encode()
        req = urllib.request.Request(target, data=payload, method="POST",
                                     headers={"content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self._timeout + 5) as resp:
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

    def get(self, url: str, headers=None) -> _Response:
        return self._call("GET", url, headers)

    def post(self, url: str, json_body=None, headers=None) -> _Response:
        body = json.dumps(json_body) if json_body is not None else None
        h = dict(headers or {})
        if json_body is not None:
            h.setdefault("content-type", "application/json")
        return self._call("POST", url, h, body)


class Ctx:
    """What a tool sees: ctx.http, ctx.secret, ctx.log (docs/TOOL_FORGE.md)."""

    def __init__(self, proxy_url: str = "", proxy_token: str = "",
                 secrets: dict[str, str] | None = None,
                 timeout_s: float = 20.0):
        self.http = _Http(proxy_url, proxy_token, timeout_s)
        self._secrets = dict(secrets or {})
        self._secrets.update({k[len("FORGE_SECRET_"):]: v for k, v in os.environ.items()
                              if k.startswith("FORGE_SECRET_")})
        self.logs: list[str] = []

    def secret(self, name: str) -> str:
        try:
            return self._secrets[name]
        except KeyError:
            raise ToolError(f"secret {name!r} is not set") from None

    def log(self, message: str) -> None:
        self.logs.append(str(message)[:500])
