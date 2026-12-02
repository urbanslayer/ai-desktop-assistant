"""CB1 context-budget tests: always-set tool-spec bytes, info retention,
find_tools, semantic gating, dropped-parameter executor defaults."""
import asyncio
import json

import pytest

import hub.mcpmanager as mcpmanager
import hub.server as server
import hub.tool_gate as tool_gate
from hub import ha_meta
from conftest import make_hub


def _raw(name, **props):
    return {"name": name, "description": name,
            "inputSchema": {"type": "object", "properties": props}}


RAW_HA = [
    "homeassistant__GetLiveContext", "intent__HassTurnOn", "intent__HassTurnOff",
    "light__HassLightSet", "climate__HassClimateSetTemperature",
    "intent__HassSetPosition", "intent__HassStopMoving",
    "intent__HassCancelAllTimers", "assist_satellite__HassBroadcast",
    "llm__GetDateTime", "system_health__get_system_info",
    "config__get_config_entries", "config__reload_config_entry",
    "config__search_integrations", "search__search",
    "homeassistant__search_actions", "homeassistant__call_action",
    "homeassistant__get_entity", "template__get_template",
    "homeassistant__check_config", "logbook__get_entity_history",
    "system_log__get_log_entries", "homeassistant__get_area",
    "homeassistant__list_areas",
]


def _install_fake_ha(hub, extra=None):
    raw = [(_raw(n), f"mcp:{n}") for n in RAW_HA] + list(extra or [])
    hub.mcp.tools["homeassistant"] = raw
    hub.mcp.descriptors["homeassistant"] = {
        "name": "homeassistant", "kind": "mcp", "enabled": True,
        "online": True, "connected": True, "tools": len(raw),
        "disabled_tools": [], "tool_meta": {},
        "ha_voice_exposed": {n.split("__", 1)[1] for n in RAW_HA},
    }


def _always_set_chars(client):
    """Exactly how GET /api/prompt/breakdown computes the always-set
    tool-spec text (tools_rules + mcp_prompts)."""
    blocks = {b["name"]: b["chars"] for b in
              client.get("/api/prompt/breakdown").json()["blocks"]}
    return blocks["tools_rules"] + blocks["mcp_prompts"], blocks


# ---------------------------------------------------------------- pinned budget

def test_always_set_hub_ha_specs_pinned_under_5100(tmp_path):
    # CB1: the always-set hub core + HA meta tool array was 8560 chars for
    # 13 specs; the budget after trimming is <= 5100 (reviewer gate).
    client, hub, _ = make_hub(tmp_path)
    _install_fake_ha(hub)
    always, _ = _always_set_chars(client)
    assert always <= 5100, f"always-set spec chars {always} exceeds 5100"


def test_always_set_specs_keep_model_critical_info(tmp_path):
    """Trimming must keep what the model needs: enum values, formats,
    result shapes — persona text/appearance are not in here at all."""
    client, hub, _ = make_hub(tmp_path)
    _install_fake_ha(hub)
    rules = client.get("/api/tools").json()
    by_name = {t["name"]: t for t in rules}
    # timer keeps the accepted time formats
    timer_props = by_name["timer"]["parameters"]["properties"]
    assert "2026-11-05T14:30:00+00:00" in timer_props["time"]["description"]
    assert set(timer_props["cancel_on"]["items"]["enum"]) == {
        "chat.user_message", "chat.read"}
    # ha_control keeps its action enum values
    ha_control = by_name["ha_control"]["parameters"]["properties"]
    assert "broadcast" in ha_control["action"]["enum"]
    # weather keeps the days bound and hourly flag
    w = by_name["weather"]["parameters"]["properties"]
    assert w["days"]["maximum"] == 7 and "hourly" in w


# ------------------------------------------------------- dropped-param defaults

def test_weather_executor_defaults_without_dropped_params(tmp_path):
    """max_results was dropped from the web_search schema and sort/timeout
    style flags from others; executors keep hardcoded defaults and the
    tool still succeeds (and a caller who hallucinates the param works)."""
    from hub.tools.web import run_fetch_page, run_web_search
    import hub.tools.web as webmod

    calls = []

    class Resp:
        status_code = 200
        text = "<html><body>hello</body></html>"

        def raise_for_status(self):
            pass

    class Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, params=None, **kw):
            calls.append((url, params))
            return Resp()

    webmod.httpx.Client = Client
    try:
        out = run_web_search("test", {"url": "http://192.0.2.1", "name": "s"})
        assert out["ok"] and len(out["results"]) == 0
        # executor applied its hardcoded default when max_results was absent
        assert calls[-1][1].get("limit") is not None
        out2 = run_fetch_page({"url": "http://192.0.2.1/x",
                               "max_chars": 5000})  # dropped param ignored->default
        assert out2["ok"]
    finally:
        webmod.httpx.Client = __import__("httpx").Client


