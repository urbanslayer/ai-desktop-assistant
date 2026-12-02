"""CB2 tests (docs/CONTEXT_BUDGET.md): per-tool output shapers, the
2000-char default cap with the refine-query note, the insert-time-only
turn budget, the research(task) sub-loop, and the history-culling pin.
"""
import copy
import json
import time

import pytest

from hub import brain as brain_mod
from hub import subloop, tool_output, toolloop
from hub.events import EventBus
from hub.tools import registry
from hub.tools import web as web_mod
from test_hub_tools import (FakeSearxng, call_step, llm_client,
                            wx_offline)  # fixtures: fake SearXNG + weather off


@pytest.fixture
def searxng():
    s = FakeSearxng()
    yield s
    s.stop()

# ── harness: drive toolloop.run_turn with a scripted fake brain ─────────────


class ScriptedBrain:
    """chat_tools answers from `steps` ([{"calls": [...], "text": str}]);
    every call's message list + tools array is recorded (deep copies)."""

    def __init__(self, steps, final_text="done"):
        self.steps = list(steps)
        self.final_text = final_text
        self.calls = []   # [(messages-deepcopy, tools-or-None)]

    def chat_tools(self, settings, messages, tools):
        self.calls.append((copy.deepcopy(messages), copy.deepcopy(tools)))
        step = self.steps.pop(0) if self.steps else {}
        return {"text": step.get("text", ""), "tool_calls": step.get("calls", [])}

    def chat(self, settings, messages):
        self.calls.append((copy.deepcopy(messages), None))
        return self.final_text


def make_spec(name, run, source="hub"):
    return registry.ToolSpec(name=name, display=name, description="d",
                             parameters={"type": "object"}, source=source,
                             risk="read", run=run, label=lambda a: name)


def make_ctx(deadline_s=60.0):
    rows: list[dict] = []
    status = type("S", (), {"note_tools_worked": lambda s: None,
                            "note_tools_rejected": lambda s, r: None})()
    ctx = {"persona": "riko", "events": EventBus(),
           "log": lambda **kw: rows.append(kw), "status": status,
           "clients": None, "deadline": time.monotonic() + deadline_s}
    return ctx, rows


def call(name, args, cid="c1"):
    return {"id": cid, "name": name, "arguments": json.dumps(args)}


def prefix_of(name, source="hub"):
    return toolloop.UNTRUSTED_PREFIX.format(name=name, source=source)


def run_scripted(specs, brain_steps, tools_cfg=None):
    brain = ScriptedBrain(brain_steps)
    ctx, rows = make_ctx()
    out = toolloop.run_turn(brain, {"base_url": "http://llm.example/v1"},
                            tools_cfg or {"max_steps": 8}, specs,
                            [{"role": "user", "content": "hi"}], ctx)
    return brain, ctx, rows, out


def tool_msgs(recorded):
    return [m for m in recorded if m["role"] == "tool"]


def big_spec(name, payload):
    return make_spec(name, lambda a, _p=payload: _p)


# ── shapers (hub/tool_output.py) ────────────────────────────────────────────

def test_shape_web_search_keeps_only_actionable_fields():
    payload = [{"title": " A  b ", "url": "https://a.example/x",
                "snippet": "s" * 500, "score": 1234, "engine": "duckduckgo"},
               {"title": "T2", "url": "https://b.example", "content": "old key"}]
    out = tool_output.shape("web_search", "hub", payload)
    assert len(out) == 2
    assert set(out[0]) == {"title", "url", "snippet"}
    assert out[0]["title"] == "A b"
    assert len(out[0]["snippet"]) <= 200 and out[0]["snippet"].endswith("…")
    assert out[1]["snippet"] == "old key"     # raw SearXNG key accepted too


def test_shape_fetch_page_readable_text_only():
    payload = {"title": "Stardust", "url": "https://a.example/p",
               "text": "A 1993 game.\n\n\n\nIt rocks.",
               "links": [{"text": "Topia", "url": "https://t.example"}],
               "truncated": False, "content_type": "text/html", "bytes": 0}
    out = tool_output.shape("fetch_page", "hub", payload)
    assert out == {"title": "Stardust", "url": "https://a.example/p",
                   "text": "A 1993 game.\n\nIt rocks."}
    bin_page = tool_output.shape("fetch_page", "hub",
                                 {"title": "", "url": "u", "text": "",
                                  "note": "not readable text (pdf)"})
    assert bin_page == {"url": "u", "note": "not readable text (pdf)"}


