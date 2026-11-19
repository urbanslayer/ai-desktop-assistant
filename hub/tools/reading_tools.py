"""The `reading_list` hub tool (docs/READ_ALOUD.md): what is she in the
middle of reading? Read risk / permission ALWAYS, like list_timers — it
answers "what were we reading?" from the hub's owner-wide bookmark store
without waking the desktop.
"""
from datetime import datetime, timezone

from .registry import ToolSpec

DESCRIPTION = (
    "List the owner's in-progress read-aloud documents (bookmarks the "
    "desktop narrator keeps on the hub): title, chapter, progress and when "
    "it was last read. Use for 'what am I reading', 'what were we reading', "
    "'where did we stop'. Reading itself runs on the desktop "
    "(read_aloud / reading_control client tools).")

PARAMETERS = {"type": "object", "properties": {}, "additionalProperties": False}


def _last_read_phrase(iso: str | None, now=None) -> str:
    """Human relative phrase for the one-line message ('yesterday',
    '3 hours ago', 'never')."""
    if not iso:
        return "never"
    try:
        then = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc)
    except ValueError:
        return "recently"
    now = now or datetime.now(timezone.utc)
    secs = max(0, int((now - then).total_seconds()))
    if secs < 90:
        return "just now"
    if secs < 3600:
        m = secs // 60
        return f"{m} minute{'s' if m != 1 else ''} ago"
    if secs < 86400:
        h = secs // 3600
        return f"{h} hour{'s' if h != 1 else ''} ago"
    if secs < 172800:
        return "yesterday"
    return f"on {iso[:10]}"


def build_reading_specs(store) -> list:
    """reading_list rides the per-turn tool build (like timers): it needs
    the store, nothing else. Bookmarks are owner-wide, so no persona binds
    it — persona is only informational on the row."""

    def run(args: dict) -> dict:
        rows = [b for b in store.list_bookmarks() if b["status"] != "finished"]
        items = [{
            "title": b["title"] or "untitled",
            "chapter": int(b["chapter_index"]) + 1,
            "chapters_total": int(b["chapters_total"]),
            "progress_pct": round(float(b["progress"]) * 100),
            "last_read": _last_read_phrase(b["last_read_at"]),
        } for b in rows[:10]]
        if not items:
            return {"message": "Nothing is in progress right now.",
                    "items": []}
        top = items[0]
        total = f" of {top['chapters_total']}" if top["chapters_total"] else ""
        message = (f"You're {top['progress_pct']}% into {top['title']} "
                   f"(chapter {top['chapter']}{total}), "
                   f"last read {top['last_read']}.")
        if len(items) > 1:
            message += f" {len(items) - 1} other in-progress " \
                       f"document{'s' if len(items) > 2 else ''} in the list."
        return {"message": message, "items": items}

    return [ToolSpec(
        name="reading_list", display="reading_list",
        description=DESCRIPTION, parameters=PARAMETERS,
        source="hub", risk="read", run=run,
        label=lambda args: "checking what you're reading")]
