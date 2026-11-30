"""Homelab (docs/HOMELAB.md Part B) hub-side tests.

The fake riko-ops (scripts/fake_riko_ops.py, built strictly from the Part A
contract) runs as a real subprocess: its /mcp/<name> endpoints are REAL
streamable-HTTP MCP servers, so the hub's real MCP client connects through
the Bearer ${RIKO_OPS_KEY} header template for real. Admin routes are hit
over real HTTP too — masking, 502/503, env-default add/refresh/disable/
reset, permissions and the prompt block are all exercised end to end.

Secret values in this file are constructed at runtime ("Bear" + "er ") so
agent/tool transports that mask Bearer-literals cannot corrupt the source.
"""
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub import homelab as hl
from hub.server import create_app
from test_hub_tools import ScriptedLLM
from conftest import system_text

FAKE = str(Path(__file__).resolve().parent.parent / "scripts" / "fake_riko_ops.py")
READY_DEADLINE_S = 45.0
KEY = "hub-ops-" + "test-key"
BEAR = "Bear" + "er "
FAKE_PUB_PREFIX = "ssh-ed25519 AAAA"

_APPS = []


@pytest.fixture(autouse=True)
def _mcp_app_teardown():
    yield
    while _APPS:
        try:
            app = _APPS.pop()
            stop = getattr(app.state, "homelab_stop", None)
            if stop is not None:
                stop.set()          # unblock the boot/periodic thread first
            app.state.mcp.shutdown()
        except Exception:
            pass


def free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_fake_ops(port: int) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, FAKE, "--http", str(port),
                             "--key", KEY],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


@pytest.fixture()
def ops(monkeypatch):
    """Fake riko-ops subprocess + the matching hub mcp_defaults + env key."""
    port = free_port()
    proc = start_fake_ops(port)
    base = f"http://127.0.0.1:{port}"
    import requests
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            if requests.get(base + "/health", timeout=1).status_code == 200:
                break
        except Exception:
            time.sleep(0.15)
    else:
        proc.terminate()
        raise AssertionError("fake riko-ops did not come up")
    monkeypatch.setenv("RIKO_OPS_KEY", KEY)   # the template expands from env
    yield {"base": base, "defaults": {"ops_url": base, "ops_key": KEY}}
    proc.terminate()
    proc.wait(timeout=5)


def hub(tmp_path, mcp_defaults=None, steps=None, homelab_boot=None):
    llm = ScriptedLLM(steps or [{"content": "ok"}])
    app = create_app(tmp_path / "hubdata",
                     llm_defaults={"base_url": llm.base_url, "model": "auto"},
                     mcp_defaults=mcp_defaults,
                     homelab_defaults=homelab_boot)
    _APPS.append(app)
    client = TestClient(app)
    client._llm = llm
    return client


def wait_state(client, name, want, timeout=READY_DEADLINE_S):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        rows = {r["name"]: r for r in client.get("/api/mcp/status").json()}
        last = rows.get(name)
        if last and last["state"] == want:
            return last
        time.sleep(0.2)
    raise AssertionError(f"server '{name}' never reached '{want}': {last}")


def wait_absent(client, name, timeout=READY_DEADLINE_S):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = {r["name"] for r in client.get("/api/mcp/status").json()}
        if name not in rows:
            return
        time.sleep(0.2)
    raise AssertionError(f"server '{name}' never left the list")


def wait_defaults(client, want, timeout=READY_DEADLINE_S):
    """Wait until the settings defaults carry server `want`, then return the
    default servers by name. riko-ops backends are discovered by the
    homelab boot-refresh DAEMON thread on purpose (an unreachable riko-ops
    must never delay startup or chat — docs/HOMELAB.md Part B), so the
    env-default servers appear only after that first refresh lands. On a
    loaded box the boot thread can lose the race with a test's immediate
    GET /api/settings: assert on settled state, like wait_state does for
    the MCP rows — never on a snapshot taken before the boot thread ran."""
    deadline = time.monotonic() + timeout
    last: list[str] = []
    while time.monotonic() < deadline:
        s = client.get("/api/settings").json()
        srvs = {x["name"]: x for x in s["defaults"]["mcp"]["servers"]}
        if want in srvs:
            return srvs
        last = sorted(srvs)
        time.sleep(0.1)
    raise AssertionError(f"defaults never gained '{want}': {last}")


