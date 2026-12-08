"""forge-api side client for the forge-runner daemon (stdlib urllib)."""
from __future__ import annotations

import json
import urllib.error
import urllib.request


class RunnerError(RuntimeError):
    pass


class RunnerClient:
    def __init__(self, base_url: str, timeout: float = 300.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _post(self, path: str, payload: dict, timeout: float | None = None) -> dict:
        req = urllib.request.Request(
            self.base_url + path, data=json.dumps(payload).encode(),
            method="POST", headers={"content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                return json.loads(r.read(1024 * 1024))
        except urllib.error.HTTPError as exc:
            # 503 busy and similar runner-side errors come back as JSON
            try:
                body = json.loads(exc.read(64 * 1024))
                if isinstance(body, dict) and (body.get("error")
                                               or body.get("busy")):
                    return body
            except Exception:
                pass
            raise RunnerError(f"runner returned {exc.code}") from None
        except Exception as exc:
            raise RunnerError(f"runner unreachable: {type(exc).__name__}") from None

    def health(self) -> dict:
        try:
            with urllib.request.urlopen(f"{self.base_url}/health", timeout=5) as r:
                return json.loads(r.read(64 * 1024))
        except Exception as exc:
            return {"ok": False, "error": type(exc).__name__}

    def lint(self, code: str) -> dict:
        return self._post("/lint", {"code": code}, timeout=30)

    def run_tests(self, tool_py: str, test_py: str, *, pytest_timeout: int = 120,
                  skip_lint: bool = False) -> dict:
        return self._post("/tests", {
            "tool_py": tool_py, "test_py": test_py,
            "pytest_timeout": pytest_timeout,
            **({"skip_lint": True} if skip_lint else {})},
            timeout=pytest_timeout + 60)

    def call(self, *, tool_py: str, args: dict, secrets: dict,
             proxy_url: str, proxy_token: str, timeout_s: float,
             max_output_chars: int, skip_lint: bool = False) -> dict:
        return self._post("/call", {
            "tool_py": tool_py, "args": args, "secrets": secrets,
            "proxy_url": proxy_url, "proxy_token": proxy_token,
            "timeout_s": timeout_s, "max_output_chars": max_output_chars,
            **({"skip_lint": True} if skip_lint else {})},
            timeout=timeout_s + 30)
