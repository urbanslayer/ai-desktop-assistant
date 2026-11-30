"""MCP tool-pack gating tests (docs/API.md "Tool-pack gating").

Owner decision: "she should only get those tools when my message is about
them, but keep home assistant". The homelab packs (proxmox/opnsense/linux,
`gating: relevant` by default) are offered only on turns that are about
them; homeassistant and unknown/new servers stay on every turn.

The fake-runtime harness injects ready _Runtime objects straight into
app.state.mcp (no subprocesses), so the whole file runs in milliseconds.
Fake schemas are sized to the real packs (proxmox 31 / opnsense 40 /
homeassistant 21 tools) so the breakdown's token estimate is meaningful.
"""
import pytest
from fastapi.testclient import TestClient

from hub import mcpmanager, tool_gate
from hub.server import create_app
from test_hub_tools import ScriptedLLM

_APPS = []


@pytest.fixture(autouse=True)
def _mcp_app_teardown():
    yield
    while _APPS:
        try:
            _APPS.pop().state.mcp.shutdown()
        except Exception:
            pass


# ── fake MCP servers ──────────────────────────────────────────────────────
# Real pack sizes (measured live: 118 schemas ≈ 18.6k tokens overall).
PACKS = {
    "proxmox": 31,
    "opnsense": 40,
    "homeassistant": 21,
}
_BIG_SCHEMA = {  # ~700 chars of JSON — close to a real MCP input_schema
    "type": "object",
    "properties": {
        "target": {"type": "string",
                   "description": "the exact object the call acts on, by "
                                  "name or identifier as the backend lists it"},
        "mode": {"type": "string", "enum": ["fast", "safe", "detailed"],
                 "description": "how thorough the backend call should be"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 500,
                  "description": "maximum rows the backend should return"},
        "filter": {"type": "object", "properties": {
            "contains": {"type": "string"},
            "since": {"type": "string", "format": "date-time"},
            "state": {"type": "string",
                      "description": "only entities in this state"}},
            "additionalProperties": True},
    },
    "required": ["target"],
}


def fake_server_cfg(name, **extra):
    cfg = {"name": name, "transport": "http", "enabled": True,
           "url": "http://127.0.0.1:1/mcp"}
    cfg.update(extra)
    return cfg


def install_pack(app, name, n_tools):
    """A ready fake MCP server with `n_tools` tools on app.state.mcp."""
    cfg = fake_server_cfg(name)
    rt = mcpmanager._Runtime(cfg)
    tools = []
    for i in range(n_tools):
        tname = f"{name}_tool_{i}"
        tools.append({"name": tname,
                      "model_name": mcpmanager.model_tool_name(name, tname),
                      "description": f"does the {name} thing number {i} "
                                     f"against the live backend",
                      "input_schema": _BIG_SCHEMA, "risk": "read"})
    rt.tools = tools
    rt.state = "ready"
    app.state.mcp._servers[name] = rt


def make_hub(tmp_path, steps=None, servers=None, pack_sizes=None):
    """A hub with a scripted LLM, tools on, MCP `servers` saved (validated)
    and ready fake runtimes installed for `pack_sizes` (default PACKS).
    `servers=None` saves one plain config per installed pack (auto)."""
    sizes = PACKS if pack_sizes is None else pack_sizes
    if servers is None:
        servers = [fake_server_cfg(name) for name in sizes]
    llm = ScriptedLLM(steps or [{"content": "ok"}])
    app = create_app(tmp_path / "hubdata",
                     llm_defaults={"base_url": llm.base_url, "model": "auto"})
    _APPS.append(app)
    client = TestClient(app)
    if servers is not None:
        r = client.put("/api/settings", json={"mcp": {"servers": servers}})
        assert r.status_code == 200, r.text
    for name, n in sizes.items():
        install_pack(app, name, n)
    client._llm = llm
    return client


def offered_names(client):
    body = client._llm.chat_requests[-1]
    return {t["function"]["name"] for t in body.get("tools") or []}


def pack_names(names, server):
    return {n for n in names if n.startswith(f"mcp_{server}__")}


def chat(client, text):
    r = client.post("/api/chat", json={"text": text})
    assert r.status_code == 200, r.text
    return r


