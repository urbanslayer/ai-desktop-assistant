"""`forge.toolkit.testing.FakeCtx` — the fake ctx the frozen tests use.

The cloud writes `test_tool.py` against this class; tests never touch the
network. Canned responses are keyed by the exact URL, or by
``("POST", url)`` when method matters; a list value is consumed in order
(one response per call).

TF9: the same pattern for the brokered protocols —
``FakeCtx(imap={"search": {...}}, ssh={"run": {...}}, smb={...}, smtp={...})``
canned per OP name (the endpoint id is recorded, never required to match;
pass ``{endpoint: {op: spec}}`` when the tool has several endpoints). Every
op lands in ``broker_calls`` as ``(proto, endpoint, op, args)``. A callable
spec receives the args dict.
"""
from __future__ import annotations

import json

from . import CLIENT_OPS, ToolError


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

    def __init__(self, responses=None, secrets=None,
                 imap=None, smtp=None, ssh=None, smb=None):
        self._responses = dict(responses or {})
        self._secrets = dict(secrets or {})
        self._broker = {"imap": dict(imap or {}), "smtp": dict(smtp or {}),
                        "ssh": dict(ssh or {}), "smb": dict(smb or {})}
        self.calls: list[tuple] = []
        self.broker_calls: list[tuple] = []
        self.logs: list[str] = []
        outer = self

        class _H:
            def get(outer_self, url, headers=None):  # noqa: N805
                return outer._take("GET", url, None)

            def post(outer_self, url, json_body=None, headers=None):  # noqa: N805
                return outer._take("POST", url, json_body)

        self.http = _H()

        for _proto in ("imap", "smtp", "ssh", "smb"):
            def _make(proto=_proto):
                def client(endpoint):
                    canned = self._broker[proto]
                    per_ep = canned.get(endpoint)
                    ops = per_ep if isinstance(per_ep, dict) else {}

                    def invoke(op, args, _ops=ops, _c=canned, _p=proto,
                               _ep=endpoint):
                        self.broker_calls.append((_p, _ep, op, dict(args)))
                        spec = _ops.get(op, _c.get(op))
                        if spec is None:
                            raise AssertionError(
                                f"FakeCtx: unexpected {_p}.{op} on endpoint "
                                f"{_ep!r} (canned: {sorted(_c)})")
                        if callable(spec):
                            return spec(args)
                        if isinstance(spec, list):
                            if not spec:
                                raise AssertionError(
                                    f"FakeCtx: ran out of canned {_p}.{op}")
                            spec = spec.pop(0)
                        return spec if isinstance(spec, dict) else {"data": spec}
                    return self._facade(proto, invoke)
                return client
            setattr(self, _proto, _make())

    @staticmethod
    def _facade(proto, invoke):
        """Same shape as the real facade: bound functions in a __slots__
        instance built from the canonical CLIENT_OPS table."""
        spec = CLIENT_OPS[proto]
        cls = type(f"_FakeFacade_{proto}", (), {"__slots__": tuple(spec)})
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
                fn.__doc__ = meta["doc"]
                return fn
            setattr(fac, op, _bind())
        return fac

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