def test_generic_compactor_drops_nulls_and_collapses():
    body = tool_output.body("mystery", "hub",
                            {"a": None, "b": [], "c": "", "d": "x   y",
                             "e": {"f": None, "g": [1, None, 2]}}, None)
    assert body == '{"d":"x y","e":{"g":[1,2]}}'   # compact separators


def test_mcp_shaper_drops_noise_but_keeps_handles():
    payload = {"entity_id": "light.desk", "id": 42, "context_id": "abc",
               "last_changed": "2026-01-01T00:00:00Z",
               "attributes": {"brightness": 128, "friendly_name": None,
                              "schema": "x"}, "ok": True}
    out = tool_output.shape("mcp_homeassistant__ha_state", "mcp", payload)
    assert out == {"entity_id": "light.desk",
                   "attributes": {"brightness": 128}, "ok": True}


def test_error_results_stay_readable():
    body = tool_output.body("web_search", "hub", None, "HTTP 500   upstream")
    assert json.loads(body) == {"error": "HTTP 500   upstream"}   # no compaction


def test_truncation_note_exact():
    note = ("[Output truncated at 2000 chars. Call again with a narrower "
            "query for specific parts.]")
    out = tool_output.truncate("x" * 3000, 2000)
    assert out == "x" * 2000 + "\n" + note
    assert tool_output.truncate("short", 2000) == "short"


# ── caps: defaults, override, per-tool ──────────────────────────────────────

def test_default_cap_2000_with_refine_note():
    brain, ctx, rows, out = run_scripted(
        [big_spec("mystery", {"data": "A" * 5000})],
        [{"calls": [call("mystery", {})], "text": ""}])
    content = tool_msgs(brain.calls[1][0])[0]["content"]
    assert content.startswith(prefix_of("mystery"))   # UNTRUSTED_PREFIX kept
    body = content[len(prefix_of("mystery")):]
    assert body[:2000] == '{"data":"' + "A" * (2000 - len('{"data":"'))
    assert body[2000:] == ("\n[Output truncated at 2000 chars. Call again "
                           "with a narrower query for specific parts.]")


def test_fetch_page_rides_its_own_4000_cap():
    brain, *_ = run_scripted(
        [big_spec("fetch_page", {"title": "t", "url": "u", "text": "B" * 8000})],
        [{"calls": [call("fetch_page", {})], "text": ""}])
    content = tool_msgs(brain.calls[1][0])[0]["content"]
    body = content[len(prefix_of("fetch_page")):]
    note = ("[Output truncated at 4000 chars. Call again with a narrower "
            "query for specific parts.]")
    assert body[4000:] == "\n" + note
    assert body.startswith('{"title":"t"')   # title/url survive the cut


def test_max_result_chars_setting_still_overrides():
    brain, *_ = run_scripted(
        [big_spec("mystery", {"data": "A" * 9000})],
        [{"calls": [call("mystery", {})], "text": ""}],
        tools_cfg={"max_steps": 8, "max_result_chars": 6000})
    content = tool_msgs(brain.calls[1][0])[0]["content"]
    assert "[Output truncated at 6000 chars." in content


# ── insert-time-only compaction + per-turn budget (CB2.3) ──────────────────

def test_turn_budget_cuts_the_NEXT_insert_not_earlier_ones():
    brain = ScriptedBrain([
        {"calls": [call("mystery", {}, "c1")]},
        {"calls": [call("mystery", {}, "c2")]},
        {"calls": [call("mystery", {}, "c3")]},
    ])
    ctx, rows = make_ctx()
    cfg = {"max_steps": 8, "max_result_chars": 2000, "turn_budget_chars": 2000}
    toolloop.run_turn(brain, {}, cfg, [big_spec("mystery", {"data": "A" * 6000})],
                      [{"role": "user", "content": "hi"}], ctx)
    lists = [msgs for msgs, _tools in brain.calls]
    # every step's list is a STRICT EXTENSION of the previous one: the
    # already-sent prefix stays byte-identical (radiance reuses it)
    for prev, nxt in zip(lists, lists[1:]):
        assert len(nxt) > len(prev)
        assert nxt[:len(prev)] == prev
    step2_tools = tool_msgs(lists[1])
    step3_tools = tool_msgs(lists[2])
    body1 = step2_tools[0]["content"][len(prefix_of("mystery")):]
    body2 = step3_tools[1]["content"][len(prefix_of("mystery")):]
    assert "\n[Output truncated at 2000 chars." in body1    # under budget: full cap
    assert "\n[Output truncated at 500 chars." in body2     # over: NEXT insert cut harder
    # the earlier result, seen again in the later step, is byte-identical
    assert lists[2][lists[1].index(step2_tools[0])]["content"] == step2_tools[0]["content"]


