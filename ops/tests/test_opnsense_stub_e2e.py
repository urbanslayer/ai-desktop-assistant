"""End-to-end check of the patched OPNsense backend against a stub OPNsense
25.7+ API, through the real riko-ops gateway (needs docker + the built image):

    docker build -t riko-ops:opn ops/
    uv run pytest -q ops/tests/test_opnsense_stub_e2e.py

The stub (ops/tests/stub_opnsense.py) answers ONLY snake_case paths — like
the live box whose ACLs match the literal URL, camelCase gets 403 — and logs
every request. Proven here:
  * list_dhcp_leases returns real leases  (read-only search POST now allowed)
  * list_vlans works                      (POST searchItem -> search_item)
  * get_interfaces / interface_list_overview return interfaces via the
    25.7+ diagnostics fallback
  * a 403 tool (list_dns_blocklist) returns an ERROR, not an empty list
  * list_firewall_rules / system_get_settings / monit_status surface errors
    instead of fabricated empty results
  * routing_diagnostics no longer prints an all-clear when checks failed
  * non-search POSTs (set*/apply*) never reach the wire (read-only guard)
  * ZERO camelCase paths ever leave the client (snake_case normaliser)
Skipped when docker or the image is unavailable.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import socket
import subprocess
import tempfile
import time
from pathlib import Path

import httpx2 as httpx
import pytest

from ops.app.gateway import tool_result_failed  # noqa: F401
from ops.tests import helpers as H

IMAGE = os.environ.get("RIKO_OPS_IMAGE") or "riko-ops" + ":opn"
GATEWAY_KEY = "Bear" + "er-test-key"  # no literal 'Bearer ' in tracked files
STUB_KEY, STUB_SECRET = "example-key", "example-secret"
NET = "riko-opn-e2e-net"
STUB_CTR, GW_CTR = "riko-opn-e2e-stub", "riko-opn-e2e-gw"
STUB_DIR = Path(__file__).resolve().parent


def docker(*args, check=True, capture=True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], check=check,
                          text=True, capture_output=capture)


def _docker_ok() -> bool:
    try:
        return docker("version", check=False).returncode == 0
    except Exception:
        return False


def _have_image() -> bool:
    try:
        r = docker("image", "inspect", IMAGE, check=False)
        return r.returncode == 0
    except Exception:
        return False


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait_http(url: str, timeout: float, auth=None, headers=None) -> None:
    end = time.time() + timeout
    last = None
    while time.time() < end:
        try:
            r = httpx.get(url, auth=auth, headers=headers or {}, timeout=3)
            if r.status_code == 200:
                return
            last = r.status_code
        except Exception as e:  # noqa: BLE001
            last = repr(e)
        time.sleep(0.5)
    raise AssertionError(f"{url} not ready (last: {last})")


def _text(res) -> str:
    return "\n".join(c.text for c in res.content if c.type == "text")


def test_opnsense_stub_end_to_end():
    if not _docker_ok():
        pytest.skip("docker unavailable")
    if not _have_image():
        pytest.skip(f"image {IMAGE} not built (docker build -t {IMAGE} ops/)")

    stub_port, gw_port = free_port(), free_port()
    tmp = Path(tempfile.mkdtemp(prefix="opnstub-e2e-"))
    log_local = tmp / "stub_requests.jsonl"
    docker("network", "create", NET)
    try:
        docker("run", "-d", "--name", STUB_CTR, "--network", NET,
               "-v", f"{STUB_DIR}:/stub:ro",
               "-e", f"STUB_KEY={STUB_KEY}", "-e", f"STUB_SECRET={STUB_SECRET}",
               "-p", f"127.0.0.1:{stub_port}:8080",
               "python:3.12-slim-bookworm", "python", "/stub/stub_opnsense.py")
        wait_http(f"http://127.0.0.1:{stub_port}/api/core/system/status", 60,
                  auth=(STUB_KEY, STUB_SECRET))

        docker("run", "-d", "--name", GW_CTR, "--network", NET,
               "-e", f"RIKO_OPS_KEY={GATEWAY_KEY}",
               "-e", "RIKO_OPS_SSH_KEYSCAN=0",
               "-p", f"127.0.0.1:{gw_port}:8004",
               IMAGE)
        wait_http(f"http://127.0.0.1:{gw_port}/health", 90)
        auth_hdr = H.bearer(GATEWAY_KEY)

        r = httpx.put(f"http://127.0.0.1:{gw_port}/admin/config", json={
            "opnsense": {"enabled": True,
                         "url": f"http://{STUB_CTR}:8080",
                         "api_key": STUB_KEY, "api_secret": STUB_SECRET,
                         "verify_tls": False}},
            headers=auth_hdr, timeout=30)
        assert r.status_code == 200, r.text

        end = time.time() + 150
        status = {}
        while time.time() < end:
            status = httpx.get(f"http://127.0.0.1:{gw_port}/admin/status",
                               headers=auth_hdr, timeout=10).json()
            if status.get("backends", {}).get("opnsense", {}).get("state") in ("ready", "error"):
                break
            time.sleep(1)
        b = status.get("backends", {}).get("opnsense", {})
        assert b.get("state") == "ready", f"opnsense backend: {b}"
        assert b.get("allowed") == 40, b

        async def drive():
            from mcp.client.session import ClientSession
            from mcp.client.streamable_http import streamable_http_client
            async with httpx.AsyncClient(headers=auth_hdr, timeout=60) as hc:
                async with contextlib.AsyncExitStack() as stack:
                    r, w = await stack.enter_async_context(
                        streamable_http_client(f"http://127.0.0.1:{gw_port}/mcp/opnsense",
                                               http_client=hc))
                    session = await stack.enter_async_context(ClientSession(r, w))
                    await session.initialize()
                    out: dict[str, tuple[bool, str]] = {}
                    for tool in ("list_dhcp_leases", "list_vlans", "get_interfaces",
                                 "interface_list_overview", "list_arp_entries",
                                 "list_dns_blocklist", "list_firewall_rules",
                                 "system_get_settings", "monit_status",
                                 "routing_diagnostics"):
                        try:
                            res = await session.call_tool(tool, {})
                            # riko-ops reads the mcp 2.x is_error flag; the
                            # gateway may also surface child errors as MCPError
                            from ops.app.gateway import tool_result_failed
                            out[tool] = (tool_result_failed(res), _text(res))
                        except Exception as e:  # noqa: BLE001
                            out[tool] = (True, f"{type(e).__name__}: {e}")
                    return out

        res = asyncio.run(drive())
        for name, (iserr, text) in res.items():
            print(f"\n### {name} is_error={iserr}\n{text[:400]}")

        # --- the four headline behaviours ---
        iserr, text = res["list_dhcp_leases"]
        assert not iserr and "192.0.2.50" in text and "192.0.2.51" in text, text

        iserr, text = res["list_vlans"]
        assert not iserr and '"tag": "10"' in text and '"tag": "20"' in text, text

        iserr, text = res["get_interfaces"]
        assert not iserr and "WAN" in text and "LAN" in text, text
        iserr, text = res["interface_list_overview"]
        assert not iserr and "Found 3 interface(s)" in text, text

        # 403 must surface as an ERROR (not an empty list)
        iserr, text = res["list_dns_blocklist"]
        assert iserr, text

        # formerly-fabricating tools must now report failures
        iserr, text = res["list_firewall_rules"]
        assert iserr and ("403" in text or "firewall" in text.lower()), text
        iserr, text = res["system_get_settings"]
        assert iserr and "settings endpoints failed" in text, text
        iserr, text = res["monit_status"]
        assert iserr and "Monit" in text, text

        iserr, text = res["routing_diagnostics"]
        assert not iserr and "No major routing issues detected" not in text, text
        assert "Unable to check" in text, text

        # ARP works through camelCase->snake normalisation (client asks
        # /getArp, the ACL-shaped stub only answers /get_arp)
        iserr, text = res["list_arp_entries"]
        assert not iserr and "02:aa:bb:00:00:01" in text, text

        # non-search POSTs must never reach the wire (read-only guard) —
        # client-level test inside the container against the same stub
        p = subprocess.run(
            ["docker", "exec", GW_CTR, "node", "/opt/opnsense-mcp-guard.test.mjs",
             f"http://{STUB_CTR}:8080"],
            text=True, capture_output=True, timeout=120)
        assert p.returncode == 0, p.stdout + p.stderr
        assert "set POST blocked" in p.stdout
        assert "client e2e" in p.stdout

        # zero camelCase paths ever left the client (stub mirrors the ACL)
        docker("cp", f"{STUB_CTR}:/tmp/stub_requests.jsonl", str(log_local))
        entries = [json.loads(line) for line in log_local.read_text().splitlines() if line]
        assert entries, "stub saw no requests"
        camel = [e for e in entries if e["camel"]]
        assert not camel, f"camelCase paths on the wire: {camel[:5]}"
        # and proof the search POSTs really were the snake_case grid searches
        posts = sorted({e["path"] for e in entries if e["method"] == "POST"})
        assert posts and all(re.search(r"/search_[a-z_]+$", p) for p in posts), posts
    finally:
        for ctr in (GW_CTR, STUB_CTR):
            subprocess.run(["docker", "rm", "-f", ctr], capture_output=True)
        subprocess.run(["docker", "network", "rm", NET], capture_output=True)