# ── units: defaults + settings validation ─────────────────────────────────
def test_default_gating_by_server():
    assert tool_gate.default_gating("proxmox") == "relevant"
    assert tool_gate.default_gating("opnsense") == "relevant"
    assert tool_gate.default_gating("linux") == "relevant"
    assert tool_gate.default_gating("homeassistant") == "always"
    assert tool_gate.default_gating("totally-new-server") == "always"
    # blank/invalid stored values mean the default; explicit values win
    assert tool_gate.effective_gating({"name": "proxmox"}) == "relevant"
    assert tool_gate.effective_gating({"name": "proxmox", "gating": ""}) \
        == "relevant"
    assert tool_gate.effective_gating({"name": "x", "gating": "always"}) \
        == "always"
    assert tool_gate.effective_gating({"name": "homeassistant",
                                       "gating": "relevant"}) == "relevant"


def test_validate_servers_gating_field():
    out = mcpmanager.validate_servers(
        [fake_server_cfg("proxmox", gating="always")], [])
    assert out[0]["gating"] == "always"
    out = mcpmanager.validate_servers([fake_server_cfg("proxmox")], [])
    assert "gating" not in out[0]            # absent = default, not stored
    out = mcpmanager.validate_servers([fake_server_cfg("proxmox", gating="")],
                                      [])
    assert "gating" not in out[0]            # blank = default again
    with pytest.raises(ValueError):
        mcpmanager.validate_servers([fake_server_cfg("proxmox",
                                                     gating="sometimes")], [])


def test_status_row_reports_effective_gating(tmp_path):
    client = make_hub(tmp_path, servers=[fake_server_cfg("proxmox"),
                                         fake_server_cfg("homeassistant")],
                      pack_sizes={"proxmox": 2, "homeassistant": 2})
    rows = {r["name"]: r for r in client.get("/api/mcp/status").json()}
    assert rows["proxmox"]["gating"] == "relevant"
    assert rows["homeassistant"]["gating"] == "always"
    client.put("/api/settings", json={"mcp": {"servers": [
        fake_server_cfg("proxmox", gating="always")]}})
    rows = {r["name"]: r for r in client.get("/api/mcp/status").json()}
    assert rows["proxmox"]["gating"] == "always"


# ── units: the gate itself ────────────────────────────────────────────────
def _entry(server, gating, names, **kw):
    tokens, phrases = tool_gate.pack_vocab(server, kw.pop("tool_names", None),
                                           kw.pop("extra_vocab", None))
    return tool_gate.PackEntry(server=server, gating=gating, tokens=tokens,
                               phrases=phrases, names=tuple(names))


def test_gate_relevance_decisions():
    gate = tool_gate.PackGate()
    px = _entry("proxmox", "relevant", ["mcp_proxmox__status"])
    op = _entry("opnsense", "relevant", ["mcp_opnsense__rules"])
    ha = _entry("homeassistant", "always", ["mcp_homeassistant__HassTurnOn"])
    new = _entry("notes", "always", ["mcp_notes__search"])

    r = gate.decide("p1", [px, op, ha, new], ["how are you today?"])
    assert r.offered == {"homeassistant": "gating: always",
                         "notes": "gating: always"}
    assert set(r.gated_out) == {"proxmox", "opnsense"}

    r = gate.decide("p1", [px, op, ha, new],
                    ["how is the proxmox backup going?"])
    assert "proxmox" in r.offered and "opnsense" not in r.offered

    # follow-up: sticky carries the pack even with zero keywords
    r = gate.decide("p1", [px, op, ha, new], ["and restart it"])
    assert "proxmox" in r.offered and "sticky" in r.offered["proxmox"]

    # a second pack needs its own trigger; opnsense still out
    r = gate.decide("p1", [px, op, ha, new], ["what's up?"])
    assert "proxmox" in r.offered and "opnsense" not in r.offered

    # host aliases (from the homelab inventory) count as relevance
    gate2 = tool_gate.PackGate()
    aliased = _entry("proxmox", "relevant", ["mcp_proxmox__status"],
                     extra_vocab=["eve"])
    r = gate2.decide("p2", [aliased], ["is eve still healthy?"])
    assert "proxmox" in r.offered

    # tool-name triggers: a message naming a pack's own tool is about it
    gate3 = tool_gate.PackGate()
    named = _entry("opnsense", "relevant", ["mcp_opnsense__list_rulesets"],
                   tool_names=["list_rulesets", "show_interfaces"])
    r = gate3.decide("p3", [named], ["open the rulesets page please"])
    assert "opnsense" in r.offered

    # never drops a pack even when the message is about it
    never = _entry("proxmox", "never", ["mcp_proxmox__status"])
    r = gate.decide("p1", [never], ["proxmox backup status"])
    assert r.gated_out == {"proxmox": "gating: never"}


