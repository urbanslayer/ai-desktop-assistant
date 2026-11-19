"""Source resolution for read_aloud (docs/READ_ALOUD.md "Desktop client tools").

`source: auto` order: explicit path → hub bookmark whose title matches the
query (fuzzy) → Obsidian note (when the Local REST API is configured) → the
active Kate document (when awareness is on; unsaved warning) → find_file
over its normal roots. File rules: the existing appedit safety (under $HOME
only, never dot/config dirs, no symlink escape). Ambiguous → ToolError
listing up to 5 candidates.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from riko.appedit import files as appedit_files
from riko.client_tools import ToolError

from .dockey import doc_key as compute_doc_key
from .extractors import FORMATS, extractor_for


@dataclass
class Prepared:
    """A resolved, extractable document ready for narration."""
    path: Path
    format: str
    title: str
    doc_key: str
    size_bytes: int
    source: dict            # bookmark source object
    extractor: object = None
    warn: str = ""          # e.g. the unsaved-Kate-tab note
    bookmark: dict | None = None  # matched existing bookmark (pre-fill)
    resume: dict = field(default_factory=dict)  # {chapter_index, paragraph_index, sentence_index}


def cache_dir() -> Path:
    return Path(os.environ.get("RIKO_READING_CACHE")
                or (Path.home() / ".cache" / "riko" / "reading"))


def _prepare(path: Path, source: dict, doc_converter: str = "auto",
             runner=None) -> Prepared:
    path = Path(path)
    fmt = (source.get("format") or "").strip()
    if not fmt:
        from .extractors import format_for
        fmt = format_for(path)
    ext = extractor_for(path, doc_converter=doc_converter, runner=runner)
    try:
        title = ext.title()
    except Exception:
        title = path.stem
    return Prepared(
        path=path, format=fmt, title=title,
        doc_key=compute_doc_key(path),
        size_bytes=path.stat().st_size,
        source=source, extractor=ext)


def _from_path(path, doc_converter="auto", runner=None) -> Prepared:
    safe = appedit_files.safe_target(path, must_exist=True)
    if not safe.is_file():
        raise ToolError(f"{safe} is not a file I can read")
    return _prepare(safe, {"kind": "file", "path": str(safe)},
                    doc_converter, runner)


# ── hub bookmark by title ────────────────────────────────────

def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", (s or "").lower()).split()


def _title_match(query: str, title: str) -> bool:
    q, t = _norm(query), _norm(title)
    if not q or not t:
        return False
    if q == t or " ".join(q) in " ".join(t) or " ".join(t) in " ".join(q):
        return True
    return bool(set(q) & set(t)) and len(set(q) & set(t)) >= max(1, len(set(q)) - 1)


def bookmark_by_title(bookmarks, query: str):
    best, best_hits = None, 0
    for b in bookmarks or []:
        toks = set(_norm(b.get("title", "")))
        hits = len(toks & set(_norm(query)))
        if hits > best_hits:
            best, best_hits = b, hits
    return best if best_hits >= 1 else None


def _resolve_bookmark(bookmark, hub, doc_converter="auto", runner=None) -> Prepared:
    source = dict(bookmark.get("source") or {})
    kind = source.get("kind")
    if kind == "upload":
        return _from_upload(source.get("upload_id", ""),
                            source.get("filename", "document"), hub,
                            doc_converter, runner, known_key=bookmark.get("doc_key"))
    if kind == "obsidian":
        p = _obsidian_note(source.get("path"))
        prep = _prepare_note(p, source.get("path"))
    elif kind in ("file", None):
        path = source.get("path") or ""
        if not path or not Path(os.path.expanduser(path)).is_file():
            raise ToolError(f"the source file for “{bookmark.get('title')}” "
                            f"is gone ({path})")
        prep = _from_path(path, doc_converter, runner)
        # file edited in place / moved: caller re-keys on extractors match
    else:  # kate document bookmark: read the file it points at
        path = source.get("path") or ""
        if not path or not Path(os.path.expanduser(path)).is_file():
            raise ToolError(f"the document for “{bookmark.get('title')}” "
                            f"is not open/available right now")
        prep = _from_path(path, doc_converter, runner)
        prep.source = {"kind": "kate", "path": str(prep.path)}
    prep.bookmark = bookmark
    prep.resume = {k: bookmark.get(k, 0) for k in
                   ("chapter_index", "paragraph_index", "sentence_index")}
    return prep


# ── uploads ──────────────────────────────────────────────────

# the hub hands out ids like 'upl-...'; the event/tool payload is outside
# input, so it must never steer the destination path (review R1 finding 5)
_UPLOAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _from_upload(upload_id: str, filename: str, hub, doc_converter="auto",
                 runner=None, known_key: str | None = None) -> Prepared:
    uid = str(upload_id or "")
    if not _UPLOAD_ID_RE.fullmatch(uid):
        raise ToolError("read_aloud: bad upload id (expected a short "
                        "alphanumeric token)")
    ext = Path(str(filename or "")).suffix.lower()
    if ext not in FORMATS:
        raise ToolError(f"read_aloud: upload {uid} is not a readable "
                        f"document type ({ext or 'no extension'})")
    dest = cache_dir() / f"{uid}{ext}"
    if dest.parent != cache_dir():          # belt and braces
        raise ToolError("read_aloud: upload id escaped the cache dir")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    hub.upload_stream(upload_id, tmp)
    tmp.replace(dest)
    return _prepare(dest, {"kind": "upload", "upload_id": uid,
                           "filename": str(filename or dest.name),
                           "format": ext.lstrip(".")},
                    doc_converter, runner)


# ── Obsidian ─────────────────────────────────────────────────

def _obsidian_configured() -> bool:
    try:
        from riko.appedit import obsidian
        return bool(obsidian.key_is_set())
    except Exception:
        return False


def _obsidian_note(vault_path: str):
    from riko.appedit import obsidian
    text, _etag = obsidian._client().read(vault_path)
    return text


def _write_note_tmp(vault_path: str, text: str) -> Path:
    """Obsidian notes are markdown text from the REST API; park it in the
    reading cache so extractors/doc_key work like any other file."""
    stem = Path(vault_path).stem or "note"
    dest = cache_dir() / f"obsidian-{re.sub(r'[^A-Za-z0-9._-]', '_', stem)}.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    dest.write_bytes(data)
    return dest


def _prepare_note(text, vault_path: str, doc_converter="auto",
                  runner=None) -> Prepared:
    dest = _write_note_tmp(vault_path, text)
    prep = _prepare(dest, {"kind": "obsidian", "path": vault_path},
                    doc_converter, runner)
    prep.title = Path(vault_path).stem or prep.title
    return prep


def _obsidian_by_query(query: str, doc_converter="auto", runner=None) -> Prepared:
    from riko.appedit import obsidian
    rows = obsidian._client().search(query, max_results=5) or []
    hits = [r for r in rows if isinstance(r, dict)
            and str(r.get("filename") or r.get("path") or "").endswith(".md")]
    if not hits:
        raise ToolError(f"no Obsidian note matches “{query}”")
    if len(hits) > 1:
        names = ", ".join(str(h.get("filename") or h.get("path"))
                          for h in hits[:5])
        raise ToolError(f"several Obsidian notes match “{query}”: {names} — "
                        "which one?")
    vp = str(hits[0].get("filename") or hits[0].get("path"))
    return _prepare_note(_obsidian_note(vp), vp, doc_converter, runner)


# ── Kate active document ─────────────────────────────────────

_PATH_TOKEN = re.compile(r"([/~][^\s:|—–-]*\.[A-Za-z0-9]{1,6})")


def _kate_active(sense, doc_converter="auto", runner=None) -> Prepared:
    from riko.appedit.kate import kate_tabs
    tabs = kate_tabs(sense) if sense is not None else {"windows": [], "sessions": []}
    wins = sorted(tabs.get("windows") or [],
                  key=lambda w: not w.get("focused"))
    path = unsaved = None
    for w in wins:
        m = _PATH_TOKEN.search(str(w.get("title") or ""))
        if m and m.group(1).lower().rsplit(".", 1)[-1] in \
                {e.lstrip(".") for e in FORMATS}:
            path, unsaved = m.group(1), bool(w.get("unsaved"))
            break
    if path is None:
        for sess in tabs.get("sessions") or []:
            for doc in sess.get("documents") or []:
                if str(doc).lower().rsplit(".", 1)[-1] in \
                        {e.lstrip(".") for e in FORMATS}:
                    path = str(doc)
                    break
            if path:
                break
    if not path:
        raise ToolError("I can't see a readable document open in Kate")
    prep = _from_path(path, doc_converter, runner)
    prep.source = {"kind": "kate", "path": str(prep.path)}
    if unsaved:
        prep.warn = (" (careful: the Kate tab has unsaved changes — "
                     "I'm reading the saved copy on disk)")
    return prep


# ── find_file fallback ───────────────────────────────────────

def _find_document(query: str, doc_converter="auto", runner=None) -> Prepared:
    res = appedit_files.find_file(query)
    hits = [r for r in res.get("results") or []
            if Path(str(r.get("path") or "")).suffix.lower() in FORMATS]
    if not hits:
        raise ToolError(f"I found no readable document named “{query}” "
                        f"(searched {', '.join(res.get('roots') or [])})")
    top = hits[0]
    ambiguous = [h for h in hits[1:4]
                 if Path(str(h["path"])).stem.lower()
                 == Path(str(top["path"])).stem.lower()]
    if len(hits) > 1 and ambiguous:
        cand = ", ".join(str(h["path"]) for h in hits[:5])
        raise ToolError(f"several files match “{query}”: {cand} — which one?")
    return _from_path(top["path"], doc_converter, runner)


# ── the dispatcher ───────────────────────────────────────────

def resolve(*, hub, query=None, source=None, path=None, upload_id=None,
            sense=None, bookmarks=None, doc_converter="auto", runner=None,
            obsidian_lookup=None, kate_lookup=None, find_lookup=None) -> Prepared:
    """Order per the contract; hub/sense may be None (skips those kinds)."""
    source = (source or "auto").strip().lower()
    q = str(query or "").strip()

    if source == "path" or source == "file" or path \
            and source in ("auto", "path", "file"):
        if source in ("path", "file") and not (path or q):
            raise ToolError("read_aloud: source=file needs a path or a "
                            "file name")
        if path:
            return _from_path(path, doc_converter, runner)
        # the hub sent source='file' with a filename-shaped query (review
        # R1 finding 4): search the find_file roots, not bookmarks/notes
        return (find_lookup or _find_document)(q, doc_converter, runner)
    if source == "upload" or (upload_id and source in ("auto", "upload")):
        if hub is None:
            raise ToolError("read_aloud: the hub is offline, uploads can't "
                            "be fetched")
        filename = ""
        try:
            ups = (hub.reading_uploads_list() or {}).get("uploads") or []
            filename = next((u.get("filename", "") for u in ups
                             if u.get("id") == upload_id), "")
        except Exception:
            pass
        return _from_upload(upload_id, filename, hub, doc_converter, runner)
    if source == "obsidian":
        if not _obsidian_configured():
            raise ToolError("Obsidian isn't set up (no Local REST API key)")
        return (obsidian_lookup or _obsidian_by_query)(q, doc_converter, runner)
    if source == "kate":
        return (kate_lookup or _kate_active)(sense, doc_converter, runner)
    if source == "bookmark":
        if bookmarks is None and hub is not None and q:
            try:
                listed = (hub.reading_list() or {}).get("bookmarks") or []
                bookmarks = bookmark_by_title(listed, q)
            except Exception:
                bookmarks = None
        if bookmarks is None:
            raise ToolError(f"read_aloud: no saved bookmark matches "
                            f"“{q}” — nothing to resume from")
        return _resolve_bookmark(bookmarks, hub, doc_converter, runner)

    # auto
    if path:
        return _from_path(path, doc_converter, runner)
    if q and hub is not None:
        try:
            listed = (hub.reading_list() or {}).get("bookmarks") or []
        except Exception:
            listed = []
        b = bookmark_by_title(listed, q)
        if b is not None:
            try:
                return _resolve_bookmark(b, hub, doc_converter, runner)
            except ToolError:
                pass  # bookmark's file is gone: fall through to a real search
    if q and _obsidian_configured():
        try:
            return (obsidian_lookup or _obsidian_by_query)(q, doc_converter, runner)
        except ToolError:
            raise
        except Exception:
            pass  # REST died mid-query: keep going, Kate/find_file may know
    if q and sense is not None and getattr(sense, "awareness", None) \
            and sense.awareness.enabled:
        try:
            return (kate_lookup or _kate_active)(sense, doc_converter, runner)
        except ToolError:
            pass
    if q:
        return (find_lookup or _find_document)(q, doc_converter, runner)
    raise ToolError("read_aloud: tell me what to read (a path, a note, an "
                    "open document or a title)")
