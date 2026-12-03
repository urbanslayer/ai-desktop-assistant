"""Round DB1 hub (docs/DASHBOARD.md "Hub"): the dashboard info strip.

Headlines from RSS/Atom feeds through the fetch_page SSRF guard (fake HTTP
getter, fake DNS — no network), a failing feed keeping its last items,
DOCTYPE/ENTITY refusal, the size cap; lyrics from a fake lrclib (get →
search fallback, cache hit/miss TTLs, instrumental, on/off, User-Agent
only); the strip settings round-trip; the MA players route's new position
fields.
"""
import socket

import pytest
from fastapi.testclient import TestClient

from hub import dashboard_strip as strip
from hub.server import create_app
from hub.tools import web

H = {"Authorization": "Bearer hubkey"}

RSS = b"""<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel><title>Example News</title>
<item><title>First &lt;b&gt;bold&lt;/b&gt; story</title><link>https://example.com/1</link></item>
<item><title><![CDATA[Second <i>story</i> &amp; more]]></title></item>
<item><title>   </title></item>
<item><title>Third story</title></item>
</channel></rss>"""

ATOM = b"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title type="text">Example Atom</title>
<entry><title>Atom one</title></entry>
<entry><title type="html">Atom &lt;em&gt;two&lt;/em&gt;</title></entry>
</feed>"""

LAUGHS = b"""<?xml version="1.0"?>
<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;&lol;">]>
<rss version="2.0"><channel><title>&lol2;</title><item><title>&lol2;</title></item></channel></rss>"""


class FakeResp:
    def __init__(self, status=200, body=b"", headers=None, json_body=None):
        self.status_code = status
        self._body = body
        self.headers = headers or {}
        self._json = json_body
        self.closed = False

    def iter_content(self, n):
        for i in range(0, len(self._body), n):
            yield self._body[i:i + n]

    def json(self):
        return self._json

    def close(self):
        self.closed = True


class FakeWeb:
    """url -> FakeResp (or an exception); records every request."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []

    def __call__(self, url, **kw):
        self.calls.append((url, kw))
        r = self.routes.get(url)
        if r is None:
            return FakeResp(404)
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def public_dns(monkeypatch):
    """Fake DNS (no network): names resolve to a public address, except
    *.internal.example.com → a private one; literal IPs stay themselves."""
    real = socket.getaddrinfo

    def fake(host, port, *a, **k):
        try:
            import ipaddress
            ipaddress.ip_address(host)
            return real(host, port, *a, **k)
        except ValueError:
            pass
        if host.endswith("internal.example.com"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", port))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]
    monkeypatch.setattr(web.socket, "getaddrinfo", fake)


@pytest.fixture
def hub(tmp_path):
    app = create_app(tmp_path / "hub", api_key="hubkey")
    c = TestClient(app)
    yield app, c


# ── pure parsing ──────────────────────────────────────────────────────────
def test_parse_rss_and_atom_strip_html_and_cap():
    src, items = strip.parse_feed(RSS)
    assert src == "Example News"
    assert items == ["First bold story", "Second story & more", "Third story"]
    src, items = strip.parse_feed(ATOM)
    assert src == "Example Atom"
    assert items == ["Atom one", "Atom two"]
    long = b"<rss><channel><item><title>" + b"x" * 500 + b"</title></item></channel></rss>"
    assert len(strip.parse_feed(long)[1][0]) == strip.TITLE_MAX


def test_doctype_and_entities_are_refused():
    with pytest.raises(strip.FeedError, match="DOCTYPE"):
        strip.parse_feed(LAUGHS)
    with pytest.raises(strip.FeedError):
        strip.parse_feed(b'<?xml version="1.0"?><!ENTITY x "y"><rss/>')
    with pytest.raises(strip.FeedError, match="not an RSS"):
        strip.parse_feed(b"<html><body>nope</body></html>")
    with pytest.raises(strip.FeedError, match="not valid XML"):
        strip.parse_feed(b"<rss><channel>")


def test_parse_lrc():
    lines = strip.parse_lrc("[ar:Someone]\n[00:12.50] hello\n[00:05.1][01:00.00]chorus\n"
                            "no stamp\n[00:20.123]\n")
    assert lines == [{"t_ms": 5100, "line": "chorus"}, {"t_ms": 12500, "line": "hello"},
                     {"t_ms": 20123, "line": ""}, {"t_ms": 60000, "line": "chorus"}]


# ── headlines through the routes ──────────────────────────────────────────
def test_settings_round_trip_and_validation(hub):
    app, c = hub
    assert c.get("/api/dashboard/strip").status_code == 401
    r = c.get("/api/dashboard/strip", headers=H)
    assert r.json() == {"feeds": [], "per_feed": 5, "refresh_minutes": 15, "lyrics": True}
    r = c.put("/api/dashboard/strip", headers=H, json={
        "feeds": ["https://example.com/rss.xml", " ", "https://example.com/rss.xml",
                  "http://example.com/atom"],
        "per_feed": 3, "refresh_minutes": 30, "lyrics": False})
    assert r.status_code == 200
    want = {"feeds": ["https://example.com/rss.xml", "http://example.com/atom"],
            "per_feed": 3, "refresh_minutes": 30, "lyrics": False}
    assert r.json() == want
    assert c.get("/api/dashboard/strip", headers=H).json() == want
    # partial update keeps the rest
    assert c.put("/api/dashboard/strip", headers=H,
                 json={"lyrics": True}).json() == dict(want, lyrics=True)
    for bad in ({"feeds": ["ftp://example.com/x"]}, {"feeds": ["javascript:alert(1)"]},
                {"feeds": 5}, {"per_feed": 0}, {"per_feed": True},
                {"refresh_minutes": 2}, {"lyrics": "yes"}, {"bogus": 1},
                {"feeds": [f"https://example.com/{i}" for i in range(21)]}):
        r = c.put("/api/dashboard/strip", headers=H, json=bad)
        assert r.status_code == 400, bad
    assert c.get("/api/dashboard/strip", headers=H).json() == dict(want, lyrics=True)


def test_headlines_rss_atom_round_robin_and_cache(hub, public_dns):
    app, c = hub
    t = [1000.0]
    fake = FakeWeb({"https://example.com/rss.xml": FakeResp(body=RSS),
                    "https://example.com/atom": FakeResp(body=ATOM)})
    hl = app.state.strip_headlines
    hl._http_get, hl._clock = fake, (lambda: t[0])
    assert c.get("/api/dashboard/headlines", headers=H).json() == {
        "items": [], "updated": None, "configured": False, "refresh_s": 900}
    c.put("/api/dashboard/strip", headers=H, json={
        "feeds": ["https://example.com/rss.xml", "https://example.com/atom"], "per_feed": 2})
    body = c.get("/api/dashboard/headlines", headers=H).json()
    assert body["items"] == [
        {"source": "Example News", "title": "First bold story"},
        {"source": "Example Atom", "title": "Atom one"},
        {"source": "Example News", "title": "Second story & more"},
        {"source": "Example Atom", "title": "Atom two"}]
    assert body["configured"] is True and body["updated"].endswith("Z")
    # only a User-Agent/Accept header, no redirects followed by requests, 10 s
    url, kw = fake.calls[0]
    assert set(kw["headers"]) == {"User-Agent", "Accept"}
    assert kw["timeout"] == 10.0 and kw["allow_redirects"] is False
    n = len(fake.calls)
    t[0] += 60
    c.get("/api/dashboard/headlines", headers=H)
    assert len(fake.calls) == n            # cached inside refresh_minutes
    t[0] += 15 * 60
    c.get("/api/dashboard/headlines", headers=H)
    assert len(fake.calls) == n + 2        # refreshed


def test_bad_feed_keeps_last_items_and_logs_once(hub, public_dns, caplog):
    app, c = hub
    t = [1000.0]
    fake = FakeWeb({"https://example.com/rss.xml": FakeResp(body=RSS)})
    hl = app.state.strip_headlines
    hl._http_get, hl._clock = fake, (lambda: t[0])
    c.put("/api/dashboard/strip", headers=H, json={"feeds": ["https://example.com/rss.xml"]})
    first = c.get("/api/dashboard/headlines", headers=H).json()["items"]
    assert len(first) == 3
    for broken in (FakeResp(500), FakeResp(body=b"<rss><chan"), FakeResp(body=LAUGHS)):
        fake.routes["https://example.com/rss.xml"] = broken
        caplog.clear()
        for _ in range(2):
            t[0] += 16 * 60
            assert c.get("/api/dashboard/headlines", headers=H).json()["items"] == first
        logged = [r for r in caplog.records if "feed example.com failed" in r.getMessage()]
        assert len(logged) == 1, [r.getMessage() for r in caplog.records]


def test_feed_size_cap(hub, public_dns):
    app, c = hub
    big = b"<rss><channel>" + b"<item><title>x</title></item>" * 40000 + b"</channel></rss>"
    assert len(big) > strip.FEED_MAX_BYTES
    fake = FakeWeb({"https://example.com/big": FakeResp(body=big)})
    with pytest.raises(strip.FeedError, match="1 MB"):
        strip.guarded_get("https://example.com/big", False, fake)
    fake.routes["https://example.com/big"] = FakeResp(
        body=b"", headers={"content-length": str(5 * 1024 * 1024)})
    with pytest.raises(strip.FeedError, match="1 MB"):
        strip.guarded_get("https://example.com/big", False, fake)


def test_ssrf_guard_on_feed_and_redirect(hub, public_dns):
    app, c = hub
    fake = FakeWeb({
        "https://example.com/hop": FakeResp(302, headers={"location": "http://127.0.0.1:8002/api/state"}),
        "https://example.com/hop2": FakeResp(302, headers={"location": "https://internal.example.com/x"}),
    })
    for url in ("http://127.0.0.1:8002/api/settings", "http://10.1.2.3/rss",
                "https://internal.example.com/rss", "https://example.com/hop",
                "https://example.com/hop2"):
        with pytest.raises(web._BadUrl):
            strip.guarded_get(url, False, fake)
    # no request ever left for a private address
    assert all("127.0.0.1" not in u and "internal" not in u and "10.1.2.3" not in u
               for u, _ in fake.calls)
    # through the route: a private feed yields no items and never a request
    hl = app.state.strip_headlines
    hl._http_get = fake
    c.put("/api/dashboard/strip", headers=H, json={"feeds": ["http://127.0.0.1:8002/api/settings"]})
    body = c.get("/api/dashboard/headlines", headers=H).json()
    assert body["items"] == [] and body["configured"] is True
    assert not any("127.0.0.1" in u for u, _ in fake.calls)


# ── lyrics ────────────────────────────────────────────────────────────────
SYNCED = "[00:01.00] one\n[00:03.50] two\n[00:07.00] three"


class FakeLrclib:
    def __init__(self):
        self.get = {}          # (track, artist) -> record | None
        self.search = {}       # (track, artist) -> list
        self.calls = []
        self.fail = False

    def __call__(self, url, params=None, timeout=None, headers=None, **kw):
        self.calls.append({"url": url, "params": dict(params or {}),
                           "headers": dict(headers or {}), "timeout": timeout})
        if self.fail:
            raise strip.requests.ConnectionError("down")
        key = (params.get("track_name"), params.get("artist_name"))
        if url.endswith("/api/get"):
            rec = self.get.get(key)
            return FakeResp(404, json_body={"code": 404}) if rec is None else FakeResp(json_body=rec)
        if url.endswith("/api/search"):
            return FakeResp(json_body=self.search.get(key, []))
        return FakeResp(404)


@pytest.fixture
def lrc(hub):
    app, c = hub
    fake = FakeLrclib()
    t = [10_000.0]
    ly = app.state.strip_lyrics
    ly._http_get, ly._clock = fake, (lambda: t[0])
    return app, c, fake, t


def q(c, **p):
    return c.get("/api/dashboard/lyrics", headers=H, params=p).json()


def test_lyrics_get_hit_and_cache(lrc):
    app, c, fake, t = lrc
    fake.get[("FUBUKI", "Shiena Nishizawa")] = {
        "id": 1, "trackName": "FUBUKI", "artistName": "Shiena Nishizawa",
        "duration": 254, "instrumental": False, "plainLyrics": "one\ntwo",
        "syncedLyrics": SYNCED}
    body = q(c, title="FUBUKI", artist="Shiena Nishizawa", album="FUBUKI", duration=253.6)
    assert body["found"] is True and body["instrumental"] is False
    assert body["source"] == "lrclib" and body["cached"] is False
    assert body["synced"] == [{"t_ms": 1000, "line": "one"}, {"t_ms": 3500, "line": "two"},
                              {"t_ms": 7000, "line": "three"}]
    call = fake.calls[0]
    assert call["url"] == "https://lrclib.net/api/get"
    assert call["params"] == {"track_name": "FUBUKI", "artist_name": "Shiena Nishizawa",
                              "album_name": "FUBUKI", "duration": 254}
    # ONLY a descriptive User-Agent — no hub key, no token
    assert list(call["headers"]) == ["User-Agent"]
    assert "riko" in call["headers"]["User-Agent"].lower()
    # cache hit by normalised track (case/space), no new request
    n = len(fake.calls)
    again = q(c, title=" fubuki ", artist="shiena  nishizawa")
    assert again["found"] is True and again["cached"] is True and len(fake.calls) == n
    # still a hit after 29 days, refetched after 30
    t[0] += 29 * 86400
    assert q(c, title="FUBUKI", artist="Shiena Nishizawa")["cached"] is True
    t[0] += 2 * 86400
    assert q(c, title="FUBUKI", artist="Shiena Nishizawa")["cached"] is False
    assert len(fake.calls) == n + 1


def test_lyrics_search_fallback_and_miss_ttl(lrc):
    app, c, fake, t = lrc
    fake.search[("One Last Kiss", "Hikaru Utada")] = [
        {"id": 5, "duration": 400, "syncedLyrics": "[00:00.50] far"},
        {"id": 6, "duration": 252, "syncedLyrics": "[00:02.00] near"},
        {"id": 7, "duration": 252, "syncedLyrics": None, "plainLyrics": "plain"}]
    body = q(c, title="One Last Kiss", artist="Hikaru Utada", duration=252)
    assert body["found"] is True and body["synced"] == [{"t_ms": 2000, "line": "near"}]
    assert [x["url"].rsplit("/", 1)[1] for x in fake.calls] == ["get", "search"]
    # a miss is cached for a day
    n = len(fake.calls)
    miss = q(c, title="Nothing", artist="Nobody")
    assert miss["found"] is False and miss["instrumental"] is False
    assert len(fake.calls) == n + 2
    assert q(c, title="Nothing", artist="Nobody")["cached"] is True
    assert len(fake.calls) == n + 2
    t[0] += 86400 + 1
    assert q(c, title="Nothing", artist="Nobody")["cached"] is False
    assert len(fake.calls) == n + 4


def test_lyrics_instrumental_disabled_and_outage(lrc):
    app, c, fake, t = lrc
    fake.get[("Lion", "May'n")] = {"instrumental": True, "syncedLyrics": None}
    body = q(c, title="Lion", artist="May'n")
    assert body["instrumental"] is True and body["found"] is False and body["synced"] == []
    # outage: no cache entry, an error note, asks again next time
    fake.fail = True
    out = q(c, title="Other", artist="Someone")
    assert out["found"] is False and "error" in out
    fake.fail = False
    q(c, title="Other", artist="Someone")
    assert sum(1 for x in fake.calls if x["params"].get("track_name") == "Other") >= 2
    # lyrics off: no request at all
    c.put("/api/dashboard/strip", headers=H, json={"lyrics": False})
    n = len(fake.calls)
    off = q(c, title="Lion", artist="May'n")
    assert off["found"] is False and off.get("disabled") is True and len(fake.calls) == n
    # blank title: nothing to look up
    c.put("/api/dashboard/strip", headers=H, json={"lyrics": True})
    assert q(c, title="")["found"] is False and len(fake.calls) == n


def test_lyrics_cache_is_bounded(lrc, monkeypatch):
    app, c, fake, t = lrc
    monkeypatch.setattr(strip, "LYRICS_CACHE_MAX", 3)
    for i in range(5):
        q(c, title=f"T{i}", artist="A")
    st = app.state.strip_lyrics._store
    keys = st.get_json(strip.LYRICS_INDEX_KEY, [])
    assert len(keys) == 3
    assert st.get_json(strip.LYRICS_CACHE_PREFIX + strip.track_key("T0", "A"), None) is None
    assert st.get_json(strip.LYRICS_CACHE_PREFIX + strip.track_key("T4", "A"), None) is not None


# ── MA players route: position fields ─────────────────────────────────────
def test_players_route_carries_position_fields():
    from hub import music_assistant_panel as pan
    p = pan.MaPanel(None)
    row = {"entity_id": "media_player.tv", "state": "playing",
           "attributes": {"friendly_name": "TV", "mass_player_type": "player",
                          "media_title": "Lion", "media_position": 61.5,
                          "media_position_updated_at": "2026-12-03T10:00:00.000000+00:00",
                          "media_duration": 280}}
    out = p.player_public(row)
    assert out["position_s"] == 61.5 and out["duration_s"] == 280.0
    assert out["position_updated_at"] == "2026-12-03T10:00:00.000000+00:00"
    row["attributes"].update(media_position="junk", media_duration=None,
                             media_position_updated_at=5)
    out = p.player_public(row)
    assert out["position_s"] is None and out["duration_s"] is None
    assert out["position_updated_at"] is None


def test_strip_routes_need_the_hub_key(hub):
    app, c = hub
    for path in ("/api/dashboard/strip", "/api/dashboard/headlines", "/api/dashboard/lyrics"):
        assert c.get(path).status_code == 401, path
    assert c.put("/api/dashboard/strip", json={}).status_code == 401
