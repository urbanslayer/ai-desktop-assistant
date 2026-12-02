"""Fake Home Assistant with the Music Assistant integration, for
tests/test_hub_music_assistant*.py (docs/MUSIC_ASSISTANT.md round MA1).

CONTRACT-BUILT; REPLACE WITH A REAL CAPTURE once the owner adds the HA
Music Assistant integration (the reviewer captures GET /api/config,
/api/states, the template answer and a search service_response then).
Built from Home Assistant's documented shapes:

  * REST API (developers.home-assistant.io/docs/api/rest):
      GET  /api/config                 → {..., "components": [...]}
      GET  /api/states                 → [state objects]
      GET  /api/states/<entity_id>     → one state object, 404 unknown
      POST /api/template {"template"}  → text/plain render
      POST /api/services/<d>/<s>       → [changed states]
      POST /api/services/<d>/<s>?return_response
                                       → {"changed_states": [...],
                                          "service_response": {...}}
  * music_assistant actions (home-assistant.io/integrations/
    music_assistant, /actions/music_assistant.play_media):
      play_media {entity_id, media_id, media_type, artist, album, enqueue,
                  radio_mode}; search {config_entry_id, name, media_type,
                  limit, library_only} (response only) — the response keys
      are PLURAL lists (artists/albums/tracks/playlists/radio) of items
      {media_type, uri, name, version, image, favorite, explicit, artists,
      album}.
  * MA media players carry the extra attribute `mass_player_type`.
  * media_player.media_pause / media_play / media_next_track /
    media_previous_track / volume_set {entity_id, volume_level}.

Knobs: `installed` (music_assistant in components), `template_ok`
(POST /api/template answers 400 when False — the attribute fallback),
`plays` (play_media actually starts playback), `redirect_to` (every API
call answers 302 to that URL — the hub must not follow), `catalog`
(media_id → what the player then reports). `requests` records EVERY
request with its Authorization header, so tests can prove where a token
went.
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

FAKE_TOKEN = "fakehatoken" + "0123456789"   # never real
ENTRY_ID = "01JFAKEMAENTRY0000000000"


def _player(eid, name, state="idle", **attrs):
    return {"entity_id": eid, "state": state,
            "attributes": {"friendly_name": name, "mass_player_type": "player",
                           "active_queue": eid.split(".", 1)[1], **attrs},
            "last_changed": "2026-12-02T10:00:00+00:00",
            "last_updated": "2026-12-02T10:00:00+00:00"}


class FakeHAMusicAssistant:
    def __init__(self, token: str = FAKE_TOKEN):
        self.token = token
        self.installed = True
        self.template_ok = True
        self.plays = True
        self.redirect_to = ""
        self.catalog = {
            "tidal://track/122190815": {"media_title": "Halo",
                                        "media_artist": "Beyoncé",
                                        "media_album_name": "I AM...SASHA FIERCE"},
            "tidal://album/77777": {"media_title": "Track One",
                                    "media_artist": "Some Band",
                                    "media_album_name": "Some Album"},
            "tidal://track/555": {"media_title": "Search Hit",
                                  "media_artist": "MA Artist"},
        }
        self.search_results = {"tracks": [{
            "media_type": "track", "uri": "tidal://track/555",
            "name": "Search Hit", "version": "", "image": None,
            "favorite": False, "explicit": False,
            "artists": [{"media_type": "artist", "uri": "tidal://artist/9",
                         "name": "MA Artist", "version": "", "image": None}],
            "album": None}], "artists": [], "albums": [], "playlists": [],
            "radio": [], "audiobooks": [], "podcasts": []}
        self.states = [
            _player("media_player.riko_show", "Riko Show"),
            _player("media_player.kitchen_speaker", "Kitchen Speaker",
                    "playing", media_title="Old Song",
                    media_artist="Old Artist"),
            {"entity_id": "media_player.tv", "state": "off",
             "attributes": {"friendly_name": "TV"}},
            {"entity_id": "button.riko_show_favorite", "state": "unknown",
             "attributes": {"friendly_name": "Riko Show Favorite"}},
            {"entity_id": "light.kitchen", "state": "on",
             "attributes": {"friendly_name": "Kitchen"}},
        ]
        self.requests: list[dict] = []
        self.services: list[dict] = []
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.srv.fake = self
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        host, port = self.srv.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()

    def find(self, eid):
        return next((r for r in self.states if r["entity_id"] == eid), None)

    def ma_ids(self):
        ids = [r["entity_id"] for r in self.states
               if "mass_player_type" in r["attributes"]]
        ids.append("button.riko_show_favorite")   # integration_entities
        return ids if self.installed else []      # lists every domain

    def remove_player(self, eid):
        self.states = [r for r in self.states if r["entity_id"] != eid]


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    @property
    def fake(self) -> FakeHAMusicAssistant:
        return self.server.fake

    def _reply(self, code, payload, ctype="application/json"):
        body = payload.encode() if isinstance(payload, str) else \
            json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            return None

    def _gate(self, method):
        body = self._body() if method == "POST" else None
        self.fake.requests.append({
            "method": method, "path": self.path,
            "auth": self.headers.get("Authorization", ""), "body": body})
        if self.fake.redirect_to:
            self.send_response(302)
            self.send_header("Location", self.fake.redirect_to + self.path)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None, False
        if self.headers.get("Authorization") != f"Bearer {self.fake.token}":
            self._reply(401, {"message": "Unauthorized"})
            return None, False
        return body, True

    def do_GET(self):
        _, ok = self._gate("GET")
        if not ok:
            return
        path = urlsplit(self.path).path
        f = self.fake
        if path == "/api/config":
            comps = ["api", "http", "media_player", "template"]
            if f.installed:
                comps.append("music_assistant")
            return self._reply(200, {"components": comps,
                                     "version": "2026.11.0",
                                     "location_name": "Home"})
        if path == "/api/states":
            return self._reply(200, f.states)
        if path.startswith("/api/states/"):
            row = f.find(path[len("/api/states/"):])
            if row is None:
                return self._reply(404, {"message": "Entity not found."})
            return self._reply(200, row)
        return self._reply(404, {"message": "not found"})

    def do_POST(self):
        body, ok = self._gate("POST")
        if not ok:
            return
        f = self.fake
        parts = urlsplit(self.path)
        path, query = parts.path, parts.query
        if body is None:
            return self._reply(400, {"message": "Invalid JSON"})
        if path == "/api/template":
            if not f.template_ok:
                return self._reply(400, {"message": "Error rendering "
                                                    "template"})
            tpl = str(body.get("template") or "")
            if "integration_entities('music_assistant')" in tpl:
                return self._reply(200, json.dumps(f.ma_ids()), "text/plain")
            if "config_entry_id(" in tpl:
                return self._reply(200, ENTRY_ID if f.installed else "None",
                                   "text/plain")
            return self._reply(200, "", "text/plain")
        if path.startswith("/api/services/"):
            domain, _, service = path[len("/api/services/"):].partition("/")
            f.services.append({"domain": domain, "service": service,
                               "data": body, "query": query})
            return self._service(domain, service, body,
                                 "return_response" in query)
        return self._reply(404, {"message": "not found"})

    def _service(self, domain, service, data, want_response):
        f = self.fake
        if domain == "music_assistant" and not f.installed:
            return self._reply(400, {"message": "Service not found"})
        if domain == "music_assistant" and service == "search":
            if not want_response:
                return self._reply(400, {"message": "Service call requires "
                                                    "responses but caller "
                                                    "did not ask"})
            return self._reply(200, {"changed_states": [],
                                     "service_response": f.search_results})
        if want_response:
            return self._reply(400, {"message": "Service does not support "
                                                "responses"})
        row = f.find(str(data.get("entity_id") or ""))
        if row is None:
            return self._reply(400, {"message": "entity not found"})
        attrs = row["attributes"]
        if domain == "music_assistant" and service == "play_media":
            if f.plays:
                row["state"] = "playing"
                attrs.update(f.catalog.get(str(data.get("media_id")), {}))
            return self._reply(200, [row])
        if domain == "media_player":
            if service == "media_pause":
                row["state"] = "paused"
            elif service == "media_play":
                row["state"] = "playing"
            elif service in ("media_next_track", "media_previous_track"):
                attrs["media_title"] = ("Next Song" if service ==
                                        "media_next_track" else "Prev Song")
            elif service == "volume_set":
                attrs["volume_level"] = data.get("volume_level")
            return self._reply(200, [row])
        return self._reply(400, {"message": "Service not found"})


class ForeignHost:
    """A second loopback server standing in for any non-HA host: it must
    never see a request (with or without a token)."""

    def __init__(self):
        self.requests: list[dict] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _any(self):
                outer.requests.append({"path": self.path, "auth":
                                       self.headers.get("Authorization", "")})
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"[]")
            do_GET = do_POST = _any

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        host, port = self.srv.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()
