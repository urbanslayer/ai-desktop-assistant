"""HA1: the compact Home Assistant meta-tools (hub/ha_meta.py).

The LLM sees ~5 meta-tools (~900 est tokens) instead of the MCP server's
21 raw schemas (~16.3k openai chars / ~5.7k tokens on the live pack); the
meta-tools dispatch onto the SAME MCP connection, so HA's Assist exposure
stays the permission model — the hub never talks to HA's REST API.

Coverage here:
  * schema budget of the meta pack (and the live raw pack it replaces)
  * every meta action -> the right raw tool + arguments (fake MCP manager)
  * toggle decides from the live context, unexposed names -> HA's error
    passes through verbatim-but-short
  * backend-down message (no crash, no REST fallback anywhere)
  * auto-reconnect after the backend 502s (the live HA-down incident: the
    pack stayed state=error until a manual /restart)
  * tools/list health probe replaced the deprecated ping keepalive
  * expose=raw brings the raw pack back (validate + e2e)
"""
import inspect
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hub import ha_meta, mcpmanager
from hub.server import create_app
from hub.tools.registry import openai_tools
from test_hub_homeassistant import (FIXTURE, HINT_MARKER, free_port,
                                    wait_state)
from test_hub_tools import ScriptedLLM, call_step
from conftest import system_text

SERVERS = [{"name": "homeassistant", "transport": "http", "enabled": True,
            "url": "http://x/api/mcp"}]

# the 21 raw tools captured live 2026-11-30 (serverInfo home-assistant)
BASE_21 = [
    "homeassistant__GetLiveContext", "intent__HassTurnOn",
    "intent__HassTurnOff", "light__HassLightSet",
    "climate__HassClimateSetTemperature", "intent__HassSetPosition",
    "intent__HassStopMoving", "intent__HassCancelAllTimers",
    "assist_satellite__HassBroadcast", "llm__GetDateTime",
    "system_health__get_system_info", "config__get_config_entries",
    "config__reload_config_entry", "config__search_integrations",
    "search__search", "homeassistant__search_actions",
    "homeassistant__call_action", "homeassistant__render_template",
    "history__get_history", "system_log__get_entries", "hassio__get_logs",
]
MEDIA_TOOLS = ["media_player__HassMediaPause", "media_player__HassMediaUnpause",
               "media_player__HassMediaNext", "media_player__HassMediaPrevious",
               "media_player__HassMediaStop", "media_player__HassSetVolume"]

CTX = Path(__file__).resolve().parent / "fixtures" / "ha_live_context.txt"


def glc_text() -> str:
    return json.dumps({"result": CTX.read_text(encoding="utf-8")})


class FakeManager:
    """Stands in for MCPManager: records dispatches, answers like the pool."""

    def __init__(self, tools=None, responses=None, down=False):
        self.tools = BASE_21 if tools is None else tools
        self.responses = responses or {}
        self.down = down
        self.calls: list[tuple[str, dict]] = []

    def tool_names_by_server(self):
        return {"homeassistant": list(self.tools)} if not self.down else {}

    def call(self, server, tool, arguments, timeout):
        assert server == "homeassistant"
        self.calls.append((tool, arguments))
        if self.down:
            raise RuntimeError(f"MCP server '{server}' is not connected "
                               f"(state: error)")
        r = self.responses.get(tool, {"text": "ok"})
        if isinstance(r, Exception):
            raise r
        return r


def specs(mgr, cfg_extra=None):
    cfg = dict(SERVERS[0], **(cfg_extra or {}))
    return {s.name: s for s in ha_meta.build_meta_specs(mgr, [cfg])}


def payload(text: str) -> dict:
    return {"text": text}


# ── schema budget ───────────────────────────────────────────────────────────

def test_meta_pack_schema_budget():
    """The whole point of HA1: the meta pack must be a fraction of the raw
    21-tool pack it replaces (live capture: 16,325 openai chars)."""
    out = openai_tools(list(specs(FakeManager()).values()))
    chars = len(json.dumps(out, ensure_ascii=False))
    assert len(out) <= 5
    assert chars < 4000, f"meta pack schema grew to {chars} chars"


