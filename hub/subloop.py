"""research(task): a fresh-context web sub-loop (docs/CONTEXT_BUDGET.md CB2).

`research` answers open-ended web questions WITHOUT bloating the main
conversation: web_search + fetch_page run in their OWN message list (one
short system line + the task — no persona, no history), on the turn's own
llm_settings (the hub is model-agnostic: nothing here picks or loads a
model), on a separate step/time budget that also honours the parent turn's
deadline. The main loop only ever sees the <= 1500-char summary plus the
source URLs — raw pages never enter the conversation.

Sub-calls ride hub/toolloop.execute_call + _insert_results, so the existing
permission table, tool log, events and CB2 output shaping apply unchanged.
The spec is exported here and wired by ONE commented line in the web group
of hub/tools/registry.py.
"""
import json
import time

try:
    from . import brain as _brain
    from . import tool_output, toolloop
    from .tools import web
except (ImportError, SystemError):  # standalone: hub/ is on sys.path
    import brain as _brain  # type: ignore[no-redef]
    import tool_output  # type: ignore[no-redef]
    import toolloop  # type: ignore[no-redef]
    from tools import web  # type: ignore[no-redef]

RESEARCH_MAX_STEPS = 4           # model calls inside the sub-loop
RESEARCH_MAX_SECONDS = 45.0      # and it must still fit the parent deadline
SUMMARY_MAX_CHARS = 1500
MAX_SOURCES = 8

RESEARCH_SYSTEM = (
    "You are a focused web research helper. Answer ONLY from what you read "
    "with web_search and fetch_page in this session. Keep gathering until "
    "you can answer, then write the final answer yourself: a factual "
    "summary of at most 1500 characters, followed by a line 'Sources:' "
    "and one URL per line. No greetings, no persona.")

FINAL_NOTE = ("(system) Out of research steps or time. Write your final "
              "answer NOW from what you already read: summary (<= 1500 "
              "characters), then a 'Sources:' line with one URL per line.")


def research_spec(searxng: str, allow_private: bool):
    """The research ToolSpec for the web group. The registry import is
    function-level ON PURPOSE: hub/tools/registry.py imports this module to
    build the spec, so a module-level import would be circular."""
    try:
        from .tools.registry import ToolSpec
    except (ImportError, SystemError):  # standalone
        from tools.registry import ToolSpec  # type: ignore[no-redef]
    return ToolSpec(
        name="research", display="research",
        description=("Multi-step web research: searches, reads pages and "
                     "returns a summary (<=1500 chars) with source URLs. "
                     "Use for open questions that need several searches; "
                     "one quick lookup stays web_search/fetch_page."),
        parameters={"type": "object",
                    "properties": {"task": {
                        "type": "string",
                        "description": "the research question and what to report"}},
                    "required": ["task"]},
        source="hub", risk="read",
        available=bool(searxng),
        run=lambda args, ctx: run_research(args, ctx, searxng, allow_private),
        label=lambda args: f"researching “{str((args or {}).get('task', ''))[:70]}”",
        needs_ctx=True,
    )


def _web_specs(searxng: str, allow_private: bool):
    """The ONLY two tools the research context offers."""
    try:
        from .tools.registry import ToolSpec
    except (ImportError, SystemError):
        from tools.registry import ToolSpec  # type: ignore[no-redef]
    return [
        ToolSpec(name="web_search", display="web_search",
                 description="Search the web (SearXNG); returns [{title,url,snippet}].",
                 parameters=web.WEB_SEARCH_SCHEMA, source="hub", risk="read",
                 run=lambda a: web.web_search(a.get("query", ""),
                                              a.get("max_results", 5), searxng),
                 label=lambda a: f"searching the web for “{str(a.get('query', ''))[:80]}”"),
        ToolSpec(name="fetch_page", display="fetch_page",
                 description="Read one http(s) page as text.",
                 parameters=web.FETCH_PAGE_SCHEMA, source="hub", risk="read",
                 run=lambda a: web.fetch_page(a.get("url", ""), allow_private),
                 label=lambda a: f"reading {str(a.get('url', ''))[:100]}"),
    ]


