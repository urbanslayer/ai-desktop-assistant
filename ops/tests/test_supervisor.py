"""Supervisor behaviour against fake stdio MCP backends (real subprocesses,
no network): readiness, held-session calls, crash isolation with backoff,
hang detection via ping watchdog, ssh_config wiring, restart-only-changed."""
from __future__ import annotations

import asyncio
import os
import time

import pytest

from ops.app import backends as B
from ops.app.backends import BackendSupervisor
from ops.tests import helpers as H


def make_supervisor(tmp_path, cfg, extra_env=None, **kw):
    holder = {"cfg": cfg}
    sup = BackendSupervisor(str(tmp_path), lambda: holder["cfg"],
                            backend_cmds={n: [H.PY, H.FAKE_BACKEND]
                                          for n in ("linux", "proxmox", "opnsense")},
                            extra_env=extra_env or {}, **kw)
    return sup, holder


BASE_CFG = {
    "linux": {"enabled": True, "hosts": [
        {"alias": "eve", "host": "192.0.2.10", "user": "user", "port": 22}],
        "extra_allow": [], "deny": [], "allow_readonly_annotated": True},
    "proxmox": {"enabled": True, "url": "https://pve.example.com:8006",
                "token_id": "user@pve!ops", "token_secret": "s",
                "verify_tls": False, "extra_allow": [], "deny": [],
                "allow_readonly_annotated": True},
    "opnsense": {"enabled": True, "url": "https://192.0.2.1", "api_key": "k",
                 "api_secret": "s", "verify_tls": False, "extra_allow": [],
                 "deny": [], "allow_readonly_annotated": False},
}


async def wait_state(rt, states=("ready", "error"), timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        if rt.state in states:
            return rt.state
        await asyncio.sleep(0.1)
    raise AssertionError(f"backend stayed in state {rt.state!r}")


def test_backend_ready_call_and_session_reuse(tmp_path):
    async def run():
        sup, _ = make_supervisor(tmp_path, BASE_CFG)
        sup.start()
        try:
            await wait_state(sup.runtimes["linux"])
            assert sup.runtimes["linux"].launch_count == 1
            res = await sup.call("linux", "ok_tool", {"x": 1})
            assert res.content[0].text == "echo:ok_tool"
            assert not res.is_error
            # second call rides the SAME held ClientSession (no relaunch)
            res2 = await sup.call("linux", "ok_tool", {})
            assert res2.content[0].text == "echo:ok_tool"
            assert sup.runtimes["linux"].launch_count == 1
        finally:
            await sup.stop()
    asyncio.run(run())


def test_linux_child_env_and_ssh_config(tmp_path):
    async def run():
        sup, _ = make_supervisor(tmp_path, BASE_CFG)
        sup.start()
        try:
            await wait_state(sup.runtimes["linux"])
            spec = sup._build_spec("linux", BASE_CFG["linux"])
            assert spec.env["HOME"] == os.path.join(str(tmp_path), "sshhome")
            assert spec.env["LINUX_MCP_KNOWN_HOSTS_PATH"].endswith("known_hosts")
            assert "LINUX_MCP_USER" not in spec.env
            assert "LINUX_MCP_SSH_KEY_PATH" not in spec.env
            assert "RIKO_OPS_KEY" not in spec.env  # explicit minimal env
            child_cfg = open(os.path.join(spec.env["HOME"], ".ssh", "config")).read()
            assert "Host eve" in child_cfg
        finally:
            await sup.stop()
    asyncio.run(run())


def test_opnsense_env_never_has_ssh_and_proxmox_files(tmp_path):
    async def run():
        sup, _ = make_supervisor(tmp_path, BASE_CFG)
        sup.start()
        try:
            await wait_state(sup.runtimes["opnsense"])
            spec = sup._build_spec("opnsense", BASE_CFG["opnsense"])
            assert not any(k.startswith("OPNSENSE_SSH") for k in spec.env)
            assert spec.env["OPNSENSE_READ_ONLY"] == "true"
            pspec = sup._build_spec("proxmox", BASE_CFG["proxmox"])
            assert "deny_all" in open(pspec.env["PROXMOX_MCP_CONFIG"]).read()
            assert oct(os.stat(pspec.env["PROXMOX_MCP_CONFIG"]).st_mode & 0o777) == "0o600"
        finally:
            await sup.stop()
    asyncio.run(run())


def test_backend_crash_isolated_with_backoff_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "BACKOFF_START", 0.3)
    monkeypatch.setattr(B, "PING_INTERVAL", 0.3)
    monkeypatch.setattr(B, "PING_TIMEOUT", 0.5)

    async def run():
        cfg = {k: dict(v) for k, v in BASE_CFG.items()}
        sup, _ = make_supervisor(
            tmp_path, cfg,
            extra_env={"proxmox": {"FAKE_DIE": "first"}})
        sup.start()
        try:
            for n in ("linux", "proxmox", "opnsense"):
                await wait_state(sup.runtimes[n])
            # killing proxmox on first call
            with pytest.raises(Exception):
                await sup.call("proxmox", "ok_tool", {}, timeout=10)
            await wait_state(sup.runtimes["proxmox"], states=("error",))
            # neighbour completely unaffected
            assert sup.runtimes["linux"].state == "ready"
            res = await sup.call("linux", "ok_tool", {})
            assert res.content[0].text == "echo:ok_tool"
            # backoff retry happened on its own (new launch)
            end = time.time() + 20
            first = sup.runtimes["proxmox"].launch_count
            while time.time() < end and sup.runtimes["proxmox"].launch_count <= first:
                await asyncio.sleep(0.2)
            assert sup.runtimes["proxmox"].launch_count > first
            assert sup.runtimes["linux"].launch_count == 1  # not restarted
        finally:
            await sup.stop()
    asyncio.run(run())