def test_media_actions_join_only_when_backend_lists_them():
    """The live capture had no media_player tools (no media exposed to
    Assist), so the enum must NOT offer pause/set_volume there — they join
    only when the READY backend actually lists those raw tools."""
    base = specs(FakeManager(tools=list(BASE_21)))
    enum = base["ha_control"].parameters["properties"]["action"]["enum"]
    assert "pause" not in enum and "set_volume" not in enum
    withm = specs(FakeManager(tools=list(BASE_21) + MEDIA_TOOLS))
    enum2 = withm["ha_control"].parameters["properties"]["action"]["enum"]
    assert {"pause", "resume", "next", "previous", "set_volume"} \
        <= set(enum2)


def test_history_and_logs_vanish_without_backend_tools():
    """An older MCP pack (no history/log tools) must not offer actions
    that would fail — the tools themselves drop out."""
    small = [t for t in BASE_21
             if t not in ("history__get_history", "system_log__get_entries",
                          "hassio__get_logs", "search__search",
                          "config__get_config_entries",
                          "config__reload_config_entry",
                          "config__search_integrations",
                          "homeassistant__search_actions",
                          "homeassistant__call_action",
                          "homeassistant__render_template")]
    got = specs(FakeManager(tools=small))
    assert "ha_history" not in got and "ha_logs" not in got
    assert "ha_state" in got and "ha_control" in got
    assert got["ha_admin"].parameters["properties"]["action"]["enum"] \
        == ["date_time", "system_info"]


# ── action -> raw tool + args mapping ───────────────────────────────────────

def test_ha_state_maps_to_live_context():
    mgr = FakeManager(responses={ha_meta.GLC: payload(glc_text())})
    got = specs(mgr)
    out = got["ha_state"].run({"name": "Kitchen light", "domain": "light"})
    assert mgr.calls == [("homeassistant__GetLiveContext",
                          {"name": "Kitchen light", "domain": "light"})]
    assert "Kitchen light" in out["text"]


def test_ha_state_truncates_huge_context():
    mgr = FakeManager(responses={ha_meta.GLC:
                                 payload(json.dumps({"result": "x" * 9000}))})
    out = specs(mgr)["ha_state"].run({})
    assert "truncated at" in out["text"]


@pytest.mark.parametrize("action,args,tool,want", [
    ("on", {"name": "Kitchen light", "area": "Kitchen"},
     "intent__HassTurnOn", {"name": "Kitchen light", "area": "Kitchen"}),
    ("off", {"area": "Kitchen", "domain": "light"},
     "intent__HassTurnOff", {"area": "Kitchen", "domain": "light"}),
    ("set_light", {"name": "Desk", "brightness": 60, "color_temperature": 300},
     "light__HassLightSet",
     {"name": "Desk", "brightness": 60, "temperature": 300}),
    ("set_temperature", {"name": "Thermostat", "temperature": 21.5},
     "climate__HassClimateSetTemperature",
     {"name": "Thermostat", "temperature": 21.5}),
    ("set_position", {"name": "Blinds", "position": 40},
     "intent__HassSetPosition", {"name": "Blinds", "position": 40}),
    ("stop", {"name": "Blinds"}, "intent__HassStopMoving",
     {"name": "Blinds"}),
    ("cancel_timers", {"area": "Kitchen"}, "intent__HassCancelAllTimers",
     {"area": "Kitchen"}),
    ("broadcast", {"message": "dinner is ready"},
     "assist_satellite__HassBroadcast", {"message": "dinner is ready"}),
])
def test_control_actions_map_to_raw_tools(action, args, tool, want):
    mgr = FakeManager()
    got = specs(mgr)["ha_control"].run(dict(action=action, **args))
    assert mgr.calls == [(tool, want)]
    assert "text" in got


