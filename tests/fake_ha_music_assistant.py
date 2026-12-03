"""Fake Home Assistant with the Music Assistant integration, for
tests/test_hub_music_assistant*.py (docs/MUSIC_ASSISTANT.md rounds MA1 +
MA1b).

Rebuilt from a REAL capture of the owner's Home Assistant (2026-12-02,
Music Assistant 2.10.15; entity names anonymised except "Riko Show"):

  * POST /api/template answers text/plain. The plain
      {{ integration_entities('music_assistant') | list }}
    renders a PYTHON repr (single quotes, json.loads fails) that includes
    the integration's button.* entities; the hub's template
      {{ integration_entities('music_assistant')
         | select('match','media_player\\.') | list | tojson }}
    renders a JSON list of the media_player entities only.
  * An available MA player: state "idle" with group_members, volume_level,
    is_volume_muted, media_content_type, app_id "music_assistant", source
    "Music Assistant Queue", shuffle, repeat, entity_picture_local,
    mass_player_type "player", active_queue, device_class, icon,
    friendly_name (WITH a trailing space), supported_features.
  * An UNAVAILABLE MA player: state "unavailable" and ONLY device_class,
    icon, friendly_name, supported_features (no mass_player_type).
  * POST /api/services/music_assistant/play_media on an unavailable
    player answers 200 [] and plays nothing.
  * POST /api/services/music_assistant/search?return_response
    {config_entry_id, name, limit} → {"changed_states": [],
    "service_response": {"artists", "albums", "tracks", "playlists",
    "radio"}}; item URIs carry the provider INSTANCE id
    ("tidal--UJYC8JRi://track/102094077").
  * GET /api/config/config_entries/entry?domain=music_assistant →
    [{entry_id, domain, title, source, state: "loaded", ...}].

Round MA1d (REAL captures, 2026-12-03, same HA/MA):
  * POST /api/services/music_assistant/search?return_response
    {config_entry_id, name: 'Hide and Seek (G)I-DLE', media_type:
    ['track'], limit: 3} → tracks[0] = {media_type 'track', uri
    'tidal--UJYC8JRi://track/515418152', name 'HIDE AND SEEK', version '',
    artists [{name 'i-dle', uri 'tidal--UJYC8JRi://artist/10589753'}],
    album {name 'HIDE AND SEEK', uri 'tidal--UJYC8JRi://album/515418151'}};
    {name: 'hide and seek', artist: 'i-dle'} → the same top hit.
  * POST /api/services/music_assistant/get_library?return_response
    {config_entry_id, media_type: 'playlist', search: 'anime', limit: 5} →
    {items: [{media_type 'playlist', uri 'library://playlist/13', name
    'Anime', version '', image, favorite false, explicit null}], limit 5,
    offset 0, order_by 'name', media_type 'playlist'}.
  * media_player.riko_show supported_features 8320575 (SHUFFLE_SET +
    REPEAT_SET); its attributes carry `shuffle` and `repeat`, which
    media_player.shuffle_set {entity_id, shuffle} / repeat_set
    {entity_id, repeat} update.

Also from HA's REST docs: GET /api/config components, GET /api/states,
GET /api/states/<id> (404 unknown), POST /api/services/<d>/<s> →
[changed states]; media_player.media_pause / media_play /
media_next_track / media_previous_track / volume_set.

Round MA3 (REAL captures, 2026-12-03, same HA/MA):
  * get_library {config_entry_id, media_type: 'playlist', favorite: true,
    limit: 50} → 7 items, each {media_type 'playlist', uri
    'library://playlist/<n>', name, version '', image
    'https://resources.tidal.com/images/<a>/<b>/<c>/<d>/<e>/1080x1080.jpg',
    favorite true, explicit null}; `favourite_playlists(cdn)` rebuilds
    that list on a test CDN origin.
  * a PLAYING MA player carries entity_picture_local
    '/api/media_player_proxy/<eid>?token=…&cache=…' (relative, served by
    HA) and entity_picture 'http://<MA host>:8095/imageproxy/<hash>?…'
    (MA's own host — tests use 192.0.2.x / a loopback stand-in).
  * music_assistant.transfer_queue {entity_id: <target>, source_player:
    <source entity>} moves the queue (the fake copies the media attributes
    and starts the target, the source goes idle).

Knobs: `installed` (music_assistant in components), `template_ok`
(POST /api/template answers 400 when False — the attribute fallback),
`entries_ok` (the config-entries route answers 404 when False — the
config_entry_id() template fallback), `plays` (play_media actually starts
playback), `redirect_to` (every API call answers 302 to that URL — the hub
must not follow), `catalog` (media_id → what the player then reports),
`set_unavailable(eid)` (the real unavailable shape), `add_player(eid, name)`
(round MA4: the PC's companion player). `requests` records
EVERY request with its Authorization header, so tests can prove where a
token went.
"""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

