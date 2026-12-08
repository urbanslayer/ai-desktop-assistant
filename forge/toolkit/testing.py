"""`forge.toolkit.testing.FakeCtx` — the fake ctx the frozen tests use.

The cloud writes `test_tool.py` against this class; tests never touch the
network. Canned responses are keyed by the exact URL, or by
``("POST", url)`` when method matters; a list value is consumed in order
(one response per call).
"""
from __future__ import annotations

import json


class _FakeResponse:
    __slots__ = ("status", "headers", "text", "truncated")

    def __init__(self, status=200, headers=None, text="", truncated=False):
        self.status = status
        self.headers = dict(headers or {})
        self.text = text
        self.truncated = bool(truncated)

    def json(self):
        return json.loads(self.text)


def _mk_response(spec) -> _FakeResponse:
    if isinstance(spec, _FakeResponse):
        return spec
    if isinstance(spec, str):
        return _FakeResponse(text=spec)
    if isinstance(spec, dict):
        if "text" not in spec and isinstance(spec.get("json"), (dict, list)):
            spec = {**spec, "text": json.dumps(spec["json"])}
        return _FakeResponse(**{k: v for k, v in spec.items() if k != "json"})
    raise TypeError(f"bad canned response: {spec!r}")


class FakeCtx:
    """Drop-in stand-in for forge.toolkit.Ctx with canned HTTP responses.

    usage:
        ctx = FakeCtx(responses={"https://api.example.com/x": {"json": {"ok": True}}},
                      secrets={"API_KEY": "k"})
        out = tool.run({...}, ctx)
        assert ctx.calls == [("GET", "https://api.example.com/x", None)]
    """

    def __init__(self, responses=None, secrets=None):
        self._responses = dict(responses or {})
        self._secrets = dict(secrets or {})
        self.calls: list[tuple] = []
        self.logs: list[str] = []
        outer = self

        class _H:
            def get(outer_self, url, headers=None):  # noqa: N805
                return outer._take("GET", url, None)

            def post(outer_self, url, json_body=None, headers=None):  # noqa: N805
                return outer._take("POST", url, json_body)

        self.http = _H()

    def _take(self, method, url, body):
        self.calls.append((method, url, body))
        spec = self._responses.get((method, url), self._responses.get(url))
        if spec is None:
            raise AssertionError(
                f"FakeCtx: unexpected {method} {url} (canned: "
                f"{sorted(map(str, self._responses))})")
        if isinstance(spec, list):
            if not spec:
                raise AssertionError(f"FakeCtx: ran out of canned responses for {url}")
            spec = spec.pop(0)
        return _mk_response(spec)

    def secret(self, name: str) -> str:
        try:
            return self._secrets[name]
        except KeyError:
            raise AssertionError(f"FakeCtx: secret {name!r} not provided") from None

    def log(self, message: str) -> None:
        self.logs.append(str(message))
