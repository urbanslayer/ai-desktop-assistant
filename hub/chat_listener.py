"""The web chat's own listener (docs/WEBCHAT.md "The second port", WC1).

A tiny ASGI app the hub serves on RIKO_CHAT_PORT (default 8005) next to the
main hub port, inside the SAME process (one store, one event bus, one set of
turn locks):

- ``GET /``            -> hub/webchat/index.html (a short placeholder page
                          while the chat page itself is not built yet);
- ``GET /webchat/<p>`` -> the file under hub/webchat/ (no directory
                          listing; ``..``/absolute/backslash/NUL segments and
                          anything resolving outside the folder -> 404);
- ``/api/...``         -> forwarded in-process to the main hub app, so auth
                          (the hub key) and every route behave exactly as on
                          the main port;
- anything else        -> 404.

Static files only answer GET/HEAD. No imports from server.py (main() wires
the two together).
"""
from __future__ import annotations

import mimetypes
from pathlib import Path

WEBCHAT_DIR = Path(__file__).resolve().parent / "webchat"

PLACEHOLDER_HTML = (
    "<!doctype html><meta charset=\"utf-8\"><title>Riko chat</title>"
    "<p>The Riko web chat page is not installed in this hub build yet "
    "(hub/webchat/index.html is missing). The chat API is available under "
    "/api/conversations on this port.</p>\n")

_TYPES = {".js": "text/javascript", ".mjs": "text/javascript",
          ".css": "text/css", ".html": "text/html", ".json": "application/json",
          ".svg": "image/svg+xml", ".map": "application/json",
          ".woff2": "font/woff2", ".md": "text/markdown", ".txt": "text/plain"}


def _content_type(path: Path) -> str:
    ctype = _TYPES.get(path.suffix.lower()) or mimetypes.guess_type(path.name)[0] \
        or "application/octet-stream"
    if ctype.startswith("text/") or ctype in ("application/json",):
        ctype += "; charset=utf-8"
    return ctype


def safe_file(root: Path, rel: str) -> Path | None:
    """The regular file `rel` names under `root`, or None. Rejects empty,
    '.', '..', backslash and NUL segments outright, then requires the
    RESOLVED path (symlinks followed) to stay inside the resolved root."""
    if not rel or rel.startswith("/") or "\\" in rel or "\x00" in rel:
        return None
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    try:
        base = root.resolve()
        target = (base / rel).resolve()
    except (OSError, RuntimeError):
        return None
    try:
        target.relative_to(base)
    except ValueError:
        return None
    return target if target.is_file() else None


class ChatListener:
    """ASGI app for the chat port. `api_app` is the main hub app (FastAPI);
    `webchat_dir` is overridable for tests."""

    def __init__(self, api_app, webchat_dir: Path | str | None = None):
        self.api_app = api_app
        self.webchat_dir = Path(webchat_dir) if webchat_dir else WEBCHAT_DIR

    async def __call__(self, scope, receive, send):
        kind = scope.get("type")
        if kind == "lifespan":
            # the chat server runs with lifespan="off"; answer politely if a
            # host runs it anyway (startup work belongs to the main server)
            while True:
                msg = await receive()
                if msg["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif msg["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        path = scope.get("path") or "/"
        if path == "/api" or path.startswith("/api/"):
            return await self.api_app(scope, receive, send)
        if kind != "http":
            return  # websockets etc.: not served here (connection dropped)
        method = scope.get("method", "GET").upper()
        if method not in ("GET", "HEAD"):
            return await self._plain(send, 404, b"not found\n", method)
        if path in ("/", "/index.html"):
            index = self.webchat_dir / "index.html"
            if index.is_file():
                return await self._file(send, index, method)
            return await self._plain(send, 200, PLACEHOLDER_HTML.encode(),
                                     method, "text/html; charset=utf-8")
        if path.startswith("/webchat/"):
            target = safe_file(self.webchat_dir, path[len("/webchat/"):])
            if target is not None:
                return await self._file(send, target, method)
        return await self._plain(send, 404, b"not found\n", method)

    @staticmethod
    async def _plain(send, status: int, body: bytes, method: str,
                     ctype: str = "text/plain; charset=utf-8"):
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", ctype.encode()),
                                (b"content-length", str(len(body)).encode()),
                                (b"cache-control", b"no-cache")]})
        await send({"type": "http.response.body",
                    "body": b"" if method == "HEAD" else body})

    async def _file(self, send, path: Path, method: str):
        try:
            data = path.read_bytes()
        except OSError:
            return await self._plain(send, 404, b"not found\n", method)
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", _content_type(path).encode()),
                                (b"content-length", str(len(data)).encode()),
                                (b"cache-control", b"no-cache"),
                                (b"x-content-type-options", b"nosniff")]})
        await send({"type": "http.response.body",
                    "body": b"" if method == "HEAD" else data})


def parse_chat_port(raw: str | None, default: int = 8005) -> int:
    """RIKO_CHAT_PORT: unset -> default; '' or '0' -> 0 (no chat listener)."""
    if raw is None:
        return default
    raw = str(raw).strip()
    if raw in ("", "0"):
        return 0
    port = int(raw)
    if not 0 < port < 65536:
        raise ValueError(f"RIKO_CHAT_PORT out of range: {raw}")
    return port


def parse_public_port(raw: str | None) -> int:
    """RIKO_CHAT_PUBLIC_PORT: the host-facing chat port GET /api/health
    reports (docker publishes ${RIKO_CHAT_PORT}:8005). Unset / '' / '0' /
    junk -> 0 = report the bind port."""
    try:
        port = int(str(raw or "").strip() or 0)
    except ValueError:
        return 0
    return port if 0 < port < 65536 else 0
