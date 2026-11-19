"""Client tools: read_aloud / reading_control / reading_status.

Names, args and results are literal (docs/READ_ALOUD.md). Registered via
client_tools.register_extra with always=True: they appear whenever
`reading.enabled` is on — desktop awareness is NOT the gate (docs/API.md
"Client tool channel").
"""

from __future__ import annotations

_OBJ = {"type": "object", "additionalProperties": False}

TOOL_SPECS = [
    {
        "name": "read_aloud", "risk": "act", "permission_default": "always",
        "description": (
            "Read a document or book to the owner, straight through, in "
            "your own voice. Sources: an explicit path, a document title "
            "(searches bookmarks, Obsidian, Kate, his files), an upload id "
            "from the web page, or a bookmark. Narration starts after your "
            "current reply's speech ends — answer in ONE short honest line "
            "(the tool result tells you the title and chapter). Formats: "
            "txt, md, epub, docx, odt, rtf, html, pdf (text layer), legacy "
            ".doc. DRM ebooks and scanned PDFs: refuse, say why."),
        "parameters": dict(
            _OBJ,
            properties={
                "query": {"type": "string",
                          "description": "what to read: title, note name, "
                                         "file name ('my trip note')"},
                "source": {"type": "string",
                           "enum": ["auto", "file", "obsidian", "kate",
                                    "upload", "bookmark"],
                           "description": "default auto (path → bookmark → "
                                          "Obsidian → Kate → file search)"},
                "path": {"type": "string",
                         "description": "file path (under $HOME)"},
                "upload_id": {"type": "string",
                              "description": "web-page upload id"},
                "chapter": {"type": ["integer", "string"],
                            "description": "chapter number (1-based) or "
                                           "title to start at"},
                "from_start": {"type": "boolean",
                               "description": "ignore the saved bookmark"},
            }),
    },
    {
        "name": "reading_control", "risk": "act", "permission_default": "always",
        "description": (
            "Control read-aloud: pause, resume, stop, skip/back a "
            "paragraph, next/previous chapter, go to chapter N, or report "
            "where you are. resume with nothing playing picks up the most "
            "recent unfinished book. One-line message back — say it."),
        "parameters": dict(
            _OBJ,
            properties={
                "action": {"type": "string",
                           "enum": ["pause", "resume", "stop",
                                    "next_paragraph", "previous_paragraph",
                                    "next_chapter", "previous_chapter",
                                    "goto_chapter", "where"]},
                "chapter": {"type": ["integer", "string"],
                            "description": "for goto_chapter"},
            },
            required=["action"]),
    },
    {
        "name": "reading_status", "risk": "read", "permission_default": "always",
        "description": ("Read-aloud state: idle/reading/paused plus title, "
                        "chapter and progress. Cheap; no side effects."),
        "parameters": dict(_OBJ, properties={}),
    },
]


def reading_tools():
    return [dict(t) for t in TOOL_SPECS]


def reading_executors(manager, *, resolve_fn=None):
    """name -> callable map for the ClientRuntime."""

    def read_aloud(query=None, source=None, path=None, upload_id=None,
                   chapter=None, from_start=False, **_kw):
        prepared = resolve_fn(query=query, source=source, path=path,
                              upload_id=upload_id)
        return manager.start(prepared, chapter=chapter,
                             from_start=bool(from_start))

    def control(action=None, chapter=None, **_kw):
        if not action:
            from riko.client_tools import ToolError
            raise ToolError("reading_control: action is required")
        return manager.control(action, chapter=chapter)

    def status(**_kw):
        return manager.status()

    return {"read_aloud": read_aloud,
            "reading_control": control,
            "reading_status": status}