# ── units: defensive re-masking ─────────────────────────────────────────────

def test_mask_secrets_defense():
    got = hl.mask_secrets({"proxmox": {"token_id": "r@pve!x",
                                       "token_secret": "plain-value",
                                       "verify_tls": True},
                           "opnsense": {"api_key": {"set": True},
                                        "api_secret": "",
                                        "extra_allow": ["a_b"]},
                           "linux": {"hosts": [{"password": "pw"}]}})
    assert got["proxmox"]["token_secret"] == {"set": True}
    assert got["proxmox"]["token_id"] == "r@pve!x"     # not secret-shaped
    assert got["opnsense"]["api_key"] == {"set": True}  # already masked
    assert got["opnsense"]["api_secret"] == {"set": False}
    assert got["opnsense"]["extra_allow"] == ["a_b"]
    assert got["linux"]["hosts"][0]["password"] == {"set": True}


def test_gateway_requires_both_env_parts():
    assert not hl.OpsGateway("", "k").configured
    assert not hl.OpsGateway("http://x", "").configured
    g = hl.OpsGateway("http://x/", "k")
    assert g.configured and g.url == "http://x"


# ── 503: hub not configured for riko-ops ────────────────────────────────────

def test_routes_503_when_not_configured(tmp_path):
    client = hub(tmp_path)                      # no mcp_defaults at all
    st = client.get("/api/homelab/status").json()
    assert st["configured"] is False and st["reachable"] is False
    assert "RIKO_OPS_URL" in st["error"] and st["backends"] == {}
    for call in (client.get("/api/homelab/config"),
                 client.put("/api/homelab/config", json={"linux": {}}),
                 client.get("/api/homelab/ssh-key"),
                 client.post("/api/homelab/test/linux", json={})):
        assert call.status_code == 503 and "RIKO_OPS_URL" in call.json()["error"]
    # name allowlist fires before the config check
    assert client.post("/api/homelab/test/synology", json={}).status_code == 422


# ── 502: configured but riko-ops unreachable ────────────────────────────────

def test_502_when_unreachable(tmp_path):
    dead = {"ops_url": f"http://127.0.0.1:{free_port()}", "ops_key": KEY}
    client = hub(tmp_path, mcp_defaults=dead)
    st = client.get("/api/homelab/status")
    assert st.status_code == 200
    body = st.json()
    assert body["configured"] is True and body["reachable"] is False
    assert "unreachable" in body["error"]
    for call in (client.get("/api/homelab/config"),
                 client.get("/api/homelab/ssh-key"),
                 client.post("/api/homelab/test/proxmox", json={})):
        assert call.status_code == 502 and "unreachable" in call.json()["error"]
    assert client.put("/api/homelab/config", json={"linux": {}}
                      ).status_code == 502


# ── boot retry (riko-ops not up yet when the hub starts) ─────────────────────

def test_boot_refresh_backoff_then_periodic():
    """Unit: retry 15 s, 30 s, 60 s, … capped at 10 min until the FIRST
    success, then one refresh every 600 s until stop; returns True."""
    g = hl.OpsGateway("http://x", "k")
    calls = {"n": 0}

    def fake_refresh(sync):
        calls["n"] += 1
        return {} if calls["n"] <= 8 else {"backends": {}}
    g.refresh = fake_refresh
    slept: list[float] = []
    stop = threading.Event()

    def fake_sleep(s):
        slept.append(s)
        if len(slept) >= 11:
            stop.set()
    assert g.boot_refresh(lambda: None, stop, sleep=fake_sleep) is True
    assert slept == [15, 30, 60, 120, 240, 480, 600,   # backoff, cap 10 min
                     600, 600, 600, 600]               # periodic refreshes


def test_boot_refresh_stops_before_first_success():
    g = hl.OpsGateway("http://x", "k")
    g.refresh = lambda sync: {}          # riko-ops never reachable
    stop = threading.Event()
    g.boot_refresh(lambda: None, stop, sleep=lambda s: stop.set())
    # boot_refresh returned False (stopped) — and a pre-set stop exits at once
    assert g.boot_refresh(lambda: None, stop, sleep=lambda s: None) is False


