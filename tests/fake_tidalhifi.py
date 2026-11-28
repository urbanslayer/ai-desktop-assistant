"""Fake TIDAL Hi-Fi local API (docs/ANDROID.md round T3 testing rule).

Built from the REAL 9.0.1 sources (src/features/api/{player,current,health}.ts
+ swagger.json at tag 9.0.1), route for route, status for status, content
type for content type:

  GET  /health                    200 application/json {status:"healthy",
                                timestamp, uptime, version, service:
                                "tidal-hifi-api"}                        health.ts
  POST /player/play/{type}/{id}   type ∉ {track,album,playlist} -> 400
                                text/plain "Invalid media type, expected
                                one of: track, album, playlist"; else 200
                                text/plain "OK" (replaces the queue)    player.ts
  POST /player/{play,pause,next,previous,playpause}  200 text/plain "OK"
  POST /player/{favorite,shuffle,repeat}/toggle      200 text/plain "OK"
  PUT  /player/volume?volume=N    200 text/plain "OK" (number parsed, no
                                server-side range check in 9.0.1)
  PUT  /player/seek/{absolute,relative}?seconds=N    200 text/plain "OK"
  GET  /current                   200 application/json — mediaInfo spread
                                incl. artist == artists and the live
                                volume (mediaInfo.volume exists in the
                                model even though the swagger example
                                omits it)                                  current.ts

State the tests drive: .healthy (off = connection-level outage is faked by
stopping the server; off answers nothing here — we flip to 503 to test the
status mapping too), .queue (last play-by-id), .media (the /current body,
settable by play via .catalog), .volume (mutated by PUT), .requests (exact
(method, path, query) tuples — the exact-argv rule on the wire).

Runs on a scratch port (bind 0), 127.0.0.1 only — never the owner's live
47836, never the real app, never a GUI.
"""
from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PLAYABLE = ("track", "album", "playlist")

BASE_MEDIA = {
    "title": "", "artists": "", "album": "", "icon": "", "playingFrom": "",
    "status": "stopped", "url": "", "current": "0:00", "currentInSeconds": 0,
    "duration": "0:00", "durationInSeconds": 0, "image": "",
    "localAlbumArt": "", "favorite": False,
    "player": {"status": "stopped", "shuffle": False, "repeat": "off"},
}


class FakeTidalHiFi:
    def __init__(self):
        self.media = dict(BASE_MEDIA)
        self.media["volume"] = 0.7
        self.volume = 0.7
        self.healthy = True
        self.catalog = {}          # "<type>/<id>" -> {title, artists, album}
        self.queue = []            # every play-by-id, in order
        self.requests = []         # (METHOD, path, query_string)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    # ── seam ──────────────────────────────────────────────────────────────
    @property
    def base(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    @property
    def port(self) -> int:
        return self.server.server_address[1]

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def seed(self, kind, item_id, title, artists="", album=""):
        self.catalog[f"{kind}/{item_id}"] = {"title": title,
                                             "artists": artists, "album": album}

    def set_media(self, **kw):
        self.media.update(kw)
        if "volume" in kw:
            self.volume = kw["volume"]
        status = self.media.get("status")
        self.media["player"] = dict(self.media.get("player") or {},
                                    status=status or "stopped")

    # ── the server ────────────────────────────────────────────────────────
    def _handler(self):
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):   # quiet
                pass

            def _send(self, status, ctype, body):
                raw = body.encode("utf-8") if isinstance(body, str) else body
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _route(self, method):
                parsed = urlparse(self.path)
                path = parsed.path
                outer.requests.append((method, path, parsed.query))
                if path == "/health":
                    if not outer.healthy:
                        self._send(503, "application/json",
                                   json.dumps({"status": "unhealthy"}))
                        return
                    self._send(200, "application/json", json.dumps({
                        "status": "healthy",
                        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z",
                                                   time.gmtime()),
                        "uptime": 12345.67, "version": "9.0.1",
                        "service": "tidal-hifi-api"}))
                    return
                if path == "/current":
                    body = dict(outer.media)
                    body["artist"] = body.get("artists", "")   # current.ts
                    self._send(200, "application/json", json.dumps(body))
                    return
                if method == "POST" and path.startswith("/player/play/"):
                    parts = path.split("/")     # ['', 'player', 'play', t, id]
                    mediatype = parts[3] if len(parts) > 3 else ""
                    if mediatype not in PLAYABLE:
                        self._send(400, "text/plain",
                                   "Invalid media type, expected one of: "
                                   "track, album, playlist")   # player.ts verbatim
                        return
                    item_id = parts[4] if len(parts) > 4 else ""
                    outer.queue.append((mediatype, item_id))
                    hit = outer.catalog.get(f"{mediatype}/{item_id}")
                    if hit:
                        outer.set_media(title=hit["title"],
                                        artists=hit["artists"],
                                        album=hit["album"], status="playing",
                                        duration="3:45", durationInSeconds=225)
                    self._send(200, "text/plain", "OK")
                    return
                if method == "PUT" and path == "/player/volume":
                    q = parse_qs(parsed.query)
                    try:
                        outer.volume = float((q.get("volume") or ["0"])[0])
                        outer.set_media(volume=outer.volume)
                    except ValueError:
                        pass                    # parseFloat -> 0 default; keep
                    self._send(200, "text/plain", "OK")
                    return
                if method == "POST" and path in (
                        "/player/play", "/player/pause", "/player/next",
                        "/player/previous", "/player/playpause",
                        "/player/favorite/toggle", "/player/shuffle/toggle",
                        "/player/repeat/toggle"):
                    if path == "/player/play":
                        outer.set_media(status="playing")
                    if path == "/player/pause":
                        outer.set_media(status="paused")
                    self._send(200, "text/plain", "OK")
                    return
                if method == "PUT" and path in ("/player/seek/absolute",
                                                "/player/seek/relative"):
                    self._send(200, "text/plain", "OK")
                    return
                self._send(404, "text/html",
                           "<html><head><title>Error</title></head>"
                           "<body>Cannot " + method + " " + path + "</body></html>")

            def do_GET(self):
                self._route("GET")

            def do_POST(self):
                self._route("POST")

            def do_PUT(self):
                self._route("PUT")

        return Handler


class DeadTidalHiFi:
    """Everything answers 503 (API enabled but unhealthy) — the health
    STATUS-mapping case; a real outage is the server-stopped case."""

    def __init__(self, inner: FakeTidalHiFi):
        self.inner = inner
        inner.healthy = False

    @property
    def base(self):
        return self.inner.base
