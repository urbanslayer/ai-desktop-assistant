"""local implementer model: resident-only rule (docs/MODEL_AUTO.md).

A stdlib fake radiance /v1 on a scratch port serves /models +
/v1/chat/completions. forge must pick the chat model whose state is
"resident", never load a parked one, and wait is the pipeline's job
(covered in test_forge_pipeline).
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from forge.app.cloud import CloudError, LocalLLM, NoResidentModel
from tests.test_forge_support import free_port


class Radiance:
    def __init__(self, models):
        self.models = models
        self.chat_calls = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_GET(self):
                if self.path == "/v1/models":
                    body = json.dumps({"object": "list", "data": outer.models}).encode()
                    self.send_response(200)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.send_header("content-length", "0")
                    self.end_headers()

            def do_POST(self):
                n = int(self.headers.get("content-length") or 0)
                outer.chat_calls.append(json.loads(self.rfile.read(n)))
                body = json.dumps({"choices": [{"message": {
                    "content": "def run(args, ctx):\n    return 1\n"}}]}).encode()
                self.send_response(200)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", free_port()), H)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


RESIDENT = [{"id": "qchat", "object": "model", "state": "resident"},
            {"id": "qbig", "object": "model", "state": "parked"}]
ALL_PARKED = [{"id": "qchat", "state": "parked"}, {"id": "qbig", "state": "loading"}]
NO_STATE = [{"id": "first"}, {"id": "second"}]
EMBEDDING = [{"id": "qchat", "state": "resident", "capabilities": {"chat": False}},
             {"id": "emb", "state": "resident", "capabilities": {"chat": False}}]


@pytest.fixture()
def rad():
    r = Radiance(RESIDENT)
    yield r
    r.stop()


def llm(rad, model="auto"):
    return LocalLLM(rad.url, "rk-key", model)


class TestAutoResident:
    def test_picks_resident_only(self, rad):
        assert llm(rad).resolve() == "qchat"

    def test_never_loads_parked(self):
        r = Radiance(ALL_PARKED)
        try:
            with pytest.raises(NoResidentModel, match="resident"):
                llm(r).resolve()
        finally:
            r.stop()

    def test_sticky_while_resident(self, rad):
        b = llm(rad)
        assert b.resolve() == "qchat"
        rad.models = [{"id": "qbig", "state": "resident"},
                      {"id": "qchat", "state": "resident"}]
        assert b.resolve() == "qchat"  # sticky on the one already used
        b2 = llm(rad)
        assert b2.resolve() == "qbig"  # fresh client takes the first resident

    def test_no_state_field_first_entry(self):
        r = Radiance(NO_STATE)
        try:
            assert llm(r).resolve() == "first"
        finally:
            r.stop()

    def test_non_chat_models_skipped(self):
        r = Radiance(EMBEDDING)
        try:
            with pytest.raises(NoResidentModel, match="chat"):
                llm(r).resolve()
        finally:
            r.stop()

    def test_explicit_model_skips_discovery(self, rad):
        assert llm(rad, "qbig").resolve() == "qbig"  # parked: owner said so
        assert rad.chat_calls == []

    def test_unreachable_is_no_resident(self):
        b = LocalLLM(f"http://127.0.0.1:{free_port()}/v1", "")
        with pytest.raises(NoResidentModel, match="unreachable"):
            b.resolve()
        ok, why = b.ready()
        assert not ok

    def test_ready_ok(self, rad):
        assert llm(rad).ready() == (True, "qchat")

    def test_implement_posts_resolved_model(self, rad):
        out = llm(rad).implement("build it")
        assert "def run" in out
        assert rad.chat_calls[-1]["model"] == "qchat"

    def test_url_normalized_and_models_path(self, rad):
        b = LocalLLM(rad.url[:-3], "k")  # without trailing /v1
        assert b.resolve() == "qchat"