FAKE_TOKEN = "fakehatoken" + "0123456789"   # never real
ENTRY_ID = "01JFAKEMAENTRY0000000000"
PROVIDER = "tidal--UJYC8JRi"                 # MA provider instance id

# the real search hit (MA 2.10.15)
TRACK_URI = f"{PROVIDER}://track/102094077"
# round MA1d real captures
IDLE_TRACK_URI = f"{PROVIDER}://track/515418152"
IDLE_ARTIST_URI = f"{PROVIDER}://artist/10589753"
IDLE_ALBUM_URI = f"{PROVIDER}://album/515418151"
ANIME_URI = "library://playlist/13"
ARTIST_URI = f"{PROVIDER}://artist/9589733"
ALBUM_URI = f"{PROVIDER}://album/194601863"


def _player(eid, name, state="idle", queue="up186e8443", **attrs):
    """The real attribute set of an AVAILABLE MA player."""
    return {"entity_id": eid, "state": state,
            "attributes": {"group_members": [], "volume_level": 0.2,
                           "is_volume_muted": False,
                           "media_content_type": "music",
                           "app_id": "music_assistant",
                           "source": "Music Assistant Queue",
                           "shuffle": False, "repeat": "off",
                           "entity_picture_local": None,
                           "mass_player_type": "player",
                           "active_queue": queue,
                           "device_class": "speaker", "icon": "mdi:speaker",
                           "friendly_name": name,
                           "supported_features": 8320575, **attrs},
            "last_changed": "2026-12-02T10:00:00+00:00",
            "last_updated": "2026-12-02T10:00:00+00:00"}


def _unavailable_attrs(name):
    """The real (and complete) attribute set of an UNAVAILABLE MA player."""
    return {"device_class": "speaker", "icon": "mdi:speaker",
            "friendly_name": name, "supported_features": 7795251}


def _artist(name, uri=ARTIST_URI):
    return {"media_type": "artist", "uri": uri, "name": name, "version": "",
            "image": None, "favorite": False, "explicit": None,
            "fanart_image": None}


def _album(name, uri=ALBUM_URI, version=""):
    return {"media_type": "album", "uri": uri, "name": name,
            "version": version,
            "image": "https://resources.tidal.com/images/fake/320x320.jpg"}


def real_search_response():
    return {
        "artists": [_artist("DJ Cutman")],
        "albums": [dict(_album("Chill Buster", version=""),
                        favorite=False, explicit=False,
                        discart_image=None)],
        "tracks": [{
            "media_type": "track", "uri": TRACK_URI,
            "name": 'Chill Buster [From "Deltarune"]',
            "version": "Lofi Hip Hop Mix",
            "image": "https://resources.tidal.com/images/fake/320x320.jpg",
            "favorite": False, "explicit": False,
            "artists": [_artist("DJ Cutman")],
            "album": _album("Chill Buster")}],
        "playlists": [], "radio": []}