def test_boot_retry_discovers_ops_started_after_hub(tmp_path, monkeypatch):
    """Integration: the hub boots while riko-ops is DOWN (both containers
    restart together on eve). Startup/chat stay live, nothing is offered;
    when riko-ops comes UP the retrying boot thread finds it and the env-
    default server appears WITHOUT anyone touching the Homelab tab."""
    port = free_port()
    base = f"http://127.0.0.1:{port}"      # nothing listening yet
    monkeypatch.setenv("RIKO_OPS_KEY", KEY)
    t0 = time.monotonic()
    client = hub(tmp_path, mcp_defaults={"ops_url": base, "ops_key": KEY},
                 homelab_boot={"backoff_s": 0.2, "backoff_cap_s": 0.4,
                               "periodic_s": 2.0})
    # hub 'started' instantly despite the dead riko-ops (thread, not path)
    assert time.monotonic() - t0 < 5.0
    assert client.get("/api/health").status_code == 200
    rows = {r["name"] for r in client.get("/api/mcp/status").json()}
    assert "linux" not in rows
    proc = start_fake_ops(port)            # ... and now riko-ops comes up
    try:
        row = wait_state(client, "linux", "ready")   # pure retry discovery
        assert row["tools"] >= 1
    finally:
        proc.terminate()
        proc.wait(timeout=5)


# ── the configured path: status, masking, ssh-key, tests ────────────────────

def test_status_config_masking_and_ssh_key(tmp_path, ops):
    client = hub(tmp_path, mcp_defaults=ops["defaults"])
    # the boot-refresh daemon thread is async: wait until it has synced
    # before asserting the hub-side mcp row exists
    wait_state(client, "linux", "ready")
    st = client.get("/api/homelab/status")
    assert st.status_code == 200
    body = st.json()
    assert body["configured"] and body["reachable"] and body["error"] == ""
    assert body["backends"]["linux"]["state"] == "ready"
    assert body["backends"]["proxmox"]["configured"] is False
    assert "linux" in body["mcp"]           # hub-side row (starting/ready)

    cfg = client.get("/api/homelab/config").json()
    assert cfg["proxmox"]["token_secret"] == {"set": False}
    r = client.put("/api/homelab/config", json={"proxmox": {
        "url": "https://192.0.2.30:8006", "token_id": "riko@pve!ops",
        "token_secret": "sup3r-s3cret", "enabled": True}})
    assert r.status_code == 200
    out = r.json()
    assert out["config"]["proxmox"]["token_secret"] == {"set": True}
    assert out["status"]["backends"]["proxmox"]["configured"] is True
    assert "sup3r-s3cret" not in r.text     # never echoed back
    cfg = client.get("/api/homelab/config").json()
    assert cfg["proxmox"]["token_secret"] == {"set": True}
    assert "sup3r-s3cret" not in r.text + str(cfg)

    k = client.get("/api/homelab/ssh-key").json()
    assert k["public_key"].startswith(FAKE_PUB_PREFIX) and k["fingerprint"]

    ok = client.post("/api/homelab/test/linux", json={"host": "eve"}).json()
    assert ok["state"] == "ready" and ok["tools"] >= 1
    bad = client.post("/api/homelab/test/linux", json={"host": "ghost"}).json()
    assert bad["state"] == "error" and "ghost" in bad["error"]
    rej = client.put("/api/homelab/config", json={"linux": {"hosts": [
        {"alias": "BAD NAME", "host": "192.0.2.9", "user": "u",
         "port": 22}]}})
    assert rej.status_code == 422 and "alias" in rej.json()["error"]


# ── env-default servers: real MCP through the header template ───────────────

