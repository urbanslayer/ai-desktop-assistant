#!/usr/bin/env python3
"""Minimal OpenAI-compatible LLM for the cross-system probe.

The scratch hub is REAL (hub/server.py); only the LLM behind it is faked,
because the dev box running the CI gate may have no reachable vLLM. Serves
just what hub/brain.py needs: GET /v1/models (model 'auto' resolution) and
POST /v1/chat/completions (stream and non-stream).

usage: fake_llm.py <port>
"""
import json
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPLY = "Probe reply: hello Android."


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # quiet
        pass

    def _send(self, code, body: bytes, ctype="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path.rstrip("/").endswith("/models"):
            self._send(200, json.dumps(
                {"object": "list", "data": [{"id": "probe-model", "object": "model"}]}
            ).encode())
        else:
            self._send(404, b"{}")

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        try:
            req = json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            req = {}
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._send(404, b"{}")
            return
        created = int(time.time())
        if req.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()

            def chunk(delta, finish=None):
                obj = {
                    "id": "probe", "object": "chat.completion.chunk",
                    "created": created, "model": "probe-model",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                self.wfile.write(b"data: " + json.dumps(obj).encode() + b"\n\n")

            chunk({"role": "assistant"})
            chunk({"content": REPLY})
            chunk({}, finish="stop")
            self.wfile.write(b"data: [DONE]\n\n")
            return
        body = {
            "id": "probe", "object": "chat.completion", "created": created,
            "model": "probe-model",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": REPLY}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        self._send(200, json.dumps(body).encode())


if __name__ == "__main__":
    port = int(sys.argv[1])
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