def idle_track():
    """The real tracks[0] for 'Hide and Seek (G)I-DLE' (2026-12-03)."""
    return {"media_type": "track", "uri": IDLE_TRACK_URI,
            "name": "HIDE AND SEEK", "version": "",
            "image": "https://resources.tidal.com/images/fake/320x320.jpg",
            "favorite": False, "explicit": False,
            "artists": [_artist("i-dle", IDLE_ARTIST_URI)],
            "album": _album("HIDE AND SEEK", IDLE_ALBUM_URI)}


def cover_track(uri=f"{PROVIDER}://track/1234567", artist="Imogen Heap"):
    """A same-title track by someone else (what the TIDAL developer
    catalogue answered live)."""
    return {"media_type": "track", "uri": uri, "name": "Hide and Seek",
            "version": "", "image": None, "favorite": False,
            "explicit": False,
            "artists": [_artist(artist, f"{PROVIDER}://artist/1")],
            "album": _album("Speak for Yourself", f"{PROVIDER}://album/2")}


def idle_search_response():
    return {"artists": [_artist("i-dle", IDLE_ARTIST_URI)],
            "albums": [_album("HIDE AND SEEK", IDLE_ALBUM_URI)],
            "tracks": [idle_track(), cover_track()],
            "playlists": [], "radio": []}


def anime_playlist():
    """The real library item (get_library, 2026-12-03)."""
    return {"media_type": "playlist", "uri": ANIME_URI, "name": "Anime",
            "version": "",
            "image": "https://resources.tidal.com/images/fake/750x750.jpg",
            "favorite": False, "explicit": None}


FAVOURITE_NAMES = ("Anime", "Chill", "Focus", "Gym", "K-Pop", "Road Trip",
                   "Sleep")


def favourite_playlists(cdn: str = "https://resources.tidal.com") -> list:
    """The real favourites shape (7 items, 2026-12-03) with covers on
    `cdn` (a loopback stand-in for the TIDAL CDN in tests)."""
    out = []
    for i, name in enumerate(FAVOURITE_NAMES):
        n = 13 if name == "Anime" else 20 + i
        out.append({"media_type": "playlist",
                    "uri": f"library://playlist/{n}", "name": name,
                    "version": "",
                    "image": f"{cdn}/images/15f9bc95/d839/4598/9921/"
                             f"3f52424cdd{i:02d}/1080x1080.jpg",
                    "favorite": True, "explicit": None})
    return out


JPEG = b"\xff\xd8\xff\xe0" + b"fakejpeg" * 16