def test_backend_hang_isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "BACKOFF_START", 0.3)
    monkeypatch.setattr(B, "PING_INTERVAL", 0.3)
    monkeypatch.setattr(B, "PING_TIMEOUT", 0.5)

    async def run():
        sup, _ = make_supervisor(
            tmp_path, BASE_CFG,
            extra_env={"opnsense": {"FAKE_HANG": "first"}})
        sup.start()
        try:
            for n in ("linux", "opnsense"):
                await wait_state(sup.runtimes[n])
            # the wedged call dies either way: our call deadline or the
            # watchdog tearing the session down underneath it
            with pytest.raises(Exception):
                await sup.call("opnsense", "ok_tool", {}, timeout=3)
            # ping watchdog notices the wedged child and marks it error
            await wait_state(sup.runtimes["opnsense"], states=("error",), timeout=15)
            assert sup.runtimes["linux"].state == "ready"
            assert "error" in sup.status("opnsense")["state"]
        finally:
            await sup.stop()
    asyncio.run(run())


def test_init_failure_state_error_not_others(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "BACKOFF_START", 0.3)

    async def run():
        sup, _ = make_supervisor(
            tmp_path, BASE_CFG,
            extra_env={"linux": {"FAKE_DIE": "init"}})
        sup.start()
        try:
            await wait_state(sup.runtimes["linux"], states=("error",))
            await wait_state(sup.runtimes["opnsense"])
            assert "not ready" in sup.status("linux")["error"] or \
                sup.runtimes["linux"].error
        finally:
            await sup.stop()
    asyncio.run(run())


def test_restart_changed_only_touches_changed_backend(tmp_path, monkeypatch):
    monkeypatch.setattr(B, "PING_INTERVAL", 0.3)

    async def run():
        sup, holder = make_supervisor(tmp_path, BASE_CFG)
        sup.start()
        try:
            for n in sup.runtimes:
                await wait_state(sup.runtimes[n])
            old = {k: dict(v) for k, v in holder["cfg"].items()}
            new = {k: dict(v) for k, v in old.items()}
            new["opnsense"] = dict(new["opnsense"], api_key="rotated")
            holder["cfg"] = new
            changed = sup.restart_changed(old, new)
            assert changed == ["opnsense"]
            end = time.time() + 20
            while (time.time() < end
                   and (sup.runtimes["opnsense"].launch_count < 2
                        or sup.runtimes["opnsense"].state != "ready")):
                await asyncio.sleep(0.2)
            assert sup.runtimes["opnsense"].launch_count == 2
            assert sup.runtimes["opnsense"].state == "ready"
            assert sup.runtimes["linux"].launch_count == 1
            assert sup.runtimes["proxmox"].launch_count == 1
            # an unrelated PUT restarts nothing
            same = {k: dict(v) for k, v in new.items()}
            assert sup.restart_changed(new, same) == []
        finally:
            await sup.stop()
    asyncio.run(run())


def test_disabled_backend_off_and_unconfigured_off(tmp_path):
    async def run():
        cfg = {k: dict(v) for k, v in BASE_CFG.items()}
        cfg["linux"] = dict(cfg["linux"], enabled=False)
        cfg["proxmox"] = dict(cfg["proxmox"], token_secret="")  # not configured
        sup, _ = make_supervisor(tmp_path, cfg)
        sup.start()
        try:
            await wait_state(sup.runtimes["linux"], states=("off",))
            await wait_state(sup.runtimes["proxmox"], states=("off",))
            await wait_state(sup.runtimes["opnsense"])
            st = sup.status("proxmox")
            assert st["state"] == "off" and st["configured"] is False
        finally:
            await sup.stop()
    asyncio.run(run())


def test_known_hosts_has_token_parsing():
    text = (
        "# comment\n"
        "\n"
        "eve ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA\n"
        "[pve.example.com]:2222,198.51.100.9 ssh-ed25519 AAAA\n"
        "@cert-authority *.example.com ssh-ed25519 AAAA\n"
    )
    kh = BackendSupervisor._known_hosts_has
    assert kh(text, "eve")
    assert kh(text, "[pve.example.com]:2222")
    assert kh(text, "198.51.100.9")
    assert kh(text, "*.example.com")
    assert not kh(text, "eve2")
    assert not kh(text, "pve.example.com")  # bracketed form only


def test_prefetch_host_keys_offline_graceful(tmp_path):
    """Unreachable host: warning only, known_hosts stays without the host."""
    sup, _ = make_supervisor(tmp_path, BASE_CFG, init_timeout=5, call_timeout=5)
    sup.keyscan_enabled = True
    hosts = [{"alias": "far", "host": "192.0.2.1", "user": "user", "port": 2}]
    asyncio.run(sup._prefetch_host_keys(hosts))  # port 2: connection refused fast
    path = tmp_path / "ssh" / "known_hosts"
    content = path.read_text() if path.exists() else ""
    assert "192.0.2.1" not in content


def test_prefetch_host_keys_disabled_is_noop(tmp_path):
    sup, _ = make_supervisor(tmp_path, BASE_CFG, init_timeout=5, call_timeout=5)
    sup.keyscan_enabled = False
    asyncio.run(sup._prefetch_host_keys(
        [{"alias": "eve", "host": "192.0.2.10", "user": "user"}]))
    path = tmp_path / "ssh" / "known_hosts"
    content = path.read_text() if path.exists() else ""
    assert "192.0.2.10" not in content