def _collect_sources(message: dict, out: list[str]) -> None:
    """URLs used by a research sub-call, read off the pre-insert body."""
    try:
        payload = json.loads(message.get("_body") or "null")
    except ValueError:
        return
    rows = payload if isinstance(payload, list) else [payload]
    for row in rows:
        if isinstance(row, dict):
            url = str(row.get("url") or "").strip()
            if url.startswith(("http://", "https://")) and url not in out:
                out.append(url)


def _finalize_summary(text: str, sources: list[str]) -> str:
    s = str(text or "").strip()
    if sources:
        s = (s + "\n\n" if s else "") + "Sources:\n" + \
            "\n".join(sources[:MAX_SOURCES])
    if not s:
        s = "No research result."
    return s[:SUMMARY_MAX_CHARS]


def run_research(args: dict, ctx: dict, searxng: str = "",
                 allow_private: bool = False) -> dict:
    """Drive the fresh-context sub-loop; returns {summary, sources}."""
    task = str((args or {}).get("task") or "").strip()
    if not task:
        raise ValueError("research needs a non-empty task")
    brain = ctx.get("brain")
    settings = ctx.get("llm_settings") or {}
    tools_cfg = ctx.get("tools_cfg") or {}
    if brain is None or not settings.get("base_url"):
        raise RuntimeError("research is unavailable: no brain/llm settings on this turn")
    permissions = ctx.get("permissions") or {}
    deadline = min(ctx["deadline"], time.monotonic() + RESEARCH_MAX_SECONDS)
    specs = _web_specs(searxng, allow_private)
    by_name = {s.name: s for s in specs}
    # own tools_used list: the sub-calls log, but the main turn's trace
    # stays one honest `research` chip
    sub_ctx = dict(ctx, deadline=deadline, gated_out=(), tools_used=[])
    # FRESH context: no persona, no history — two messages, then never
    # edited again inside this loop (CB2 insert-time rule).
    msgs = [{"role": "system", "content": RESEARCH_SYSTEM},
            {"role": "user", "content": task}]
    sources: list[str] = []
    text = ""
    use_tools = bool(searxng) and hasattr(brain, "chat_tools")
    try:
        from .tools.registry import openai_tools
    except (ImportError, SystemError):
        from tools.registry import openai_tools  # type: ignore[no-redef]
    step = 0
    while step < RESEARCH_MAX_STEPS:
        step += 1
        if use_tools and time.monotonic() >= deadline:
            msgs.append({"role": "user", "content": FINAL_NOTE})
            use_tools = False
        try:
            if use_tools:
                resp = brain.chat_tools(settings, msgs, openai_tools(specs))
            else:
                resp = {"text": brain.chat(settings, msgs), "tool_calls": []}
        except _brain.ToolsRejected:
            use_tools = False      # server can't do function calling: answer plain
            continue
        text = resp.get("text") or ""
        calls = resp.get("tool_calls") or []
        if not calls:
            break
        msgs.append({"role": "assistant", "content": text or None,
                     "tool_calls": [{"id": c["id"], "type": "function",
                                     "function": {"name": c["name"],
                                                  "arguments": c["arguments"]}}
                                    for c in calls]})
        results = []
        for c in calls:
            m = toolloop.execute_call(c, by_name, permissions, sub_ctx)
            _collect_sources(m, sources)
            results.append(m)
        toolloop._insert_results(msgs, results, tools_cfg)
        if step >= RESEARCH_MAX_STEPS or time.monotonic() >= deadline:
            # budget spent after these results: one forced plain final answer
            msgs.append({"role": "user", "content": FINAL_NOTE})
            text = brain.chat(settings, msgs) or ""
            break
    return {"summary": _finalize_summary(text, sources),
            "sources": sources[:MAX_SOURCES]}
