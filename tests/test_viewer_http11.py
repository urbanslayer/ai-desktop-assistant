"""Every viewer route over a real HTTP/1.1 keep-alive connection.

Memory round 2 put the page handler on HTTP/1.1 keep-alive. The contract
that makes that safe in Chromium: EVERY response must frame its body
(Content-Length or chunked) and EVERY request path must fully consume the
request body — one unframed response or one undrained POST desyncs the
pooled connection, and the page then waits for a close that only comes at
the 30 s socket timeout (the "clip never ended" stall shape).

Each case re-uses ONE http.client connection for every route/response
path with a short socket timeout: a response that never frames its body
or a handler that leaves request bytes pending shows up as a hang on the
NEXT request on the same connection, not the one that broke the rules.
"""
import http.client
import json

import pytest

from conftest import free_port, make_cfg
from riko import hub_client, viewer

SOCKET_TIMEOUT = 5.0  # a desynced keep-alive connection blocks ~30 s here


@pytest.fixture
def env(monkeypatch, fake_hub, tmp_path):
    port = free_port()
    monkeypatch.setenv("RIKO_PORT", str(port))
    monkeypatch.setenv("RIKO_AVATAR_CACHE", str(tmp_path / "avatars"))
    monkeypatch.setenv("FAKE_HUB_KEY", "test-hub-key")
    cfg = make_cfg(fake_hub.url)
    server = viewer.start(cfg)
    hub_client.connect(cfg)
    yield port
    server.shutdown()
    server.server_close()


class Conn:
    """One HTTP/1.1 connection: request -> assert framed -> reuse it."""

    def __init__(self, port):
        self.c = http.client.HTTPConnection("127.0.0.1", port,
                                            timeout=SOCKET_TIMEOUT)

    def call(self, method, path, body=None, headers=None):
        hdrs = {"Connection": "keep-alive", **(headers or {})}
        self.c.request(method, path, body=body, headers=hdrs)
        r = self.c.getresponse()
        payload = r.read()  # blocks forever if the body has no Content-Length
        cl = r.getheader("Content-Length")
        if r.status not in (204, 304) and method != "HEAD":
            assert cl is not None or \
                r.getheader("Transfer-Encoding", "").lower() == "chunked", \
                f"{method} {path} {r.status}: unframed body (no Content-Length)"
            assert len(payload) == int(cl or len(payload))
        return r.status, payload


def test_every_route_frames_and_stays_reusable(env):
    c = Conn(env)
    # page + static
    assert c.call("GET", "/")[0] == 200
    assert c.call("GET", "/favicon.ico")[0] in (200, 404)
    assert c.call("HEAD", "/")[0] == 200           # HEAD: framed, empty body
    # a media element sends Range; we answer 200-full — body must still be
    # exactly Content-Length bytes so the pooled connection stays in sync
    st, body = c.call("GET", "/", headers={"Range": "bytes=0-9"})
    assert st == 200
    # viewer JSON routes
    for path in ("/settings", "/animations.json", "/custom-animations.json"):
        st, body = c.call("GET", path)
        assert st == 200 and json.loads(body) is not None
    st, body = c.call("GET", "/avatar.vrm")
    assert st == 200 and len(body) > 0
    # the page's fast poll: hammered on one connection, like the real page
    for _ in range(5):
        st, body = c.call("GET", "/next?r=1")
        assert st == 200 and set(json.loads(body)) == {"audio", "events"}
    # unknown GET (SimpleHTTPRequestHandler 404) must still frame + drain
    assert c.call("GET", "/no-such-file")[0] == 404

    # POST paths — each one must consume the request body fully
    assert c.call("POST", "/done", body=b"{}",
                  headers={"Content-Type": "application/json"})[0] == 200
    st, body = c.call("POST", "/say", body=b'{"text": "hi"}',
                      headers={"Content-Type": "application/json"})
    assert st in (200, 503)
    # wrong content type: 415, body drained
    st, _ = c.call("POST", "/say", body=b"plain text",
                   headers={"Content-Type": "text/plain"})
    assert st == 415
    # bad JSON on a JSON route: 400, bytes consumed
    st, _ = c.call("POST", "/say", body=b"{oops",
                   headers={"Content-Type": "application/json"})
    assert st == 400
    # valid JSON, unknown route: 404 AFTER the body was read
    st, _ = c.call("POST", "/nowhere", body=b'{"a": 1}',
                   headers={"Content-Type": "application/json"})
    assert st == 404
    # a chunked POST body too (no Content-Length header at all)
    c.c.putrequest("POST", "/done")
    c.c.putheader("Content-Type", "application/json")
    c.c.putheader("Transfer-Encoding", "chunked")
    c.c.endheaders()
    c.c.send(b"2\r\n{}\r\n0\r\n\r\n")           # proper chunk framing
    r = c.c.getresponse()
    r.read()
    assert r.status == 200
    # ... and the connection is still alive after all of that
    assert c.call("GET", "/next?r=1")[0] == 200


def test_keep_alive_stays_open_across_idle(env):
    """The page idles ~250 ms between polls and longer between speech; the
    connection must simply wait, not be torn down early (30 s timeout only
    reaps wedged clients)."""
    c = Conn(env)
    assert c.call("GET", "/next?r=1")[0] == 200
    import time
    time.sleep(1.0)  # well under the 30 s socket timeout
    st, body = c.call("GET", "/next?r=1")
    assert st == 200
