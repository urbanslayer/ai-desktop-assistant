"""Web chat attachments, round WC3 (docs/WEBCHAT.md "WC3 hub extras").

Pure helpers + the on-disk layout; server.py owns the routes and the store
owns the `attachments` rows (schema v15):

- `classify(data, name)` decides text vs image. Images are sniffed by MAGIC
  BYTES (png / jpeg / webp / gif), never by the file name: a `.png` that is
  really text is rejected, a picture named `.txt` is still a picture. Text
  must have one of TEXT_EXTS, decode as utf-8 and carry no NUL byte.
- ids are server-generated (`^[A-Za-z0-9_-]{1,40}$`); the file lives at
  `<data>/attachments/<conversation dir>/<id>`. A client-supplied name only
  ever becomes the DISPLAY name (`display_name`), never a path part.
- `turn_user_content` builds THE turn's user message for the LLM: text
  attachments inlined as `<attachment name="…">…</attachment>` (24,000 chars
  per message in total, truncated with a note), images as OpenAI
  `image_url` data-URL parts. `history_text` is what every LATER turn and
  the memory worker see instead: `[attached: name]` (text keeps its first
  2,000 chars), so the prompt never grows with old uploads.

WC4 (docs/WEBCHAT.md "WC4: document attachments") adds kind `document`
(pdf, docx, xlsx, xls, odf, pptx, epub, rtf, doc, ppt): `classify` decides it
by extension (the content is verified by hub/doc_extract.py, which the
upload route runs off the event loop), the ORIGINAL bytes stay at `<id>` and
the extracted text is a sidecar `<id>.txt` that turns, history and
`?as=text` read.

Stdlib only; no imports from server/store.
"""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
import shutil
from pathlib import Path

TEXT_EXTS = frozenset({"txt", "md", "csv", "json", "log", "py", "js", "ts",
                       "yaml", "yml", "toml", "html", "xml", "ini", "sh", "tsv"})
IMAGE_EXTS = frozenset({"png", "jpg", "jpeg", "webp", "gif"})
TEXT_MAX = 256 * 1024
IMAGE_MAX = 8 * 1024 * 1024
DOC_MAX = 20 * 1024 * 1024    # WC4 documents (= doc_extract.DOC_MAX)
UPLOAD_MAX = DOC_MAX          # the largest any kind may be
TURN_TEXT_CAP = 24_000        # inlined text per user message, all attachments
HISTORY_TEXT_CHARS = 2_000    # what later turns / transcripts keep of a text
SWEEP_AGE_S = 24 * 3600       # unclaimed uploads older than this are swept
NAME_MAX = 120

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_SAFE_DIR = re.compile(r"^[A-Za-z0-9_-]{1,80}$")

_TEXT_MIME = {"md": "text/markdown", "csv": "text/csv", "json": "application/json",
              "html": "text/html", "xml": "text/xml",
              "tsv": "text/tab-separated-values"}

# WC4 documents: ext -> real mime (kept in step with doc_extract.MIME)
DOC_MIME = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "docm": "application/vnd.ms-word.document.macroEnabled.12",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xlsm": "application/vnd.ms-excel.sheet.macroEnabled.12",
    "xls": "application/vnd.ms-excel",
    "ods": "application/vnd.oasis.opendocument.spreadsheet",
    "odt": "application/vnd.oasis.opendocument.text",
    "odp": "application/vnd.oasis.opendocument.presentation",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "epub": "application/epub+zip",
    "rtf": "application/rtf",
    "doc": "application/msword",
    "ppt": "application/vnd.ms-powerpoint",
}
DOC_EXTS = frozenset(DOC_MIME)


class AttachmentError(ValueError):
    """Rejected upload; `status` is the HTTP code the route answers."""

    def __init__(self, status: int, detail: str):
        super().__init__(detail)
        self.status = status
        self.detail = detail


def new_id() -> str:
    """24 url-safe chars, always inside ID_RE."""
    return secrets.token_urlsafe(18)[:24]


def valid_id(att_id) -> bool:
    return bool(ID_RE.match(str(att_id or "")))