def test_volume_maps_when_media_tools_exposed():
    mgr = FakeManager(tools=list(BASE_21) + MEDIA_TOOLS)
    specs(mgr)["ha_control"].run({"action": "set_volume", "name": "Speaker",
                                  "volume": 30})
    assert mgr.calls == [("media_player__HassSetVolume",
                          {"name": "Speaker", "volume_level": 30})]


def test_set_light_needs_a_setting():
    with pytest.raises(Exception) as e:
        specs(FakeManager())["ha_control"].run({"action": "set_light",
                                                "name": "Desk"})
    assert "brightness, color or color_temperature" in str(e.value)


@pytest.mark.parametrize("state,expect", [("'off'", "intent__HassTurnOn"),
                                          ("'on'", "intent__HassTurnOff")])
def test_toggle_decides_from_live_context(state, expect):
    text = ("- names: Target lamp\n  domain: light\n"
            f"  state: {state}\n- names: Other\n  domain: light\n"
            "  state: 'off'\n")
    mgr = FakeManager(responses={ha_meta.GLC:
                                 payload(json.dumps({"result": text}))})
    specs(mgr)["ha_control"].run({"action": "toggle", "name": "Target lamp"})
    assert [t for t, _ in mgr.calls] == [ha_meta.GLC, expect]


def test_ha_history_resolves_names_then_reads_history():
    mgr = FakeManager(responses={
        "search__search": payload('{"results": ["light.kitchen"]}'),
        "history__get_history": payload('{"states": ["on"]}'),
    })
    specs(mgr)["ha_history"].run({"name": "kitchen light", "period": 6})
    assert mgr.calls == [
        ("search__search", {"query": "kitchen light", "type": "entities"}),
        ("history__get_history",
         {"entity_ids": ["light.kitchen"], "period": 6}),
    ]


def test_ha_history_accepts_entity_ids_directly():
    mgr = FakeManager(responses={"history__get_history":
                                 payload("states: on")})
    specs(mgr)["ha_history"].run({"entity_ids": "light.kitchen, sensor.t",
                                  "start_time": "2026-11-30T10:00:00Z"})
    assert mgr.calls == [("history__get_history", {
        "entity_ids": ["light.kitchen", "sensor.t"],
        "start_time": "2026-11-30T10:00:00Z"})]


@pytest.mark.parametrize("action,tool", [("core", "system_log__get_entries"),
                                         ("supervisor", "hassio__get_logs")])
def test_ha_logs_map(action, tool):
    mgr = FakeManager()
    specs(mgr)["ha_logs"].run({"action": action, "level": "ERROR"})
    assert mgr.calls == [(tool, {"level": "ERROR"})]


@pytest.mark.parametrize("action,args,tool,want", [
    ("date_time", {}, "llm__GetDateTime", {}),
    ("system_info", {}, "system_health__get_system_info", {}),
    ("config_entries", {"domain": "hue"}, "config__get_config_entries",
     {"domain": "hue"}),
    ("reload_config_entry", {"entry_id": "abc"},
     "config__reload_config_entry", {"entry_id": "abc"}),
    ("search", {"query": "kitchen", "type": "entities"}, "search__search",
     {"query": "kitchen", "type": "entities"}),
    ("search_integrations", {"query": "hue"}, "config__search_integrations",
     {"query": "hue"}),
    ("search_actions", {"query": "notify"},
     "homeassistant__search_actions", {"query": "notify"}),
    ("call_action", {"target_action": "notify.mobile",
                     "target": '{"entity_id": "light.k"}',
                     "data": '{"message": "hi"}'},
     "homeassistant__call_action",
     {"action": "notify.mobile", "target": {"entity_id": "light.k"},
      "data": {"message": "hi"}}),
    ("render_template", {"template": "{{ 6*7 }}"},
     "homeassistant__render_template", {"template": "{{ 6*7 }}"}),
])
def test_admin_actions_map(action, args, tool, want):
    mgr = FakeManager()
    specs(mgr)["ha_admin"].run(dict(action=action, **args))
    assert mgr.calls == [(tool, want)]