def test_no_budget_pressure_keeps_full_caps_and_no_private_keys():
    brain, ctx, rows, out = run_scripted(
        [big_spec("mystery", {"data": "A" * 6000}),
         big_spec("mystery2", {"data": "B" * 6000})],
        [{"calls": [call("mystery", {}, "c1"),
                    call("mystery2", {}, "c2")]}],
        tools_cfg={"max_steps": 8})   # default 24000 budget, two 2k results
    finals = tool_msgs(brain.calls[1][0])
    assert len(finals) == 2
    for m in finals:
        assert "_body" not in m and "_prefix" not in m
        assert "[Output truncated at 2000 chars." in m["content"]


def test_forced_final_path_still_extends_prefix():
    # budget spent on steps: the FORCE_FINAL_NOTE user message is appended,
    # never inserted in place of anything
    brain = ScriptedBrain([
        {"calls": [call("mystery", {}, "c1")]},
        {"calls": [call("mystery", {}, "c2")]},
    ], final_text="enough")
    ctx, rows = make_ctx()
    out = toolloop.run_turn(brain, {}, {"max_steps": 2, "max_result_chars": 2000},
                            [big_spec("mystery", {"data": "A" * 3000})],
                            [{"role": "user", "content": "hi"}], ctx)
    assert out["text"] == "enough"
    lists = [msgs for msgs, _tools in brain.calls]
    for prev, nxt in zip(lists, lists[1:]):
        assert nxt[:len(prev)] == prev


def test_new_tool_settings_defaults_and_bounds(tmp_path):
    client, _ = llm_client(tmp_path, [{"content": "ok"}])
    st = client.get("/api/settings").json()["tools"]
    assert st["max_result_chars"] == 2000
    assert st["fetch_page_max_chars"] == 4000
    assert st["turn_budget_chars"] == 24000
    r = client.put("/api/settings", json={"tools": {"fetch_page_max_chars": 6000,
                                                    "turn_budget_chars": 30000}})
    assert r.json()["tools"]["fetch_page_max_chars"] == 6000
    assert r.json()["tools"]["turn_budget_chars"] == 30000
    assert client.put("/api/settings", json={
        "tools": {"fetch_page_max_chars": 100}}).status_code == 422
    assert client.put("/api/settings", json={
        "tools": {"turn_budget_chars": 1999}}).status_code == 422


# ── research(task): fresh-context sub-loop (hub/subloop.py, CB2.4) ──────────

class RoutingBrain:
    """Serves BOTH the main turn and the research sub-loop off one brain:
    the sub-loop's FRESH context (messages[0] == RESEARCH_SYSTEM) is what
    routes it — the same fake brain, two lives. Records every call."""

    def __init__(self, main_steps, research_steps, main_final="main done",
                 research_final="research forced done", research_reject=False):
        self.main = list(main_steps)
        self.research = list(research_steps)
        self.main_final = main_final
        self.research_final = research_final
        self.research_reject = research_reject
        self.calls = []   # (kind, messages-deepcopy, tools-or-None)

    def _kind(self, messages):
        first = messages[0].get("content") if messages else None
        return "research" if first == subloop.RESEARCH_SYSTEM else "main"

    def chat_tools(self, settings, messages, tools):
        kind = self._kind(messages)
        self.calls.append((kind, copy.deepcopy(messages), copy.deepcopy(tools)))
        if kind == "research" and self.research_reject:
            raise brain_mod.ToolsRejected("no function calling here")
        steps = self.research if kind == "research" else self.main
        step = steps.pop(0) if steps else {}
        return {"text": step.get("text", ""), "tool_calls": step.get("calls", [])}

    def chat(self, settings, messages):
        kind = self._kind(messages)
        self.calls.append((kind, copy.deepcopy(messages), None))
        return self.research_final if kind == "research" else self.main_final

    def of(self, kind):
        return [c for c in self.calls if c[0] == kind]