def display_name(raw) -> str:
    """The name shown in the chat: the last path segment of what the client
    sent, control characters dropped, at most NAME_MAX chars. Never used as
    a path."""
    name = str(raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    if name in ("", ".", ".."):
        name = "attachment"
    return name[:NAME_MAX]


def ext_of(name: str) -> str:
    return _ext(name)


def _ext(name: str) -> str:
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def sniff_image(data: bytes) -> str | None:
    """Image mime from magic bytes, or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def classify(data: bytes, name: str) -> dict:
    """{kind, mime} for an upload, or raise AttachmentError (413 too large,
    415 unsupported type, 422 content does not match / not utf-8)."""
    mime = sniff_image(data)
    if mime:
        if len(data) > IMAGE_MAX:
            raise AttachmentError(413, "images are limited to 8 MiB")
        return {"kind": "image", "mime": mime}
    ext = _ext(name)
    if ext in IMAGE_EXTS:
        raise AttachmentError(422, f"'{name}' is not a png/jpeg/webp/gif image "
                                   "(checked by content, not by name)")
    if ext in DOC_EXTS:
        # WC4: the content check + extraction is doc_extract.extract()
        if len(data) > DOC_MAX:
            raise AttachmentError(413, "documents are limited to 20 MiB")
        return {"kind": "document", "mime": DOC_MIME[ext]}
    if ext not in TEXT_EXTS:
        raise AttachmentError(415, "unsupported file type; text files (" +
                              ", ".join(sorted(TEXT_EXTS)) +
                              "), documents (" + ", ".join(sorted(DOC_EXTS)) +
                              ") or png/jpeg/webp/gif images")
    if len(data) > TEXT_MAX:
        raise AttachmentError(413, "text files are limited to 256 KiB")
    if b"\x00" in data:
        raise AttachmentError(422, f"'{name}' is not a text file")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise AttachmentError(422, f"'{name}' is not utf-8 text") from None
    return {"kind": "text", "mime": _TEXT_MIME.get(ext, "text/plain")}


# ── disk layout ─────────────────────────────────────────────────────────────

def conv_dir_name(conversation_id: str) -> str:
    """Directory name for a conversation: the id itself when it is a plain
    token (every c_… id and normal main-<persona> ids), else a hash — so no
    id, however odd, can ever step outside the attachments root."""
    cid = str(conversation_id or "")
    if _SAFE_DIR.match(cid):
        return cid
    return "h_" + hashlib.sha256(cid.encode("utf-8")).hexdigest()[:32]


class AttachmentFiles:
    """The `<data>/attachments` tree. Paths are built ONLY from validated
    server ids."""

    def __init__(self, root: Path | str):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, conversation_id: str, att_id: str) -> Path:
        if not valid_id(att_id):
            raise AttachmentError(404, "unknown attachment")
        p = self.root / conv_dir_name(conversation_id) / att_id
        # belt and braces: the resolved path must stay under the root
        root = self.root.resolve()
        if root not in p.resolve().parents:
            raise AttachmentError(404, "unknown attachment")
        return p

    def write(self, conversation_id: str, att_id: str, data: bytes) -> Path:
        p = self.path(conversation_id, att_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".part")
        tmp.write_bytes(data)
        tmp.replace(p)
        return p

    def sidecar(self, conversation_id: str, att_id: str) -> Path:
        """WC4: `<id>.txt`, the extracted text of a document."""
        p = self.path(conversation_id, att_id)
        return p.with_name(p.name + ".txt")

    def write_text(self, conversation_id: str, att_id: str, text: str) -> Path:
        p = self.sidecar(conversation_id, att_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".part")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(p)
        return p

    def read(self, conversation_id: str, att_id: str) -> bytes | None:
        try:
            return self.path(conversation_id, att_id).read_bytes()
        except (OSError, AttachmentError):
            return None

    def remove(self, conversation_id: str, att_id: str) -> None:
        """The upload and (WC4) its `<id>.txt` sidecar."""
        try:
            self.path(conversation_id, att_id).unlink(missing_ok=True)
            self.sidecar(conversation_id, att_id).unlink(missing_ok=True)
        except (OSError, AttachmentError):
            pass

    def remove_conversation(self, conversation_id: str) -> None:
        d = self.root / conv_dir_name(conversation_id)
        if d.is_dir() and self.root.resolve() in d.resolve().parents:
            shutil.rmtree(d, ignore_errors=True)

    def text(self, conversation_id: str, att_id: str) -> str | None:
        """The text an LLM sees: a document's sidecar when there is one
        (WC4), else the upload itself decoded as utf-8."""
        try:
            side = self.sidecar(conversation_id, att_id)
            if side.is_file():
                return side.read_text(encoding="utf-8", errors="replace")
        except (OSError, AttachmentError):
            return None
        data = self.read(conversation_id, att_id)
        if data is None:
            return None
        return data.decode("utf-8", errors="replace")


# ── LLM views ───────────────────────────────────────────────────────────────

def meta(att) -> dict:
    """The public attachment object {id, name, kind, mime, size} (stored on
    the message row, returned by the API). Bare id strings are tolerated."""
    if isinstance(att, str):
        return {"id": att, "name": att, "kind": "text", "mime": "", "size": 0}
    return {"id": str(att.get("id") or ""), "name": str(att.get("name") or ""),
            "kind": str(att.get("kind") or ""), "mime": str(att.get("mime") or ""),
            "size": int(att.get("size") or 0)}


def _attr(name: str) -> str:
    return (name.replace("&", "&amp;").replace('"', "&quot;")
            .replace("<", "&lt;").replace(">", "&gt;"))


def turn_user_content(text: str, atts: list, files: AttachmentFiles,
                      conversation_id: str):
    """THE turn's user message content: a plain string when there are no
    images, else OpenAI content parts [text, image_url…]."""
    blocks: list[str] = []
    budget = TURN_TEXT_CAP
    images: list[dict] = []
    for a in atts or []:
        a = meta(a)
        if a["kind"] == "image":
            data = files.read(conversation_id, a["id"])
            if data is None:
                blocks.append(f"[attached: {a['name']} — the file is gone]")
                continue
            mime = sniff_image(data) or a["mime"] or "image/png"
            images.append({"type": "image_url", "image_url": {
                "url": f"data:{mime};base64," + base64.b64encode(data).decode("ascii")}})
            continue
        body = files.text(conversation_id, a["id"])
        if body is None:
            blocks.append(f"[attached: {a['name']} — the file is gone]")
            continue
        if len(body) > budget:
            if a["kind"] == "document":   # WC4 note: how much was shown
                body = body[:budget] + (f"\n[truncated: showed {budget:,} of "
                                        f"{len(body):,} chars]")
            else:
                cut = len(body) - budget
                body = body[:budget] + (f"\n[… truncated: {cut} more characters "
                                        "not shown — attachment limit reached]")
            budget = 0
        else:
            budget -= len(body)
        type_attr = (f' type="{_attr(_ext(a["name"]) or "document")}"'
                     if a["kind"] == "document" else "")
        blocks.append(f'<attachment name="{_attr(a["name"])}"{type_attr}>\n'
                      f'{body}\n</attachment>')
    joined = "\n\n".join(p for p in [str(text or "")] + blocks if p)
    if not images:
        return joined
    return [{"type": "text", "text": joined or "(image)"}] + images


def history_text(content: str, atts: list, files: AttachmentFiles | None,
                 conversation_id: str) -> str:
    """What a stored user message looks like in LATER turns' history and in
    memory-worker transcripts: its text plus one `[attached: name]` line per
    attachment; text attachments keep their first 2,000 chars."""
    if not atts:
        return content
    lines = [str(content or "")] if content else []
    for a in atts:
        a = meta(a)
        line = f"[attached: {a['name']}]"
        if a["kind"] != "image" and files is not None:
            body = files.text(conversation_id, a["id"])
            if body:
                excerpt = body[:HISTORY_TEXT_CHARS]
                if len(body) > HISTORY_TEXT_CHARS:
                    excerpt += "\n…"
                line += "\n" + excerpt
        lines.append(line)
    return "\n".join(lines)


def view_message(m: dict, files: AttachmentFiles | None) -> dict:
    """A copy of a stored message row whose content is the history view."""
    atts = m.get("attachments") or []
    if not atts:
        return m
    out = dict(m)
    out["content"] = history_text(m.get("content") or "", atts, files,
                                  str(m.get("conversation_id") or ""))
    return out


def content_disposition(kind: str, name: str) -> str:
    """inline for images, attachment for text/documents; ascii fallback +
    RFC 5987."""
    from urllib.parse import quote
    ascii_name = re.sub(r'[^A-Za-z0-9._ -]', "_", name)[:NAME_MAX] or "attachment"
    disp = "inline" if kind == "image" else "attachment"
    return f"{disp}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name)}"