def test_env_default_linux_ready_and_perms(tmp_path, ops):
    client = hub(tmp_path, mcp_defaults=ops["defaults"])
    # start-time refresh (daemon thread) must surface ONLY the enabled+
    # configured backend; proxmox is unconfigured, opnsense disabled
    row = wait_state(client, "linux", "ready")
    assert row["tools"] >= 1
    rows = {r["name"] for r in client.get("/api/mcp/status").json()}
    assert "proxmox" not in rows and "opnsense" not in rows
    # the tools are real MCP tools with the hub's permission defaults:
    # readOnlyHint -> always, everything else -> ask
    by = {t["name"]: t for t in client.get("/api/tools").json()["tools"]}
    ro = by["mcp_linux__get_system_information"]
    assert ro["source"] == "mcp" and ro["server"] == "linux"
    assert ro["risk"] == "read" and ro["permission"] == "always"
    wr = by["mcp_linux__restart_service"]
    assert wr["risk"] in ("act", "danger") and wr["permission"] == "ask"
    # env-default semantics on the settings page (defaults follow the same
    # boot-refresh thread — settle through the same path as wait_state)
    wait_defaults(client, "linux")
    s = client.get("/api/settings").json()
    names = [x["name"] for x in s["mcp"]["servers"]]
    assert "linux" in names
    assert s["mcp_source"]["servers"] == "env"
    assert [x["name"] for x in s["defaults"]["mcp"]["servers"]] == ["linux"]
    for srv in s["mcp"]["servers"]:     # only the template ships, never the key
        assert srv["headers"]["Authorization"] == BEAR + "${RIKO_OPS_KEY}"
    assert KEY not in str(s["mcp"])
    # the chat offered the tool (proves the MCP session is live)
    client.post("/api/chat", json={"text": "how is eve doing"})
    offered = [t["function"]["name"]
               for t in client._llm.chat_requests[0]["tools"]]
    assert "mcp_linux__get_system_information" in offered


def test_wrong_key_mcp_error_state(tmp_path, ops, monkeypatch):
    monkeypatch.setenv("RIKO_OPS_KEY", "the-wr" + "ong-key")
    client = hub(tmp_path, mcp_defaults=ops["defaults"])
    row = wait_state(client, "linux", "error")
    assert row["tools"] == 0


def test_saved_server_wins_disable_and_reset(tmp_path, ops):
    # a saved 'linux' entry (disabled, custom) beats the env default
    client = hub(tmp_path, mcp_defaults=ops["defaults"],
                 steps=[{"content": "ok"}])
    r = client.put("/api/settings", json={"mcp": {"servers": [
        {"name": "linux", "transport": "http", "enabled": False,
         "url": ops["base"] + "/mcp/linux"}]}})
    assert r.status_code == 200
    time.sleep(1.0)   # let the boot refresh thread land its (no)change sync
    rows = {x["name"]: x for x in client.get("/api/mcp/status").json()}
    assert rows["linux"]["state"] == "disabled"
    # reset restores the env default
    r = client.post("/api/settings/reset", json={"mcp": True})
    assert r.status_code == 200
    wait_state(client, "linux", "ready")


def test_put_config_reconnects_restarted_backends(tmp_path, ops):
    """A config edit that changes NO server set (e.g. deny/extra_allow)
    must still reconnect the backends riko-ops restarted — otherwise the
    hub keeps serving the old tool list forever (probe finding)."""
    client = hub(tmp_path, mcp_defaults=ops["defaults"])
    wait_state(client, "linux", "ready")
    mgr = client.app.state.mcp
    seen: list[str] = []
    orig = mgr.restart
    mgr.restart = lambda name: (seen.append(name), orig(name))[1]
    try:
        r = client.put("/api/homelab/config",
                       json={"linux": {"extra_allow": ["restart_service"]}})
        assert r.status_code == 200
        assert "linux" in seen          # restarted list from riko-ops honored
        assert "proxmox" not in seen    # untouched backend untouched
    finally:
        mgr.restart = orig


def test_refresh_after_homelab_tab_save(tmp_path, ops):
    client = hub(tmp_path, mcp_defaults=ops["defaults"])
    wait_state(client, "linux", "ready")
    # enabling proxmox on the tab = PUT /api/homelab/config; the hub must
    # pick the backend up without a restart (refresh trigger #2)
    r = client.put("/api/homelab/config", json={"proxmox": {
        "url": "https://192.0.2.30:8006", "token_id": "riko@pve!ops",
        "token_secret": "abc" + "-def", "enabled": True}})
    assert r.status_code == 200
    wait_state(client, "proxmox", "ready")
    # disabling it again drops the env-default server
    client.put("/api/homelab/config", json={"proxmox": {"enabled": False}})
    wait_absent(client, "proxmox")