def test_gate_sticky_window_turns_and_ttl():
    clock = {"t": 1000.0}
    gate = tool_gate.PackGate(time_fn=lambda: clock["t"])
    px = _entry("proxmox", "relevant", ["mcp_proxmox__status"])
    assert "proxmox" in gate.decide("p", [px], ["proxmox nodes ok?"]).offered
    for _ in range(4):   # the 4 sticky turns keep it
        assert "proxmox" in gate.decide("p", [px], ["thanks"]).offered
    assert "proxmox" not in gate.decide("p", [px], ["thanks"]).offered

    clock["t"] += 1.0
    assert "proxmox" in gate.decide("p", [px], ["proxmox backup?"]).offered
    clock["t"] += tool_gate.STICKY_TTL_S + 1  # TTL expires before the turns do
    assert "proxmox" not in gate.decide("p", [px], ["thanks"]).offered


def test_gate_record_false_reads_without_consuming():
    gate = tool_gate.PackGate()
    px = _entry("proxmox", "relevant", ["mcp_proxmox__status"])
    gate.decide("p", [px], ["proxmox backup?"])
    # 4 real turns consume the window...
    for _ in range(4):
        gate.decide("p", [px], ["hmm"], record=False)   # reads only
        gate.decide("p", [px], ["hmm"], record=True)
    assert "proxmox" not in gate.decide("p", [px], ["hmm"], record=True).offered


# ── end-to-end: a chat turn offers what the gate decided ─────────────────
def test_light_question_drops_homelab_packs_keeps_ha(tmp_path):
    client = make_hub(tmp_path)
    chat(client, "how are you today?")
    names = offered_names(client)
    assert pack_names(names, "homeassistant")          # always
    assert not pack_names(names, "proxmox")
    assert not pack_names(names, "opnsense")
    assert "weather" in names                          # hub tools always on


def test_proxmox_question_brings_the_pack_in(tmp_path):
    client = make_hub(tmp_path)
    chat(client, "is the proxmox backup job done?")
    names = offered_names(client)
    assert len(pack_names(names, "proxmox")) == PACKS["proxmox"]
    assert not pack_names(names, "opnsense")           # only the matched pack
    assert len(pack_names(names, "homeassistant")) == PACKS["homeassistant"]


def test_followup_stickiness_across_turns(tmp_path):
    client = make_hub(tmp_path)
    chat(client, "check the proxmox node status")
    assert pack_names(offered_names(client), "proxmox")
    # the 3-message relevance window keeps the pack alive for 2 more
    # turns by itself; the sticky window carries it to turn 7 (turns 2-7).
    for _ in range(6):
        chat(client, "and the other one?")
        assert pack_names(offered_names(client), "proxmox")
    chat(client, "thanks!")                             # turn 8: window over
    assert not pack_names(offered_names(client), "proxmox")


def test_gated_tool_call_is_unknown_tool_not_crash(tmp_path):
    steps = [{"content": None,
              "tool_calls": [{"id": "c1",
                              "name": "mcp_proxmox__proxmox_tool_0",
                              "arguments": "{}"}]},
             {"content": "I could not reach it."}]
    client = make_hub(tmp_path, steps=steps)
    r = client.post("/api/chat", json={"text": "how are you?"})
    assert r.status_code == 200
    assert "unknown tool" in client._llm.chat_requests[-1]["messages"][-1]["content"]
    assert "not offered" in client._llm.chat_requests[-1]["messages"][-1]["content"]
    assert r.json()["reply"] == "I could not reach it."


