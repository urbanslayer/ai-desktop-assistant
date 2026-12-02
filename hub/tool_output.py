"""Per-tool output shapers + generic compactor (docs/CONTEXT_BUDGET.md CB2).

Every tool result passes through `body()` on its way into the conversation,
and exactly ONCE, at insert time (hub/toolloop.py `_insert_results`): a
message that left here is never re-edited inside the turn, because radiance
reuses the previous step's byte prefix within the tool loop.

The shapers keep only the fields the model needs — web_search: title/url/
snippet (snippet <= 200 chars); fetch_page: title/url/readable text; MCP +
HA results additionally drop ids, timestamps and schema echoes that carry
no action value — and anything else gets the generic compactor: drop
null/empty fields, collapse whitespace, compact JSON separators. Error
results skip the shapers: a failure must stay readable.
"""
import json
import re

# Fallbacks when the settings block omits a key (settings always win — see
# hub/server.py TOOLS_DEFAULTS for the persisted defaults).
DEFAULT_MAX_RESULT_CHARS = 2000      # per tool result (CB2 lowered 12000)
DEFAULT_FETCH_PAGE_MAX_CHARS = 4000  # fetch_page's own cap: reading pages is its job
DEFAULT_TURN_BUDGET_CHARS = 24000    # in-turn message list budget (toolloop)
SNIPPET_MAX_CHARS = 200

_MCP_NOISE_KEYS = frozenset({
    # ids/timestamps/schema echoes HA + MCP servers echo but the model
    # cannot act on. entity_id deliberately STAYS (it is the handle the
    # next call uses).
    "id", "uuid", "context_id", "config_entry_id", "area_id", "floor_id",
    "labels", "categories", "timestamp", "last_changed", "last_updated",
    "last_reported", "schema", "response_schema",
})


def truncation_note(n: int) -> str:
    return (f"[Output truncated at {n} chars. Call again with a narrower "
            f"query for specific parts.]")


def truncate(text: str, cap: int) -> str:
    """Hard cap with the refine-query hint (docs/CONTEXT_BUDGET.md CB2.2)."""
    if len(text) <= cap:
        return text
    return text[:cap] + "\n" + truncation_note(cap)


def caps(tools_cfg: dict) -> tuple[int, int]:
    """(default per-result cap, fetch_page cap) — settings override."""
    try:
        base = int(tools_cfg.get("max_result_chars") or DEFAULT_MAX_RESULT_CHARS)
    except (TypeError, ValueError):
        base = DEFAULT_MAX_RESULT_CHARS
    try:
        fetch = int(tools_cfg.get("fetch_page_max_chars")
                    or DEFAULT_FETCH_PAGE_MAX_CHARS)
    except (TypeError, ValueError):
        fetch = DEFAULT_FETCH_PAGE_MAX_CHARS
    return base, fetch


_WS_RUN = re.compile(r"[ \t\f\v]{2,}")
_NL_RUN = re.compile(r"\n{3,}")


def _collapse(s: str) -> str:
    return _NL_RUN.sub("\n\n", _WS_RUN.sub(" ", s)).strip()


def _is_empty(v) -> bool:
    return (v is None or (isinstance(v, str) and not v.strip())
            or (isinstance(v, (list, dict, tuple, set)) and len(v) == 0))


def _clean(value, noise_keys: frozenset = frozenset()):
    """Generic compaction: drop null/empty fields and noise keys, collapse
    whitespace in strings. Recurses through dicts/lists."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if _is_empty(v) or str(k).lower() in noise_keys:
                continue
            out[k] = _clean(v, noise_keys)
        return out
    if isinstance(value, (list, tuple)):
        return [v for v in (_clean(x, noise_keys) for x in value)
                if not _is_empty(v)]
    if isinstance(value, str):
        return _collapse(value)
    return value


def _shape_web_search(payload):
    rows = payload if isinstance(payload, list) else \
        ((payload or {}).get("results") or [])
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        title = _collapse(str(row.get("title") or ""))
        url = str(row.get("url") or "").strip()
        snippet = _collapse(str(row.get("snippet") or row.get("content") or ""))
        if len(snippet) > SNIPPET_MAX_CHARS:
            snippet = snippet[:SNIPPET_MAX_CHARS - 1] + "…"
        item = {}
        if title:
            item["title"] = title
        if url:
            item["url"] = url
        if snippet:
            item["snippet"] = snippet
        if item:
            out.append(item)
    return out


def _shape_fetch_page(payload):
    """Readable text only: title/url/text (+ a note when the body was not
    readable). Links, content_type and byte bookkeeping go — the model acts
    on the text, not the envelope. Key order keeps title/url ahead of text
    so a hard truncation never drops them."""
    if not isinstance(payload, dict):
        return _clean(payload)
    out = {}
    title = _collapse(str(payload.get("title") or ""))
    if title:
        out["title"] = title
    url = str(payload.get("url") or "").strip()
    if url:
        out["url"] = url
    text = payload.get("text")
    if isinstance(text, str) and text.strip():
        out["text"] = _collapse(text)
    note = payload.get("note")
    if note:
        out["note"] = _collapse(str(note))
    return out


def shape(name: str, source: str, payload):
    """The shaped payload for a tool message body. A shaper bug must never
    lose the result, so anything unexpected falls back to the raw payload."""
    try:
        if name == "web_search":
            return _shape_web_search(payload)
        if name == "fetch_page":
            return _shape_fetch_page(payload)
        if source == "mcp":
            return _clean(payload, _MCP_NOISE_KEYS)
        return _clean(payload)  # generic compactor for everything unknown
    except Exception:
        return payload


def body(name: str, source: str, payload, error: str | None) -> str:
    """The JSON body of a tool message (UNTRUSTED_PREFIX + truncation are
    added at insert time by hub/toolloop.py). Errors skip the shapers so a
    failure stays readable."""
    if error is not None:
        return json.dumps({"error": error}, ensure_ascii=False)
    return json.dumps(shape(name, source, payload), ensure_ascii=False,
                      default=str, separators=(",", ":"))