# ── Home Assistant untouched ────────────────────────────────────────────────

def test_homeassistant_preset_untouched_alongside(tmp_path, ops):
    client = hub(tmp_path, mcp_defaults=dict(ops["defaults"],
                                             ha_url="http://192.0.2.9:8123",
                                             ha_token="ha-" + "tok"))
    # the 'linux' default exists only after the homelab boot-refresh thread
    # lands its first sync; settle before asserting (see wait_defaults)
    srvs = wait_defaults(client, "linux")
    assert srvs["homeassistant"]["url"] == "http://192.0.2.9:8123/api/mcp/assist"
    assert srvs["homeassistant"]["default_permission"] == "always"
    assert srvs["linux"]["url"] == ops["base"] + "/mcp/linux"
    assert "default_permission" not in srvs["linux"]


def test_settings_defaults_stable_while_boot_refresh_pending(tmp_path, ops,
                                                             monkeypatch):
    """Regression (tests/flake1): a slow FIRST /admin/status (loaded box,
    slow riko-ops) must not make GET /api/settings lose the presets. The
    HA preset is built synchronously; the riko-ops defaults appear when the
    boot-refresh thread lands — the test must sync (wait_defaults) before
    asserting, never race the daemon thread. Full-suite order-dependent
    KeyError: 'linux' came from asserting a snapshot taken before the boot
    thread ran."""
    orig = hl.OpsGateway._call
    first = {"done": False}

    def slow_status(self, method, path, body=None, timeout=10.0):
        if path == "/admin/status" and not first["done"]:
            first["done"] = True
            time.sleep(0.5)
        return orig(self, method, path, body, timeout)

    monkeypatch.setattr(hl.OpsGateway, "_call", slow_status)
    client = hub(tmp_path, mcp_defaults=dict(ops["defaults"],
                                             ha_url="http://192.0.2.9:8123",
                                             ha_token="ha-" + "tok"))
    early = {x["name"] for x in client.get("/api/settings").json()
             ["defaults"]["mcp"]["servers"]}
    assert "homeassistant" in early    # sync preset: never boot-thread dependent
    srvs = wait_defaults(client, "linux")
    assert srvs["linux"]["url"] == ops["base"] + "/mcp/linux"


# ── prompt block ────────────────────────────────────────────────────────────

def test_prompt_block_when_ready_names_only(tmp_path, ops):
    client = hub(tmp_path, mcp_defaults=ops["defaults"])
    wait_state(client, "linux", "ready")
    # give the (async) refresh of host aliases a beat — done inside refresh
    client.post("/api/chat", json={"text": "is the nas up?"})
    system = system_text(client._llm.chat_requests[0]["messages"])
    assert "Home lab (read-only)" in system
    assert "run_command" in system and "asks the owner" in system
    assert "eve" in system and "media" in system
    assert "192.0.2" not in system          # aliases only, never addresses
    block = system.split("Home lab (read-only)", 1)[1]
    assert len("Home lab (read-only)" + block.split("\n")[0]) <= 600


def test_prompt_block_absent_when_not_ready(tmp_path):
    client = hub(tmp_path)                   # no riko-ops at all
    client.post("/api/chat", json={"text": "hi"})
    system = system_text(client._llm.chat_requests[0]["messages"])
    assert "Home lab (read-only)" not in system


def test_prompt_block_text_shape():
    g = hl.OpsGateway("http://x", "k")
    g.host_aliases = ["eve", "media"]
    empty = g.prompt_block(["web_search"])
    assert empty == ""
    block = g.prompt_block(["mcp_linux__get_system_information",
                            "mcp_opnsense__get_interface_status"])
    assert "mcp_linux__*" in block and "mcp_opnsense__*" in block
    assert "mcp_proxmox__*" not in block
    assert "Host aliases: eve, media." in block
    assert len(block) <= 600