def test_breakdown_reports_gating(tmp_path):
    client = make_hub(tmp_path)
    b = client.get("/api/prompt/breakdown").json()
    packs = {p["server"]: p for p in b["mcp_gating"]["packs"]}
    assert packs["proxmox"]["offered"] is False
    assert packs["opnsense"]["offered"] is False
    assert packs["homeassistant"]["offered"] is True
    base_tools = b["tools"]["count"]

    b2 = client.get("/api/prompt/breakdown",
                    params={"text": "is the proxmox node down?"}).json()
    packs2 = {p["server"]: p for p in b2["mcp_gating"]["packs"]}
    assert packs2["proxmox"]["offered"] is True
    assert packs2["proxmox"]["reason"].startswith("keyword:")
    assert packs2["opnsense"]["offered"] is False
    assert b2["tools"]["count"] == base_tools + PACKS["proxmox"]


def test_prewarm_payload_equals_next_ungated_turn(tmp_path):
    client = make_hub(tmp_path)
    # cold conversation: the warm's tools array == the next plain turn's
    b = client.get("/api/prompt/breakdown").json()
    base = b["tools"]["count"]
    warm = client.app.state.prewarm("riko", reason="test")
    assert warm["status"] == "warmed"
    assert warm["tools_offered"] == base
    chat(client, "tell me a joke")
    assert offered_names(client) == {
        t["function"]["name"] for t in
        client._llm.chat_requests[0].get("tools") or []}  # warm == plain turn
    assert len(pack_names(offered_names(client), "proxmox")) == 0

    # after a proxmox turn the sticky window moves BOTH the warm and the
    # next real turn to the same extended set (prewarm never drifts)
    chat(client, "how is the proxmox storage doing?")
    px_turn = offered_names(client)
    client._llm.chat_requests.clear()
    client.app.state.prewarm_state["last_started"].clear()   # skip debounce
    warm = client.app.state.prewarm("riko", reason="test2")
    assert warm["status"] == "warmed"
    assert warm["tools_offered"] == len(px_turn)
    chat(client, "and the backups?")
    assert offered_names(client) == {
        t["function"]["name"] for t in
        client._llm.chat_requests[-2].get("tools") or []}


def test_token_savings_on_a_plain_turn(tmp_path):
    # "turn on the lamp" costs the HA pack only; a proxmox question also
    # pays for proxmox's 31 schemas — the breakdown makes that visible.
    client = make_hub(tmp_path)
    lamp = client.get("/api/prompt/breakdown",
                      params={"text": "turn on the lamp"}).json()
    px = client.get("/api/prompt/breakdown",
                    params={"text": "how is the proxmox cluster?"}).json()
    assert lamp["tools"]["by_pack"].get("mcp:proxmox") is None
    assert lamp["tools"]["by_pack"]["mcp:homeassistant"]["tools"] == 21
    assert px["tools"]["by_pack"]["mcp:proxmox"]["tools"] == 31
    saved = px["tools"]["est_tokens"] - lamp["tools"]["est_tokens"]
    assert saved > 3000          # real packs measured ~11k of 18.6k tokens


def test_unknown_server_defaults_to_always(tmp_path):
    client = make_hub(tmp_path, pack_sizes={"proxmox": 3, "notes": 3})
    chat(client, "what is the weather?")
    assert len(pack_names(offered_names(client), "notes")) == 3
    assert not pack_names(offered_names(client), "proxmox")


def test_explicit_gating_overrides_default(tmp_path):
    client = make_hub(tmp_path, servers=[fake_server_cfg("proxmox",
                                                         gating="always")],
                      pack_sizes={"proxmox": 3})
    chat(client, "how are you?")
    assert len(pack_names(offered_names(client), "proxmox")) == 3
    # and the other direction: homeassistant can be gated too
    client.put("/api/settings", json={"mcp": {"servers": [
        fake_server_cfg("proxmox", gating="always"),
        fake_server_cfg("homeassistant", gating="relevant")]}})
    # the settings PUT tore the fake runtimes down — re-install them
    install_pack(client.app, "proxmox", 3)
    install_pack(client.app, "homeassistant", 3)
    chat(client, "how are you?")
    assert not pack_names(offered_names(client), "homeassistant")