def fake_web(monkeypatch):
    monkeypatch.setattr(web_mod, "web_search", lambda q, n=5, u="": [
        {"title": "Src", "url": "https://src.example/1", "snippet": "s" * 300}])
    monkeypatch.setattr(web_mod, "fetch_page", lambda u, allow_private=False: {
        "title": "Page", "url": u, "text": "RAWPAGEBODY " * 400,
        "links": [{"text": "x", "url": "https://link.example"}],
        "truncated": False, "content_type": "text/html"})


RESEARCH_ARGS = json.dumps({"task": "find out what X is"})


def test_research_fresh_context_summary_only(monkeypatch):
    fake_web(monkeypatch)
    brain = RoutingBrain(
        main_steps=[{"calls": [{"id": "r1", "name": "research",
                                "arguments": RESEARCH_ARGS}], "text": ""},
                  {"text": "main done"}],
        research_steps=[
            {"calls": [{"id": "s1", "name": "web_search",
                        "arguments": json.dumps({"query": "X"})}], "text": ""},
            {"calls": [{"id": "s2", "name": "fetch_page",
                        "arguments": json.dumps(
                            {"url": "https://src.example/1"})}], "text": ""},
            {"text": "X is a thing (https://src.example/1)."}])
    spec = subloop.research_spec("http://searxng.example", False)
    ctx, rows = make_ctx()
    settings = {"base_url": "http://llm.example/v1", "marker": "same-as-turn"}
    out = toolloop.run_turn(
        brain, settings, {"max_steps": 8, "permissions": {}}, [spec],
        [{"role": "system", "content": "persona prompt persona persona"},
         {"role": "user", "content": "research X for me"}], ctx)
    assert out["text"] == "main done"
    res_calls = brain.of("research")
    assert res_calls, "the sub-loop never called the model"
    # FRESH context: exactly system line + task — no persona, no history
    first_msgs = res_calls[0][1]
    assert [m["role"] for m in first_msgs] == ["system", "user"]
    assert first_msgs[0]["content"] == subloop.RESEARCH_SYSTEM
    assert first_msgs[1]["content"] == "find out what X is"
    assert "persona prompt" not in json.dumps(first_msgs)
    # only web_search + fetch_page are offered inside, on the TURN's settings
    tools_names = {t["function"]["name"] for c in res_calls if c[2]
                   for t in c[2]}
    assert tools_names == {"web_search", "fetch_page"}
    # sub-calls ran the real web tools through the loop (log pins it)
    assert [r["tool"] for r in rows] == ["web_search", "fetch_page", "research"]
    assert all(r["ok"] for r in rows)
    # the main loop sees ONLY the summary + sources — never the raw page
    main_second = brain.of("main")[-1][1]
    rm = [m for m in main_second if m["role"] == "tool"][0]
    assert rm["name"] == "research"
    assert rm["content"].startswith(prefix_of("research"))
    assert "X is a thing" in rm["content"] and "Sources:" in rm["content"]
    assert "RAWPAGEBODY" not in rm["content"]
    body = json.loads(rm["content"][len(prefix_of("research")):])
    assert len(body["summary"]) <= 1500
    assert "https://src.example/1" in body["sources"]
    # the main turn's tool trace stays one honest chip (no sub-call spam)
    assert [t["tool"] for t in out["tools_used"]] == ["research"]


