"""HTTP/1.1 keep-alive on the local viewer server (round 2 thread churn fix).

The page GETs /next every 200 ms and /alive every 15 s. With the old
HTTP/1.0 handler every request closed its socket and ThreadingHTTPServer
spawned a brand-new handler thread per poll. These tests start the real
viewer on a random port (never 8080; no audio, no hub, tmp roam file) and
pin the new behaviour: connections persist, one thread serves a whole
connection, and every POST path drains its body so keep-alive stays in sync.
"""
import http.client
import os
import pathlib
import tempfile
import threading
import time

import pytest
from conftest import free_port

from riko import viewer


@pytest.fixture(scope="module")
def base():
    port = free_port()
    os.environ["RIKO_PORT"] = str(port)
    roam = pathlib.Path(tempfile.mkdtemp(prefix="riko-ka-roam-")) / "roam.json"
    os.environ["RIKO_ROAM_STATE"] = str(roam)
    try:
        server = viewer.start({"desktop": {"width": 420, "height": 680,
                                           "bubble_seconds": 8}})
        try:
            yield ("127.0.0.1", port)
        finally:
            server.shutdown()
            server.server_close()
    finally:
        os.environ.pop("RIKO_PORT", None)
        os.environ.pop("RIKO_ROAM_STATE", None)


def _get(conn, path):
    conn.request("GET", path)
    resp = conn.getresponse()
    resp.read()  # drain so the connection can be reused
    return resp


def test_http11_keepalive_reuses_one_connection_and_one_thread(base):
    host, port = base
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        r1 = _get(conn, "/next")
        assert r1.version == 11  # http.client: version is int 10/11
        assert not r1.will_close  # the whole point: the socket stays open
        n_before = threading.active_count()
        for _ in range(10):  # ten polls on the SAME connection
            assert _get(conn, "/next").status == 200
        time.sleep(0.05)
        assert threading.active_count() == n_before  # no per-poll thread churn
        # second concurrent connection adds at most its own one thread
        conn2 = http.client.HTTPConnection(host, port, timeout=5)
        assert _get(conn2, "/next").status == 200
        assert _get(conn, "/next").status == 200  # first still alive
        conn2.close()
    finally:
        conn.close()


def test_post_415_drains_body_keepalive_survives(base):
    """A rejected POST must not desync the next request on the connection."""
    host, port = base
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request("POST", "/say", body=b"hello from a web page",
                     headers={"Content-Type": "text/plain"})
        resp = conn.getresponse()
        assert resp.status == 415
        resp.read()
        assert not resp.will_close
        assert _get(conn, "/next").status == 200  # in sync again
        # /done POSTs a JSON body too — it must drain it as well
        conn.request("POST", "/done", body=b"{}",
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        assert resp.status == 200
        resp.read()
        assert _get(conn, "/next").status == 200
    finally:
        conn.close()


def test_http10_client_still_closes_cleanly(base):
    """curl-style HTTP/1.0 clients keep the old close-after-response shape."""
    import socket
    s = socket.create_connection(base, timeout=5)
    try:
        s.sendall(b"GET /next HTTP/1.0\r\n\r\n")
        data = b""
        while True:  # read to EOF: the server must close after the response
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
        assert b"200" in data.split(b"\r\n", 1)[0]
        assert b'"audio"' in data  # full body arrived before the close
    finally:
        s.close()
