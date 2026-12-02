"""CB2 tests (docs/CONTEXT_BUDGET.md): per-tool output shapers, the
2000-char default cap with the refine-query note, the insert-time-only
turn budget, the research(task) sub-loop, and the history-culling pin.
"""
import copy
import json
import time

from hub import tool_output, toolloop
from hub.events import EventBus
from hub.tools import registry
from hub.tools import web as web_mod
from test_hub_tools import llm_client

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