# ------------------------------------------------------------- find_tools meta

def _turn_specs(client, message, device_id="d1"):
    r = client.post("/api/chat/turn-specs", json={"message": message,
                                                  "device_id": device_id})
    assert r.status_code == 200, r.text
    return r.json()


def test_find_tools_always_offered(tmp_path):
    client, hub, _ = make_hub(tmp_path)
    turn = _turn_specs(client, "hi")
    names = [s["function"]["name"] for s in turn["tools"]]
    assert "find_tools" in names
    # deterministic position: hub core block, before HA meta tools
    assert names.index("find_tools") < names.index("ha_state")


def test_find_tools_returns_ts_signatures_and_appends(tmp_path):
    """'play a song' with music gated out: find_tools returns compact TS
    signatures, and the next step's array = previous array + appended
    specs (prefix byte-identical)."""
    client, hub, _ = make_hub(tmp_path)
    _install_fake_ha(hub)
    turn = _turn_specs(client, "play a song")
    names = [s["function"]["name"] for s in turn["tools"]]
    assert "spotify_play" not in names  # gated out this turn
    res = client.post("/api/tools/execute",
                      json={"name": "find_tools",
                            "arguments": {"query": "play a song"}})
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["ok"] and out["result"]["found"]
    sig = out["result"]["tools"][0]
    assert sig.startswith("spotify_play(") and "Play music on Spotify" in sig
    assert 'kind?: "track"|"album"|"playlist"|"artist"' in sig
    assert len(out["result"]["tools"]) <= 3
    # next step: previous array + spotify specs appended at the END
    turn2 = _turn_specs(client, "play a song", found_tools=["spotify_play",
                                                            "spotify_control"])
    names2 = [s["function"]["name"] for s in turn2["tools"]]
    assert names2[:len(names)] == names  # prefix unchanged (cache preserved)
    assert set(names2) - set(names) == {"spotify_play", "spotify_control"}


def test_find_tools_never_sees_other_devices_client_tools(tmp_path):
    client, hub, _ = make_hub(tmp_path)
    # d2 advertises a camera client tool; d1 asks about it via find_tools
    r = client.post("/api/devices/register", json={
        "device_id": "d2", "name": "Phone", "os": "android",
        "platform": "android", "client_tools": [{
            "name": "camera_snap", "description": "take a photo",
            "parameters": {"type": "object", "properties": {}}}]})
    assert r.status_code == 200, r.text
    res = client.post("/api/tools/execute",
                      json={"name": "find_tools",
                            "arguments": {"query": "camera take a photo"}})
    names = json.dumps(res.json()["result"])
    assert "camera_snap" not in names


# --------------------------------------------------------- gating regression table

@pytest.mark.parametrize("phrase,absent", [
    ("what time is it", ["spotify_play", "tidal_search", "ha_logs",
                         "create_animation", "reading_list"]),
    ("what's the weather tomorrow", ["spotify_play", "ha_logs",
                                     "create_animation"]),
    ("turn off the lamp", ["spotify_play", "create_animation",
                           "reading_list"]),
    ("set a timer for 10 minutes", ["spotify_play", "ha_logs",
                                    "create_animation"]),
])
def test_common_phrases_never_open_device_packs(tmp_path, phrase, absent):
    client, hub, _ = make_hub(tmp_path)
    _install_fake_ha(hub)
    names = [s["function"]["name"] for s in _turn_specs(client, phrase)["tools"]]
    for n in absent:
        assert n not in names, f"{n} opened for plain phrase {phrase!r}"


def test_play_something_specific_opens_music(tmp_path):
    client, hub, _ = make_hub(tmp_path)
    _install_fake_ha(hub)
    names = [s["function"]["name"] for s in _turn_specs(client, "play some music")["tools"]]
    assert "spotify_play" in names and "tidal_search" in names
    names = [s["function"]["name"] for s in _turn_specs(client, "play something")["tools"]]
    assert "spotify_play" not in names


def test_ops_words_open_packs_semantically(tmp_path):
    client, hub, _ = make_hub(tmp_path)
    _install_fake_ha(hub)
    extra = [(_raw("proxmox__list_vms", vmid={"type": "integer"},
                   name={"type": "string"}), "mcp:proxmox__list_vms")]
    _install_fake_ha(hub, extra)
    hub.mcp.descriptors["proxmox"] = {
        "name": "proxmox", "kind": "mcp", "enabled": True, "online": True,
        "connected": True, "tools": 1, "disabled_tools": [], "tool_meta": {},
        "ha_voice_exposed": set()}
    mcpmanager.rebuild_packs()
    names = [s["function"]["name"] for s in
             _turn_specs(client, "is my vm backup job stuck? check the firewall rules")["tools"]]
    assert "proxmox__list_vms" in names