# ── permission model rides the MCP connection, never REST ──────────────────

def test_uniform_raw_permission_inherits_to_meta_tool():
    cfg_extra = {"tool_permissions": {
        "mcp_homeassistant__homeassistant__GetLiveContext": "never",
        "mcp_homeassistant__llm__GetDateTime": "ask",
        "mcp_homeassistant__system_health__get_system_info": "never"}}
    got = specs(FakeManager(), cfg_extra)
    assert got["ha_state"].permission_override == "never"
    # a single uniform override inherits…
    assert got["ha_logs"].permission_override == ""
    # …but MIXED overrides across a meta-tool's raw tools fall through to
    # the server default (no half-gated meta action)
    assert got["ha_admin"].permission_override == ""


def test_backend_down_reports_connection_state_no_crash():
    got = specs(FakeManager(down=True))
    for tool in ("ha_state", "ha_admin"):
        with pytest.raises(Exception) as e:
            got[tool].run({"action": "date_time"} if tool == "ha_admin" else {})
        assert "not connected (state: error)" in str(e.value)


def test_ha_meta_never_touches_ha_rest():
    """The Assist exposure model is enforced by the MCP server — a REST
    import in ha_meta.py would silently bypass it."""
    src = Path(ha_meta.__file__).read_text(encoding="utf-8")
    for forbidden in ("requests", "httpx", "urllib", "aiohttp", "socket"):
        assert f"import {forbidden}" not in src, forbidden
    assert "mcpmanager" in src  # the one and only path to Home Assistant


def test_health_probe_replaced_the_deprecated_ping():
    """ping was removed as of MCP protocol 2026-07-28 (MCPDeprecationWarning
    on every keepalive); tools/list is the supported liveness round-trip."""
    src = inspect.getsource(mcpmanager.MCPManager)
    assert not any("send_ping" in ln and "await" in ln
                   for ln in src.splitlines())
    probe = inspect.getsource(mcpmanager.MCPManager._health_check)
    assert "list_tools()" in probe


# ── expose setting: default + override ──────────────────────────────────────

def test_validate_expose_mode():
    base = {"name": "homeassistant", "transport": "http",
            "url": "http://x"}
    keep = {**base, "expose": "raw"}
    assert mcpmanager.validate_servers([keep], [])[0]["expose"] == "raw"
    assert mcpmanager.validate_servers(
        [{**base, "expose": "meta"}], [])[0]["expose"] == "meta"
    with pytest.raises(ValueError):
        mcpmanager.validate_servers([{**base, "expose": "smart"}], [])
    with pytest.raises(ValueError):
        mcpmanager.validate_servers(
            [{"name": "proxmox", "transport": "http", "url": "http://x",
              "expose": "meta"}], [])
    # absent => per-server default at READ time, never stored
    assert "expose" not in mcpmanager.validate_servers([base], [])[0]
    assert mcpmanager.effective_expose({"name": "homeassistant"}) == "meta"
    assert mcpmanager.effective_expose({"name": "proxmox"}) == "raw"


# ── end-to-end over the fake HA MCP server ─────────────────────────────────

_APPS = []


@pytest.fixture(autouse=True)
def _mcp_app_teardown():
    yield
    while _APPS:
        try:
            _APPS.pop().state.mcp.shutdown()
        except Exception:
            pass


def ha_e2e(tmp_path, steps, servers, mcp_defaults=None, env_extra=None):
    llm = ScriptedLLM(steps)
    app = create_app(tmp_path / "hubdata",
                     llm_defaults={"base_url": llm.base_url,
                                   "model": "auto"},
                     mcp_defaults=mcp_defaults)
    _APPS.append(app)
    client = TestClient(app)
    r = client.put("/api/settings", json={"mcp": {"servers": servers}})
    assert r.status_code == 200, r.text
    client._mcp_llm = llm
    return client


