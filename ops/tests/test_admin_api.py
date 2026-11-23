"""Admin API + bearer auth over the full ASGI app (TestClient, no sockets)."""
from __future__ import annotations

import contextlib
import json
import os
import stat

import pytest
from fastapi.testclient import TestClient

from ops.app.main import create_app
from ops.tests import helpers as H

KEY = "admink***"


@contextlib.contextmanager
def make_client(tmp_path, extra_env=None):
    svc = create_app(key=KEY, data_dir=str(tmp_path),
                     backend_cmds={n: [H.PY, H.FAKE_BACKEND]
                                   for n in ("linux", "proxmox", "opnsense")},
                     extra_env=extra_env or {"linux": {"FAKE_TOOLS":
                                                       "get_system_information,ok_tool"}})
    with TestClient(svc, headers=H.bearer(KEY)) as client:
        yield client, svc


def test_refuses_to_start_without_key():
    with pytest.raises(RuntimeError):
        create_app(key="", data_dir="/tmp/unused")


def test_health_open_rest_guarded(tmp_path):
    with make_client(tmp_path) as (client, _):
        r = client.get("/health")
        assert r.status_code == 200 and r.json()["ok"] is True
        # strip auth by overriding the header
        for path in ("/admin/status", "/admin/config"):
            r = client.get(path, headers={"Authorization": "Nope " + KEY})
            assert r.status_code == 401
        r = client.get("/admin/status", headers={
            "Authorization": H.BEARER + "wrong-key"})
        assert r.status_code == 401
        r = client.get("/admin/status")
        assert r.status_code == 200


def test_admin_status_shape(tmp_path):
    with make_client(tmp_path) as (client, _):
        b = client.get("/admin/status").json()["backends"]
        assert set(b) == {"linux", "proxmox", "opnsense"}
        for v in b.values():
            assert set(v) == {"configured", "enabled", "state", "error",
                              "tools", "allowed"}
            assert v["state"] in ("off", "starting", "ready", "error")


def test_config_put_masking_merge_and_restarts(tmp_path):
    with make_client(tmp_path) as (client, svc):
        body = {
            "linux": {"enabled": True, "hosts": [
                {"alias": "eve", "host": "192.0.2.10", "user": "user", "port": 22}]},
            "proxmox": {"enabled": True, "url": "https://pve.example.com:8006",
                        "token_id": "user@pve!ops", "token_secret": "sup3r-s3cret"},
            "opnsense": {"enabled": True, "url": "https://192.0.2.1",
                         "api_key": "aa", "api_secret": "bb"},
        }
        r = client.put("/admin/config", json=body)
        assert r.status_code == 200
        conf = r.json()["config"]
        assert conf["proxmox"]["token_secret"] == {"set": True}
        assert conf["opnsense"]["api_secret"] == {"set": True}
        assert "sup3r-s3cret" not in r.text
        # real file: 0600 + real secret inside
        path = tmp_path / "config.json"
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert "sup3r-s3cret" in path.read_text()
        # deep-merge: PUT a subfield; the secret stays (absent), url unchanged
        r = client.put("/admin/config", json={"proxmox": {"verify_tls": False}})
        assert r.json()["config"]["proxmox"]["verify_tls"] is False
        assert r.json()["config"]["proxmox"]["url"] == "https://pve.example.com:8006"
        assert r.json()["config"]["proxmox"]["token_secret"] == {"set": True}
        # "" clears a secret
        r = client.put("/admin/config", json={"proxmox": {"token_secret": ""}})
        assert r.json()["config"]["proxmox"]["token_secret"] == {"set": False}
        assert json.loads(path.read_text())["proxmox"]["token_secret"] == ""


def test_config_validation_errors(tmp_path):
    with make_client(tmp_path) as (client, _):
        r = client.put("/admin/config", json={"bogus": {}})
        assert r.status_code == 400
        r = client.put("/admin/config", json={"linux": {"hosts": [{"alias": "X!"}]}})
        assert r.status_code == 400 and "alias" in r.json()["error"]
        r = client.put("/admin/config", json="not-an-object")
        assert r.status_code == 400


def test_ssh_key_endpoint_public_only(tmp_path):
    with make_client(tmp_path) as (client, _):
        r = client.get("/admin/ssh-key")
        assert r.status_code == 200
        assert r.json()["public_key"].startswith("ssh-ed25519 ")
        assert r.json()["fingerprint"].startswith("SHA256:")
        assert "PRIVATE KEY" not in r.text
    # stable across restart of the service object (key on disk reused)
    with make_client(tmp_path) as (client2, _):
        assert client2.get("/admin/ssh-key").json() == r.json()


def test_admin_test_linux_host_roundtrip(tmp_path):
    with make_client(tmp_path) as (client, svc):
        r = client.put("/admin/config", json={
            "linux": {"enabled": True, "hosts": [
                {"alias": "eve", "host": "192.0.2.10", "user": "user"}]}})
        assert r.status_code == 200
        r = client.post("/admin/test/linux", json={"host": "eve"})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True and body["error"] is None
        assert body["state"] == "ready"
        # unknown backend
        assert client.post("/admin/test/grafana", json={}).status_code == 404


def test_admin_test_linux_error_result_reports_not_ok(tmp_path):
    """Regression: with mcp 2.x's is_error flag, a linux host whose
    get_system_information call returns a tool ERROR (e.g. ssh auth failure)
    must come back ok=False with an error message — the old
    getattr(..., "isError", False) silently reported ok=True."""
    with make_client(tmp_path, extra_env={"linux": {
            "FAKE_TOOLS": "get_system_information,ok_tool",
            "FAKE_ERROR": "get_system_information"}}) as (client, _):
        r = client.put("/admin/config", json={
            "linux": {"enabled": True, "hosts": [
                {"alias": "eve", "host": "192.0.2.10", "user": "user"}]}})
        assert r.status_code == 200
        r = client.post("/admin/test/linux", json={"host": "eve"})
        assert r.status_code == 200
        body = r.json()
        assert body["state"] == "ready"
        assert body["ok"] is False
        assert body["error"] == "test call failed"


def test_mcp_endpoints_require_bearer(tmp_path):
    with make_client(tmp_path) as (client, _):
        r = client.post("/mcp/linux", headers={"Authorization": "Nope"})
        assert r.status_code == 401
        assert client.get("/mcp/nope", headers=H.bearer(KEY)).status_code == 404