class FakeHAMusicAssistant:
    def __init__(self, token: str = FAKE_TOKEN):
        self.token = token
        self.installed = True
        self.template_ok = True
        self.entries_ok = True
        self.plays = True
        self.redirect_to = ""
        self.catalog = {
            "tidal://track/122190815": {"media_title": "Halo",
                                        "media_artist": "Beyoncé",
                                        "media_album_name": "I AM...SASHA FIERCE"},
            "tidal://album/77777": {"media_title": "Track One",
                                    "media_artist": "Some Band",
                                    "media_album_name": "Some Album"},
            TRACK_URI: {"media_title": 'Chill Buster [From "Deltarune"]',
                        "media_artist": "DJ Cutman",
                        "media_album_name": "Chill Buster"},
        }
        self.search_results = real_search_response()
        self.catalog.update({
            IDLE_TRACK_URI: {"media_title": "HIDE AND SEEK",
                             "media_artist": "i-dle",
                             "media_album_name": "HIDE AND SEEK"},
            f"{PROVIDER}://track/1234567": {"media_title": "Hide and Seek",
                                            "media_artist": "Imogen Heap",
                                            "media_album_name":
                                                "Speak for Yourself"},
            ANIME_URI: {"media_title": "Gurenge", "media_artist": "LiSA",
                        "media_album_name": "Gurenge"},
        })
        # round MA1d: the owner's MA library (get_library) + per-name
        # search answers (normalised name -> service_response); a name
        # not listed answers `search_results`
        self.library = {"playlist": [anime_playlist(),
                                     dict(anime_playlist(),
                                          uri="library://playlist/14",
                                          name="Anime Openings")]}
        self.search_by_name: dict = {}
        self.modes_ok = True     # shuffle_set/repeat_set take effect
        self.states = [
            _player("media_player.riko_show", "Riko Show",
                    queue="rikoshowqueue"),
            _player("media_player.streaming_stick_2", "Streaming Stick ",
                    "playing", media_title="Old Song",
                    media_artist="Old Artist"),
            {"entity_id": "media_player.tv", "state": "off",
             "attributes": {"friendly_name": "TV"}},
            {"entity_id": "button.riko_show_favourite_current_song",
             "state": "unknown",
             "attributes": {"friendly_name": "Riko Show Favourite current "
                                             "song"}},
            {"entity_id": "button.streaming_stick_favourite_current_song",
             "state": "unknown",
             "attributes": {"friendly_name": "Streaming Stick Favourite "
                                             "current song"}},
            {"entity_id": "light.kitchen", "state": "on",
             "attributes": {"friendly_name": "Kitchen"}},
        ]
        # integration_entities('music_assistant') — every domain, in the
        # order HA listed them; the attribute is NOT how HA knows (an
        # unavailable player still belongs to the integration)
        self.integration = [
            "button.streaming_stick_favourite_current_song",
            "media_player.streaming_stick_2",
            "button.riko_show_favourite_current_song",
            "media_player.riko_show"]
        self.art: dict = {}      # entity_id -> artwork bytes (MA3)
        self.tick = 0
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
        present = {r["entity_id"] for r in self.states}
        return [e for e in self.integration if e in present] \
            if self.installed else []

    def set_unavailable(self, eid):
        row = self.find(eid)
        row["state"] = "unavailable"
        row["attributes"] = _unavailable_attrs(
            row["attributes"].get("friendly_name") or eid)

    def remove_player(self, eid):
        self.states = [r for r in self.states if r["entity_id"] != eid]

    def add_player(self, eid, name, state="idle", **attrs):
        """Round MA4: one more AVAILABLE MA player (e.g. the PC's desktop
        companion, live shape: mass_player_type 'player', the same
        supported_features as Riko Show) — tests use a made-up name."""
        self.states.append(_player(eid, name, state, queue=eid.split(".")[-1],
                                   **attrs))
        self.integration.append(eid)


