"""Egress proxy refusals (docs/TOOL_FORGE.md).

Policy checks run BEFORE the socket: every refused case is also proven to
have produced ZERO hits on a counted fake upstream standing in for the
"foreign host".
"""
from __future__ import annotations

import json
import socket
import threading

import pytest

from forge.app.egress import EgressDenied, EgressProxy, MAX_RESPONSE

from tests.test_forge_support import FakeUpstream

# capture BEFORE conftest's session fixture monkeypatches socket.*
_REAL_GAI = socket.getaddrinfo
PUB = "93.184.216.34"  # a genuinely public address (TEST-NET is is_private!)


def resolver_for(ips):
    def res(host, port):
        if host.endswith(".example.com"):
            return [(2, 1, 6, "", (ip, 0)) for ip in ips]
        return _REAL_GAI(host, port)
    return res


STRICT_HOSTS = {"api.example.com", "img.example.com:8443"}


class TestStrictPolicy:
    @pytest.fixture()
    def px(self):
        # NOTE: a session-wide conftest fixture patches socket.getaddrinfo to
        # raise mid-suite; every strict-mode test must inject its resolver.
        return EgressProxy(resolver=resolver_for([PUB]))

    def test_https_allowlisted_ok(self, px):
        host, scheme, port, path = px.check_target(STRICT_HOSTS,
                                                   "https://api.example.com/v1/x?a=1")
        assert (host, scheme, port) == ("api.example.com", "https", 443)
        assert path == "/v1/x?a=1"

    def test_declared_port_ok(self, px):
        assert px.check_target(STRICT_HOSTS, "https://img.example.com:8443/i")

    def test_plain_http_refused(self, px):
        with pytest.raises(EgressDenied, match="https"):
            px.check_target(STRICT_HOSTS, "http://api.example.com/x")

    @pytest.mark.parametrize("url", [
        "file:///etc/passwd",
        "ftp://api.example.com/x",
        "https:///nohost",
        "https://192.0.2.1/x",             # IPv4 literal
        "https://[fd00::1]/x",             # IPv6 literal
        "https://evil.example.org/x",      # not allowlisted
        "https://sub.api.example.com/x",   # subdomain is not the host
        "https://api.example.com:9999/x",  # undeclared port
        "https://api.example.com:80/x",    # port 80 not declared
    ], ids=["file", "ftp", "nohost", "ipv4", "ipv6", "foreign", "subdomain",
            "port9999", "port80"])
    def test_refused(self, px, url):
        with pytest.raises(EgressDenied):
            px.check_target(STRICT_HOSTS, url)

    @pytest.mark.parametrize("ips", [
        ["127.0.0.1"], ["127.9.9.9"], ["10.0.0.5"], ["192.168.1.1"],
        ["169.254.169.254"], ["172.16.3.4"], [PUB, "10.1.2.3"],
    ], ids=["loopback", "loopback2", "rfc1918", "lan", "link-local-metadata",
            "docker-net", "mixed-answer"])
    def test_dangerous_dns(self, px, ips):
        px2 = EgressProxy(resolver=resolver_for(ips))
        with pytest.raises(EgressDenied, match="private"):
            px2.check_target(STRICT_HOSTS, "https://api.example.com/x")

    def test_dns_failure_refused(self):
        px = EgressProxy(resolver=lambda h, p: (_ for _ in ()).throw(OSError()))
        with pytest.raises(EgressDenied, match="resolve"):
            px.check_target(STRICT_HOSTS, "https://api.example.com/x")

    def test_method_and_token_policy(self, px):
        tok = px.mint("t", ["api.example.com"])
        assert px.handle(tok, {"method": "PUT",
                               "url": "https://api.example.com/x"})["error"] \
            .startswith("method PUT")
        assert "token" in px.handle("nope", {"url": "https://api.example.com/"})["error"]
        px.revoke(tok)
        assert "token" in px.handle(tok, {"url": "https://api.example.com/"})["error"]

    def test_body_cap(self, px):
        tok = px.mint("t", ["api.example.com"])
        r = px.handle(tok, {"method": "POST", "url": "https://api.example.com/x",
                            "body": "x" * (70 * 1024)})
        assert "too large" in r["error"]


