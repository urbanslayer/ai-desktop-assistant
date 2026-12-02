"""Episode logic for round M2 (docs/CONVERSATION_MEMORY.md).

Pure functions over message dicts (the store's `_message_dict` shape:
id/role/content/created_at): gap segmentation, summarisation chunking, the
LLM prompts + tolerant reply parsers for episode summaries and the reflect
(fact-extraction) pass, and the one-line recall format. The store owns the
`episodes` table; the worker (hub/memory_worker.py) drives these with the
hub's own LLM. No imports from server/store — both import this module.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

# contract defaults (docs/CONVERSATION_MEMORY.md "Episodes")
EPISODE_GAP_MINUTES = 30
# summarise long episodes in chunks of this many messages, then merge
SUMMARY_CHUNK_MSGS = 12
# rolling-summary debounce: at most one update per this many dropped messages
ROLLING_MIN_NEW_MSGS = 8
MAX_REFLECT_FACTS = 5

_FENCE = re.compile(r"```(?:json)?\s*|\s*```")
_TITLE_PREFIX = re.compile(r"^\s*title\s*[:\-]\s*", re.IGNORECASE)
_ONE_LINE = re.compile(
    r"^\s*title\s*[:\-]\s*(.+?)\s*[—–]\s*summary\s*[:\-]\s*(.+)$",
    re.IGNORECASE)
_SUMMARY_PREFIX = re.compile(r"^\s*summary\s*[:\-]\s*", re.IGNORECASE)


def parse_iso(ts) -> datetime | None:
    """Parse store.now_iso() strings ('...Z' or offset); None on garbage."""
    try:
        dt = datetime.fromisoformat(str(ts or "").replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def segment(messages: list[dict], gap_minutes: int = EPISODE_GAP_MINUTES) -> list[dict]:
    """Split one persona's messages (oldest -> newest, ids monotonic) into
    episodes: a run with NO gap > gap_minutes between consecutive messages.
    Returns [{start_msg_id, end_msg_id, started_at, ended_at, messages}] —
    `messages` is the slice itself (no copy of role/content)."""
    gap = max(0.0, float(gap_minutes)) * 60.0
    runs: list[dict] = []
    cur: list[dict] = []
    prev_dt: datetime | None = None

    def flush():
        if not cur:
            return
        runs.append({
            "start_msg_id": cur[0]["id"], "end_msg_id": cur[-1]["id"],
            "started_at": cur[0]["created_at"], "ended_at": cur[-1]["created_at"],
            "messages": list(cur),
        })

    for m in messages:
        dt = parse_iso(m.get("created_at"))
        if cur and prev_dt is not None and dt is not None and \
                (dt - prev_dt).total_seconds() > gap:
            flush()
            cur = []
        cur.append(m)
        prev_dt = dt if dt is not None else prev_dt
    flush()
    return runs


def chunk_messages(messages: list[dict], size: int = SUMMARY_CHUNK_MSGS) -> list[list[dict]]:
    """Split messages into consecutive chunks of at most `size`."""
    size = max(1, int(size))
    return [messages[i:i + size] for i in range(0, len(messages), size)]


def _transcript(messages: list[dict]) -> str:
    lines = []
    for m in messages:
        who = "USER" if m.get("role") == "user" else "ASSISTANT"
        when = str(m.get("created_at") or "")[:16]
        lines.append(f"[{when}] {who}: {str(m.get('content') or '').strip()}")
    return "\n".join(lines)


def _summarise_system() -> str:
    return (
        "You write episodic memories for a personal AI companion. Summarise "
        "the conversation transcript in third person about the user and her "
        "(\"the user asked…\", \"Riko…\"): a short title line and a 2-6 "
        "sentence summary that keeps names, decisions, dates, promises and "
        "open threads. Never write down secrets: API keys, passwords, tokens "
        "or codes. Answer in exactly this format:\n"
        "Title: <a few words>\n"
        "Summary: <2-6 sentences>")


SUMMARISE_SYSTEM = _summarise_system()


def summarise_prompt(messages: list[dict], prior_summary: str = "") -> str:
    """Prompt for one summarisation call; `prior_summary` extends an
    existing summary (rolling update / chunk merge) instead of starting over."""
    head = ""
    if prior_summary.strip():
        head = ("Current summary of the earlier part (extend it with the "
                "new messages, keep what still matters):\n" + prior_summary.strip()
                + "\n\n")
    return head + "Transcript:\n" + _transcript(messages)


def parse_summary_reply(text: str) -> tuple[str, str]:
    """Parse 'Title: …\\nSummary: …' (tolerant: prefix-less, swapped, or a
    bare paragraph -> empty title). Returns (title, summary)."""
    title, summary = "", ""
    body = _FENCE.sub("", str(text or "")).strip()
    m = _ONE_LINE.match(body)                # 'Title: X — Summary: Y' inline
    if m:
        return m.group(1).strip()[:120], m.group(2).strip()
    for line in body.splitlines():
        line = line.strip()
        if not line:
            continue
        m = _TITLE_PREFIX.match(line)
        if m:
            title = title or line[m.end():].strip()
            continue
        m = _SUMMARY_PREFIX.match(line)
        if m:
            summary = (summary + " " + line[m.end():].strip()).strip()
            continue
        summary = (summary + " " + line).strip()
    if not title and summary:  # model ignored the format entirely
        title = summary.split(".", 1)[0].split(":")[0][:60]
    return title[:120], summary


def reflect_prompt(messages: list[dict], episode_date: str = "") -> str:
    when = f" (conversation of {episode_date})" if episode_date else ""
    return (
        "From this conversation, list lasting facts about the USER worth "
        "remembering across conversations (name, preferences, projects, "
        "people, dates). NOT one-off chatter, NOT secrets (keys, passwords, "
        f"codes){when}. Reply with ONLY a JSON array of at most "
        f"{MAX_REFLECT_FACTS} short sentences (empty array if none).\n\n"
        "Transcript:\n" + _transcript(messages))


def parse_facts_reply(text: str) -> list[str]:
    """Parse the reflect reply into clean fact strings (<= MAX_REFLECT_FACTS,
    deduped by normalize). Tolerates code fences and prose around the JSON;
    falls back to bullet/line parsing when JSON is unparseable."""
    try:  # local: memory.py stays dependency-free
        from . import memory as _memory
    except (ImportError, SystemError):  # standalone: hub/ is on sys.path
        import memory as _memory  # type: ignore[no-redef]
    body = _FENCE.sub("", str(text or "")).strip()
    items: list[str] = []
    m = re.search(r"\[.*\]", body, re.DOTALL)
    if m:
        try:
            data = json.loads(m.group(0))
            if isinstance(data, list):
                items = [str(x) for x in data if str(x).strip()]
        except ValueError:
            items = []
    if not items and not m:
        for line in body.splitlines():
            line = re.sub(r"^[-*\d.)\s]+", "", line).strip().rstrip(",;")
            if line and line.lower() not in ("none", "[]"):
                items.append(line)
    out, seen = [], set()
    for raw in items:
        clean = _memory.clamp_fact_text(raw)
        norm = _memory.normalize_text(clean)
        if clean and norm and norm not in seen:
            seen.add(norm)
            out.append(clean)
        if len(out) >= MAX_REFLECT_FACTS:
            break
    return out


def episode_line(ep: dict, label: str = "") -> str:
    """One recall line: '2026-11-28 evening: <title> — <summary>'. An
    episode from ANOTHER chat carries its label after the time
    (docs/WEBCHAT.md): '2026-11-28 evening (chat "TIDAL setup"): …'."""
    date = str(ep.get("started_at") or "")[:10]
    part = _day_part(str(ep.get("started_at") or ""))
    when = f"{date} {part}".strip() if date else "earlier"
    if label:
        when = f"{when} {label}"
    title = str(ep.get("title") or "").strip()
    summary = str(ep.get("summary") or "").strip()
    head = f"{when}: "
    body = f"{title} — {summary}" if title and summary else (title or summary)
    return (head + body).strip()


def _day_part(iso: str) -> str:
    dt = parse_iso(iso)
    if dt is None:
        return ""
    h = dt.hour
    return "morning" if 5 <= h < 12 else ("afternoon" if h < 18 else "evening")