def _render_template(fake, tpl: str) -> str:
    """The two template shapes the capture pinned."""
    ids = fake.ma_ids()
    m = re.search(r"select\('match',\s*'([^']*)'\)", tpl)
    if m:
        pat = m.group(1).replace("\\\\", "\\")
        ids = [i for i in ids if re.match(pat, i)]
    if "tojson" in tpl:
        return json.dumps(ids)
    return repr(list(ids))           # what HA renders for a plain | list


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
        if path == "/api/config/config_entries/entry":
            if not f.entries_ok:
                return self._reply(404, {"message": "not found"})
            domain = (parse_qs(urlsplit(self.path).query).get("domain")
                      or [""])[0]
            rows = [{"entry_id": ENTRY_ID, "domain": "music_assistant",
                     "title": "Music Assistant", "source": "hassio",
                     "state": "loaded", "supports_options": True,
                     "disabled_by": None, "reason": None}] \
                if f.installed else []
            return self._reply(200, [r for r in rows
                                     if not domain or r["domain"] == domain])
        if path == "/api/states":
            return self._reply(200, f.states)
        if path.startswith("/api/media_player_proxy/"):
            # HA's own artwork proxy (entity_picture_local)
            eid = path[len("/api/media_player_proxy/"):]
            if f.find(eid) is None:
                return self._reply(404, {"message": "not found"})
            body = f.art.get(eid, JPEG)
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return None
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
                return self._reply(200, _render_template(f, tpl),
                                   "text/plain")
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
            key = re.sub(r"[^0-9a-z]+", "", str(data.get("name") or "")
                         .lower())
            resp = f.search_by_name.get(key, f.search_results)
            return self._reply(200, {"changed_states": [],
                                     "service_response": resp})
        if domain == "music_assistant" and service == "get_library":
            if not want_response:
                return self._reply(400, {"message": "Service call requires "
                                                    "responses but caller "
                                                    "did not ask"})
            mt = str(data.get("media_type") or "")
            want = str(data.get("search") or "").lower()
            limit = int(data.get("limit") or 25)
            items = [it for it in f.library.get(mt, [])
                     if (not want or want in it["name"].lower())
                     and (data.get("favorite") is not True
                          or it.get("favorite") is True)]
            items.sort(key=lambda it: it["name"].lower())
            return self._reply(200, {"changed_states": [],
                                     "service_response": {
                                         "items": items[:limit],
                                         "limit": limit, "offset": 0,
                                         "order_by": "name",
                                         "media_type": mt}})
        if want_response:
            return self._reply(400, {"message": "Service does not support "
                                                "responses"})
        row = f.find(str(data.get("entity_id") or ""))
        if row is None:
            return self._reply(400, {"message": "entity not found"})
        attrs = row["attributes"]
        if domain == "music_assistant" and service == "transfer_queue":
            src = f.find(str(data.get("source_player") or ""))
            if src is None or row["state"] == "unavailable":
                return self._reply(400, {"message": "invalid player"})
            for k in ("media_title", "media_artist", "media_album_name",
                      "entity_picture", "entity_picture_local", "shuffle",
                      "repeat"):
                if k in src["attributes"]:
                    attrs[k] = src["attributes"][k]
            if f.plays:
                row["state"] = "playing"
            src["state"] = "idle"
            return self._reply(200, [row, src])
        if domain == "music_assistant" and service == "play_media":
            if row["state"] == "unavailable":
                return self._reply(200, [])     # real: 200 [], plays nothing
            if f.plays:
                row["state"] = "playing"
                attrs.update(f.catalog.get(str(data.get("media_id")), {}))
                f.tick += 1     # real: a (re)started queue moves this
                attrs["media_position"] = 0
                attrs["media_position_updated_at"] = (
                    f"2026-12-03T10:00:{f.tick % 60:02d}+00:00")
            return self._reply(200, [row])
        if domain == "media_player":
            if service == "media_pause":
                row["state"] = "paused"
            elif service == "media_play":
                row["state"] = "playing"
            elif service == "media_play_pause":
                row["state"] = ("paused" if row["state"] == "playing"
                                else "playing")
            elif service in ("media_next_track", "media_previous_track"):
                attrs["media_title"] = ("Next Song" if service ==
                                        "media_next_track" else "Prev Song")
            elif service == "volume_set":
                attrs["volume_level"] = data.get("volume_level")
            elif service == "shuffle_set":
                if f.modes_ok:
                    attrs["shuffle"] = bool(data.get("shuffle"))
            elif service == "repeat_set":
                if str(data.get("repeat")) not in ("off", "all", "one"):
                    return self._reply(400, {"message": "invalid repeat"})
                if f.modes_ok:
                    attrs["repeat"] = data.get("repeat")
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


class FakeImageHost:
    """A loopback stand-in for an image host (the TIDAL CDN, MA's own
    imageproxy). `responses[path] = (status, content_type, body, headers)`;
    unknown paths answer a small JPEG. Every request is recorded with its
    Authorization header — a CDN must never see one."""

    def __init__(self):
        self.requests: list[dict] = []
        self.responses: dict = {}
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.requests.append({
                    "path": self.path,
                    "auth": self.headers.get("Authorization", ""),
                    "cookie": self.headers.get("Cookie", "")})
                status, ctype, body, extra = outer.responses.get(
                    urlsplit(self.path).path,
                    (200, "image/jpeg", JPEG, {}))
                self.send_response(status)
                if ctype:
                    self.send_header("Content-Type", ctype)
                for k, v in (extra or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        host, port = self.srv.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()