def test_research_step_budget_forces_final_answer(monkeypatch):
    fake_web(monkeypatch)
    search_call = {"id": "s1", "name": "web_search",
                   "arguments": json.dumps({"query": "X"})}
    brain = RoutingBrain(
        main_steps=[{"calls": [{"id": "r1", "name": "research",
                                "arguments": RESEARCH_ARGS}], "text": ""},
                  {"text": "main done"}],
        research_steps=[{"calls": [dict(search_call, id=f"s{i}")], "text": ""}
                        for i in range(10)])
    ctx, rows = make_ctx()
    out = toolloop.run_turn(
        brain, {"base_url": "http://llm.example/v1"},
        {"max_steps": 8, "permissions": {}},
        [subloop.research_spec("http://searxng.example", False)],
        [{"role": "user", "content": "research X"}], ctx)
    assert out["text"] == "main done"
    # own step budget: exactly RESEARCH_MAX_STEPS model calls, then the
    # forced plain final answer
    assert len(brain.of("research")) == subloop.RESEARCH_MAX_STEPS + 1
    assert brain.of("research")[-1][2] is None      # final call: no tools
    rm = [m for m in brain.of("main")[-1][1] if m["role"] == "tool"][0]
    assert "research forced done" in rm["content"]
    assert len([r for r in rows if r["tool"] == "web_search"]) == subloop.RESEARCH_MAX_STEPS


def test_research_survives_tools_rejected(monkeypatch):
    fake_web(monkeypatch)
    brain = RoutingBrain(
        main_steps=[{"calls": [{"id": "r1", "name": "research",
                                "arguments": RESEARCH_ARGS}], "text": ""},
                  {"text": "main done"}],
        research_steps=[], research_final="Answered without tools.",
        research_reject=True)
    ctx, rows = make_ctx()
    out = toolloop.run_turn(
        brain, {"base_url": "http://llm.example/v1"},
        {"max_steps": 8, "permissions": {}},
        [subloop.research_spec("http://searxng.example", False)],
        [{"role": "user", "content": "research X"}], ctx)
    assert out["text"] == "main done"
    rm = [m for m in brain.of("main")[-1][1] if m["role"] == "tool"][0]
    assert "Answered without tools." in rm["content"]


def test_research_spec_registration_and_availability():
    specs = registry.build_hub_specs({"searxng_url": "http://searxng.example"})
    by = {s.name: s for s in specs}
    assert "research" in by and by["research"].available is True
    assert by["research"].needs_ctx is True
    # research is UNGROUPED in hub/tool_gate.py (CB1's file), so it lands in
    # core_rest — after the HUB_CORE_TOOLS prefix in the offered array (the
    # cache-order rule pinned by tests/test_hub_tool_gating).
    off = {s.name: s for s in registry.build_hub_specs({})}
    assert off["research"].available is False   # no SearXNG -> not offered


# ── pin: stored history contains NO tool messages (CB2.5) ───────────────────

def test_history_stores_no_tool_messages(tmp_path, searxng, wx_offline):
    client, llm = llm_client(tmp_path, [
        call_step("web_search", {"query": "tokyo weather"}),
        {"content": "It is 21 C and sunny in Tokyo today!"},
        {"content": "Nothing more to add."},
    ], searxng=searxng)
    res = client.post("/api/chat",
                      json={"text": "search the web for the weather in tokyo"}
                      ).json()
    assert res["reply"] == "It is 21 C and sunny in Tokyo today!"
    h = client.get("/api/history").json()["messages"]
    # user + final assistant text ONLY — no tool_call/tool messages
    assert [m["role"] for m in h] == ["user", "assistant"]
    blob = json.dumps(h)
    assert '"role": "tool"' not in blob          # no tool messages stored
    assert "tool_calls" not in blob              # no assistant tool_calls blocks
    # no raw tool results either: FakeSearXng's second hit exists ONLY in the
    # tool result, never in her reply
    assert "wiki.example" not in blob
    assert "Humid subtropical" not in blob
    # the compact audit trace DOES ride the assistant row (that is the
    # culling's trade: history stays small, /api/tools/log keeps the full one)
    assert [t["tool"] for t in h[1]["tools_used"]] == ["web_search"]
    # NEXT turn's prompt: the window replays user+assistant only — a tool
    # message from a finished turn must never resurface
    mark = len(llm.chat_requests)
    client.post("/api/chat", json={"text": "and the weather tomorrow?"})
    turn2 = [r for r in llm.chat_requests[mark:]
             if any(m["role"] == "user" and "and the weather tomorrow?"
                    in (m.get("content") or "") for m in r["messages"])]
    assert turn2, "turn 2 never reached the LLM"
    for req in turn2:
        assert all(m["role"] != "tool" for m in req["messages"])
        assert all("tool_calls" not in m for m in req["messages"])
        assert "wiki.example" not in json.dumps(req["messages"])