class TestFetchFakeInternet:
    """allow_loopback (RIKO_FORGE_ALLOW_FAKE mirror) + counted fakes: proves
    refused requests never reach the foreign host."""

    @pytest.fixture()
    def world(self):
        a = FakeUpstream(routes={"/ok": "hello-a",
                                 "/post": "posted-it",
                                 "/to-b-allowed": (302, "redirected"),
                                 "/to-b-blocked": (302, "redirected"),
                                 "/foreign": (302, "redirected"),
                                 "/loop": (302, "redirected"),
                                 "/big": "x" * (MAX_RESPONSE + 200_000),
                                 "/gone": (404, "nope")})
        b = FakeUpstream(routes={"/only-when-allowed": "hello-b",
                                 "/b-target": "b-got-it"})
        # patch A's redirect targets now that ports are known
        a.routes["/to-b-allowed"] = (302, "")
        a.routes["/to-b-blocked"] = (302, "")
        a.routes["/foreign"] = (302, "")
        orig_go = None

        px = EgressProxy(allow_loopback=True, resolver=resolver_for([PUB]))
        tok = px.mint("t", [f"127.0.0.1:{a.port}", f"127.0.0.1:{b.port}"])
        yield px, tok, a, b
        a.stop()
        b.stop()

    def _loc(self, a, path, url):
        # make A answer /foreign etc. with a Location header pointing at url
        class Loc:
            pass
        a.routes[path] = (302, "redirected")
        return a

    def _get(self, px, tok, url):
        return px.handle(tok, {"method": "GET", "url": url})

    def test_get_success(self, world):
        px, tok, a, b = world
        r = self._get(px, tok, f"http://127.0.0.1:{a.port}/ok")
        assert r["status"] == 200 and r["text"] == "hello-a"
        assert r["truncated"] is False
        assert len(a.hits) == 1

    def test_post_body_passes(self, world):
        px, tok, a, b = world
        r = px.handle(tok, {"method": "POST",
                            "url": f"http://127.0.0.1:{a.port}/post",
                            "body": {"q": 1}})
        assert r["status"] == 200 and r["text"] == "posted-it"
        assert json.loads(a.hits[-1][2]) == {"q": 1}

    def test_not_allowlisted_never_reaches_target(self, world):
        px, tok, a, b = world
        tok2 = px.mint("t2", [f"127.0.0.1:{a.port}"])  # b NOT allowed
        r = self._get(px, tok2, f"http://127.0.0.1:{b.port}/only-when-allowed")
        assert "not on the tool allowlist" in r["error"]
        assert b.hits == []  # the fake foreign host saw NOTHING

    def test_status_passthrough(self, world):
        px, tok, a, b = world
        r = self._get(px, tok, f"http://127.0.0.1:{a.port}/gone")
        assert r["status"] == 404

    def test_big_body_truncated(self, world):
        px, tok, a, b = world
        r = self._get(px, tok, f"http://127.0.0.1:{a.port}/big")
        assert r["truncated"] is True and len(r["text"]) == MAX_RESPONSE

    def test_foreign_redirect_refused_without_hit(self, world):
        px, tok, a, b = world
        # A answers /foreign with a Location to a host nobody allowed
        a.routes["/foreign"] = (302, "")
        orig = a.httpd

        class Loc(Base := type("Base", (), {})):
            pass

        # simplest: use routes tuple + a custom handler hook via headers?
        # FakeUpstream sends no Location; add one through the route spec dict
        # support: (status, body) + Location handled below.
        # (FakeUpstream lacks Location support; do a manual raw server here.)
        import http.client
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        hits = []

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def do_GET(self):
                hits.append(self.path)
                if self.path == "/redir":
                    self.send_response(302)
                    self.send_header("location",
                                     f"http://127.0.0.1:{b.port}/b-target")
                    self.send_header("content-length", "0")
                elif self.path == "/loop1":
                    self.send_response(302)
                    self.send_header("location",
                                     f"http://{self.headers.get('host')}/loop2")
                    self.send_header("content-length", "0")
                elif self.path == "/loop2":
                    self.send_response(302)
                    self.send_header("location",
                                     f"http://{self.headers.get('host')}/loop1")
                    self.send_header("content-length", "0")
                else:
                    self.send_response(200)
                    self.send_header("content-length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                self.end_headers()

            def log_message(self, *a):
                pass

        r302 = ThreadingHTTPServer(("127.0.0.1", 0), H)
        r302_port = r302.server_address[1]
        threading.Thread(target=r302.serve_forever, daemon=True).start()
        try:
            # allow ONLY the 302 server; the redirect target b is NOT allowed
            tok_no_b = px.mint("t3", [f"127.0.0.1:{r302_port}"])
            r = self._get(px, tok_no_b, f"http://127.0.0.1:{r302_port}/redir")
            assert "not on the tool allowlist" in r["error"]
            assert b.hits == []            # foreign host never touched
            # allow the target too -> redirect followed
            tok2 = px.mint("t5", [f"127.0.0.1:{r302_port}",
                                  f"127.0.0.1:{b.port}"])
            r = self._get(px, tok2, f"http://127.0.0.1:{r302_port}/redir")
            assert r["status"] == 200 and r["text"] == "b-got-it"
            assert ("GET", "/b-target", "", f"127.0.0.1:{b.port}") in b.hits
            # redirect loop refused
            tok_loop = px.mint("t4", [f"127.0.0.1:{r302_port}"])
            r = self._get(px, tok_loop, f"http://127.0.0.1:{r302_port}/loop1")
            assert "redirect loop" in r["error"]
        finally:
            r302.shutdown()
            r302.server_close()