def meta_server(base, tmp_path):
    call_log = tmp_path / "ha_calls.jsonl"
    return {"name": "homeassistant", "transport": "http", "enabled": True,
            "url": f"{base}/api/mcp"}, call_log


def spawn_ha(tmp_path, down=False):
    port = free_port()
    env = dict(os.environ)
    if down:
        marker = tmp_path / "ha_down"
        marker.write_text("down")
        env["HA_DOWN"] = str(marker)
    proc = subprocess.Popen([sys.executable, FIXTURE, "--http", str(port)],
                            stderr=subprocess.DEVNULL, env=env)
    return proc, f"http://127.0.0.1:{port}", env.get("HA_DOWN", "")


def read_calls(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(ln) for ln in
            path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def test_e2e_meta_pack_replaces_raw_pack(tmp_path, monkeypatch):
    srv, call_log = None, tmp_path / "ha_calls.jsonl"
    monkeypatch.setenv("HA_CALL_LOG", str(call_log))  # before Popen copies env
    proc, base, _ = spawn_ha(tmp_path)
    try:
        srv = {"name": "homeassistant", "transport": "http", "enabled": True,
               "url": f"{base}/api/mcp"}
        client = ha_e2e(tmp_path, [
            call_step("ha_state", {}),
            call_step("ha_control", {"action": "on",
                                     "name": "Kitchen light"}),
            call_step("ha_control", {"action": "toggle",
                                     "name": "Hallway light"}),
            {"content": "done"},
        ], servers=[srv])
        wait_state(client, "homeassistant", "ready")
        res = client.post("/api/chat",
                          json={"text": "status? and lights"}).json()
        assert res["reply"] == "done"
        first = client._mcp_llm.chat_requests[0]
        names = [t["function"]["name"] for t in first["tools"]]
        # the meta pack is on offer… CB1 (docs/CONTEXT_BUDGET.md) split it:
        # the state/control duo is always-on, the admin trio is gated and
        # only appended on turns about logs/history/admin (find_tools
        # discovers it otherwise).
        assert {"ha_state", "ha_control"} <= set(names)
        assert not ({"ha_history", "ha_logs", "ha_admin"} & set(names))
        # …and the 21 raw schemas are GONE
        assert not any(n.startswith("mcp_homeassistant__") for n in names)
        system = system_text(first["messages"])
        assert "Instructions from homeassistant" not in system
        assert "ha_state" in system           # the one-line meta hint
        assert HINT_MARKER in system          # speech hint still applies
        # breakdown attributes the meta pack to the HA pack, not hub:core
        bd = client.get("/api/prompt/breakdown").json()
        assert "mcp:homeassistant:meta" in bd["tools"]["by_pack"]
        # CB1: the base array carries only the always-on duo (admin gated)
        assert bd["tools"]["by_pack"]["mcp:homeassistant:meta"]["tools"] == 2
        # the dispatches the fake HA actually received, in order
        calls = read_calls(call_log)
        tools = [c["tool"] for c in calls]
        assert tools == [ha_meta.GLC,
                         "intent__HassTurnOn",
                         ha_meta.GLC,          # toggle reads state first
                         "intent__HassTurnOff"]
        assert calls[1]["arguments"] == {"name": "Kitchen light"}
        assert calls[3]["arguments"] == {"name": "Hallway light"}
        # progress labels read like the raw pack's did
        assert [u["label"] for u in res["tools_used"][:2]] == \
            ["checking the house", "turning on Kitchen light"]
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_e2e_unexposed_entity_error_passes_through(tmp_path, monkeypatch):
    call_log = tmp_path / "ha_calls.jsonl"
    monkeypatch.setenv("HA_CALL_LOG", str(call_log))
    proc, base, _ = spawn_ha(tmp_path)
    try:
        srv, _log = meta_server(base, tmp_path)
        client = ha_e2e(tmp_path, [
            call_step("ha_control", {"action": "on", "name": "Attic lamp"}),
            {"content": "not exposed"},
        ], servers=[srv])
        wait_state(client, "homeassistant", "ready")
        res = client.post("/api/chat",
                          json={"text": "attic?"}).json()
        assert res["reply"] == "not exposed"
        tool_msg = next(m for m in client._mcp_llm.chat_requests[1]["messages"]
                        if m["role"] == "tool")
        # HA's own error text, verbatim-but-short: the fake enforces the
        # Assist exposure list, the hub only ferries the message
        assert "non-exposed" in tool_msg["content"]
        assert len(tool_msg["content"]) < 600
        assert res["tools_used"][0].get("error")
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_e2e_expose_raw_brings_the_raw_pack_back(tmp_path):
    proc, base, _ = spawn_ha(tmp_path)
    try:
        srv, _log = meta_server(base, tmp_path)
        client = ha_e2e(tmp_path, [{"content": "hi"}],
                        servers=[dict(srv, expose="raw")])
        wait_state(client, "homeassistant", "ready")
        assert client.post("/api/chat",
                           json={"text": "hi"}).status_code == 200
        first = client._mcp_llm.chat_requests[0]
        names = [t["function"]["name"] for t in first["tools"]]
        assert "mcp_homeassistant__intent__HassTurnOn" in names
        assert "ha_state" not in names
        # the raw Assist prompt rides along again; status rows carry expose
        system = system_text(first["messages"])
        assert "Instructions from homeassistant:" in system
        rows = {r["name"]: r for r in client.get("/api/mcp/status").json()}
        assert rows["homeassistant"]["expose"] == "raw"
        # an invalid mode is refused (PUT /api/settings reports 422)
        r = client.put("/api/settings", json={"mcp": {"servers": [
            dict(srv, expose="luxe")]}})
        assert r.status_code == 422
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_e2e_auto_reconnect_after_backend_502(tmp_path, monkeypatch):
    """The live incident: HA answered 502 through its reverse proxy, the
    pack went state=error ('ExceptionGroup: unhandled errors in a
    TaskGroup') and NEVER recovered without a manual POST .../restart."""
    for name, val in (("BACKOFF_START_S", 0.2), ("BACKOFF_MAX_S", 0.6),
                      ("CONNECT_TIMEOUT_S", 10.0), ("HEALTH_CHECK_S", 1.0),
                      ("HEALTH_TIMEOUT_S", 5.0), ("ABANDON_GRACE_S", 2.0)):
        monkeypatch.setattr(mcpmanager, name, val)
    call_log = tmp_path / "ha_calls.jsonl"
    monkeypatch.setenv("HA_CALL_LOG", str(call_log))
    proc, base, marker = spawn_ha(tmp_path, down=True)
    try:
        srv, _log = meta_server(base, tmp_path)
        client = ha_e2e(tmp_path, [{"content": "ok"}], servers=[srv])
        row = wait_state(client, "homeassistant", "error", timeout=30)
        assert row["error"] and row["expose"] == "meta"
        # meta-tools are still OFFERED while the backend is down (the owner
        # can chat; a tool call just reports the outage instead of crashing)
        assert client.post("/api/chat",
                           json={"text": "hello"}).status_code == 200
        # HA comes back (the proxy stops 502-ing): NO manual restart — the
        # retry supervisor must reconnect on its own, with backoff
        Path(marker).unlink()
        row = wait_state(client, "homeassistant", "ready", timeout=60)
        assert row["tools"] >= 21
        # and the pack works again end to end
        client._mcp_llm.steps = [call_step("ha_control",
                                           {"action": "on",
                                            "name": "Kitchen light"}),
                                 {"content": "bright again"}]
        client._mcp_llm.chat_requests.clear()
        res = client.post("/api/chat",
                          json={"text": "lights on"}).json()
        assert res["reply"] == "bright again"
        calls = read_calls(call_log)
        assert calls[-1]["tool"] == "intent__HassTurnOn"
    finally:
        proc.terminate()
        proc.wait(timeout=10)
