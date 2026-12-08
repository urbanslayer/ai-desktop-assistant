"""openai-compatible backend: json_schema, fallback, cost accounting.

Transport is injected (no network). Also runs one real request against a
stdlib fake OpenAI server on a scratch port (18000-18999).
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from forge.app.cloud import CloudError, OpenAIBackend
from tests.test_forge_support import free_port

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}},
          "required": ["answer"]}


def reply_body(content="{}", usage=None):
    b = {"choices": [{"message": {"content": content}}]}
    if usage is not None:
        b["usage"] = usage
    return b


class Stub:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, url, payload, headers, timeout):
        self.calls.append({"url": url, "payload": payload, "headers": headers})
        item = self.replies.pop(0) if self.replies else (200, reply_body())
        if isinstance(item, Exception):
            raise item
        return item


def mk(stub, **kw):
    return OpenAIBackend("https://gw.example.com/v1", "sk-fake-key-123",
                         "gpt-x", transport=stub, **kw)


class TestSchemaMode:
    def test_json_schema_sent(self):
        stub = Stub([(200, reply_body(json.dumps({"answer": "ok"}),
                                      {"prompt_tokens": 10,
                                       "completion_tokens": 5}))])
        r = mk(stub).complete("s", "u", SCHEMA)
        fmt = stub.calls[0]["payload"]["response_format"]
        assert fmt["type"] == "json_schema"
        assert fmt["json_schema"]["strict"] is True
        assert fmt["json_schema"]["schema"] == SCHEMA
        assert stub.calls[0]["headers"]["authorization"] == "Bearer sk-fake-key-123"
        assert r.data == {"answer": "ok"}

    def test_400_falls_back_to_json_object(self):
        stub = Stub([
            (400, {"error": {"message": "response_format json_schema unsupported"}}),
            (200, reply_body(json.dumps({"answer": "fb"}))),
        ])
        r = mk(stub).complete("s", "u", SCHEMA)
        assert stub.calls[1]["payload"]["response_format"] == {"type": "json_object"}
        assert r.data == {"answer": "fb"}

    def test_fallback_validates(self):
        stub = Stub([
            (400, {"error": {"message": "bad json_schema"}}),
            (200, reply_body(json.dumps({"answer": 42}))),  # violates schema
        ])
        with pytest.raises(CloudError, match="expected string"):
            mk(stub).complete("s", "u", SCHEMA)

    def test_400_not_about_format_raises(self):
        stub = Stub([(400, {"error": {"message": "context length exceeded"}})])
        with pytest.raises(CloudError, match="error 400"):
            mk(stub).complete("s", "u", SCHEMA)

    def test_500_raises(self):
        stub = Stub([(500, {})])
        with pytest.raises(CloudError, match="error 500"):
            mk(stub).complete("s", "u", SCHEMA)

    def test_unusable_content(self):
        stub = Stub([(200, reply_body("plain prose"))])
        with pytest.raises(CloudError, match="unusable"):
            mk(stub).complete("s", "u", SCHEMA)

    def test_unreachable(self):
        # real default transport against a closed port -> CloudError
        b = OpenAIBackend(f"http://127.0.0.1:{free_port()}/v1", "k", "m")
        with pytest.raises(CloudError, match="unreachable"):
            b.complete("s", "u", SCHEMA)

    def test_unconfigured(self):
        with pytest.raises(CloudError, match="not configured"):
            OpenAIBackend("", "k", "").complete("s", "u", SCHEMA)


class TestCost:
    def test_openrouter_usage_cost(self):
        stub = Stub([(200, reply_body('{"answer":"x"}', {"cost": 0.0033}))])
        r = mk(stub).complete("s", "u", SCHEMA)
        assert r.cost == pytest.approx(0.0033) and not r.cost_unknown

    def test_priced_tokens(self):
        stub = Stub([(200, reply_body('{"answer":"x"}',
                                      {"prompt_tokens": 1000,
                                       "completion_tokens": 500}))])
        r = mk(stub, price_in=2.0, price_out=8.0).complete("s", "u", SCHEMA)
        assert r.cost == pytest.approx((1000 * 2 + 500 * 8) / 1e6)
        assert not r.cost_unknown

    def test_cost_unknown(self):
        stub = Stub([(200, reply_body('{"answer":"x"}',
                                      {"prompt_tokens": 10}))])
        r = mk(stub).complete("s", "u", SCHEMA)
        assert r.cost == 0.0 and r.cost_unknown is True

    def test_bogus_cost_string(self):
        stub = Stub([(200, reply_body('{"answer":"x"}', {"cost": "free"}))])
        r = mk(stub).complete("s", "u", SCHEMA)
        assert r.cost == 0.0 and r.cost_unknown is True


class TestRealFakeServer:
    """one request through the default transport against a stdlib server."""

    def test_roundtrip(self):
        seen = {}

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                seen["payload"] = json.loads(self.rfile.read(n))
                seen["auth"] = self.headers.get("authorization")
                body = json.dumps(reply_body('{"answer":"srv"}',
                                             {"cost": 0.01})).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", free_port()), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        try:
            b = OpenAIBackend(f"http://127.0.0.1:{port}/v1", "sk-k", "gpt-x")
            r = b.complete("s", "u", SCHEMA)
            assert r.data == {"answer": "srv"} and r.cost == pytest.approx(0.01)
            assert seen["auth"] == "Bearer sk-k"
            assert seen["payload"]["response_format"]["type"] == "json_schema"
        finally:
            srv.shutdown()
            srv.server_close()
