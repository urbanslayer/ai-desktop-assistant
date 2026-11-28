"""TIDAL Hi-Fi as the PC's TIDAL player (docs/ANDROID.md round T3).

The owner runs TIDAL Hi-Fi (Mastermindzh/tidal-hifi, an Electron wrapper of
the TIDAL web player; AUR `tidal-hifi-bin` 9.0.1, launcher
`tidal-hifi.desktop`). With its local API on (`api: true` in
`~/.config/tidal-hifi/config.json`, default 127.0.0.1:47836) the app answers,
per its swagger at tag 9.0.1 (`src/features/api/swagger.json`):

  GET  /health                       200 JSON {status, timestamp, uptime,
                                       version, service: "tidal-hifi-api"}
  POST /player/play/{type}/{id}      type in track|album|playlist (numeric
                                       ids, playlist UUIDs); 200 text/plain
                                       "OK", 400 text/plain "Invalid media
                                       type, expected one of: track, album,
                                       playlist"
  GET  /current                      200 JSON — the whole mediaInfo object
                                       (title, artists, artist, album,
                                       status, duration, durationInSeconds,
                                       playingFrom, volume, player{…}, …)
  PUT  /player/volume?volume=0..1    200 text/plain "OK" (no GET volume:
                                       /current carries the live level)

Endpoint discovery: the app's OWN config decides host/port (the user changed
them in its settings if they differ); a `desktop.tidal_hifi` section in
character_config.yaml may override them (example values in the shipped file).
Riko reads that config, never writes it.

Launching: only through the repo's safe .desktop launcher
(riko.desktop_sense.apps.open_app — installed desktop ids / sanitized Exec,
never a model-written shell string, never a compositor). If /health does not
answer we launch the desktop entry ONCE and wait up to 15 s for it.

The client tool this module registers (`tidal_play_local`, docs/API.md
"Client tool contract") plays a resolved id, then VERIFIES the effect: ~2 s
after the POST it reads /current and only says "Playing …" when the app
reports status playing (and the title when the hub sent one). Tool results
carry the link in `link` and never inside `line` (spoken text rule).

Ducking (her voice under the music): TIDAL Hi-Fi exports
org.mpris.MediaPlayer2.tidal-hifi, and in its 9.0.1 source the MPRIS Volume
is READ-WRITE and forwarded to the web player (MprisService handles the
`volume` event → globalEvents.volume; updateMetadata mirrors the web volume
back every poll). So the existing MprisDuck ducks it like any local ACTIVE
player once `tidal-hifi` is in its player list (riko/music/spotifyd.py).
`TidalHifiDuck` here is the API fallback (PUT /player/volume, restoring the
exact prior level from /current) for setups whose MPRIS Volume turns out
read-only or absent — desktop.py wires ONE of the two, never both (a double
duck on one player races its own restore).

Test seams: `opener` (HTTP: method, url -> (status, content_type, body)),
`launcher`/`index`/`runner` (launch recording — nothing is ever launched),
`sleeper` (the verify wait), config path via $RIKO_TIDALHIFI_CONFIG. Tests
run against tests/fake_tidalhifi.py on a scratch port — never the app,
never the owner's live 47836, never a GUI (docs/ANDROID.md T3 rule).
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 47836
DESKTOP_ID = "tidal-hifi"
PLAYBACK_KINDS = ("track", "album", "playlist")   # the exact POST enum (9.0.1)
ARTIST_KIND = "artist"                            # accepted by the contract,
#     refused plainly by the client: TIDAL Hi-Fi has no play-an-artist route.

HTTP_TIMEOUT_S = 3.0
HEALTH_TIMEOUT_S = 1.5
HEALTH_WAIT_S = 15.0        # owner ask: launch, then wait up to ~15 s
HEALTH_POLL_S = 0.5
VERIFY_DELAY_S = 2.0        # owner ask: verify via /current after ~2 s

_ARTIST_LINE = ("TIDAL Hi-Fi can't play an artist directly — offer the "
                "owner the artist link instead (do not read it aloud).")


class TidalHiFiError(Exception):
    """A plain, speakable failure (bad id, unreachable app, launch failed)."""


# ── config discovery ────────────────────────────────────────────────────────

def app_config_path() -> Path:
    """The app's own config file. Same $XDG_CONFIG_HOME resolution the app
    uses (its default IS $XDG_CONFIG_HOME/tidal-hifi/config.json, so tests —
    whose XDG dir is a throwaway — can never read the owner's file);
    $RIKO_TIDALHIFI_CONFIG overrides it outright (test seam)."""
    v = str(os.environ.get("RIKO_TIDALHIFI_CONFIG") or "").strip()
    if v:
        return Path(v).expanduser()
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "tidal-hifi" / "config.json"


def read_app_config(path=None) -> dict:
    """Parse the app's config (read-only, always). Missing/garbage answer
    {} — the defaults below then apply. Only the keys that matter to us are
    kept: api (bool), mpris (bool), host/port from apiSettings."""
    p = Path(path) if path is not None else app_config_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    settings = raw.get("apiSettings")
    settings = settings if isinstance(settings, dict) else {}
    def _clean(value, fallback):
        v = str(value or "").strip()
        return v or fallback
    out = {"api": bool(raw.get("api")), "mpris": bool(raw.get("mpris")),
           "host": _clean(settings.get("hostname"), DEFAULT_HOST),
           "port": _clean(settings.get("port"), DEFAULT_PORT)}
    return out


def resolve_endpoint(yaml_cfg: dict | None = None,
                     app_cfg: dict | None = None) -> tuple[str, int]:
    """(host, port): a desktop.tidal_hifi override wins over the app's own
    apiSettings, which wins over the built-in 127.0.0.1:47836. A
    non-numeric port falls back instead of crashing the whole desktop."""
    yaml_cfg = yaml_cfg or {}
    app_cfg = app_cfg or {}
    host = str(yaml_cfg.get("host") or "").strip() \
        or str(app_cfg.get("host") or "").strip() or DEFAULT_HOST
    for source in (yaml_cfg.get("port"), app_cfg.get("port"), DEFAULT_PORT):
        try:
            port = int(str(source).strip())
            if 0 < port < 65536:
                return host, port
        except (TypeError, ValueError):
            continue
    return host, DEFAULT_PORT


# ── the client wrapper ──────────────────────────────────────────────────────

class TidalHiFi:
    """Talks to one TIDAL Hi-Fi instance over its loopback API. Every
    network path returns None/{ok: False} instead of raising; only
    play_by_id/executor-level problems raise TidalHiFiError."""

    def __init__(self, cfg: dict | None = None, *, opener=None, index=None,
                 runner=None, launcher=None, sleeper=None, log=print):
        cfg = cfg if isinstance(cfg, dict) else {}
        self.cfg = cfg
        self.log = log
        app_cfg = read_app_config()
        self.api_enabled = bool(app_cfg.get("api"))
        self.mpris_enabled = bool(app_cfg.get("mpris"))
        self.host, self.port = resolve_endpoint(cfg, app_cfg)
        self._opener = opener            # tests: fn(method, url) -> resp
        self._index = index              # tests: fake AppIndex
        self._runner = runner            # tests: records the launch argv
        self._launcher = launcher        # tests: full launch replacement
        self._sleeper = sleeper or time.sleep
        self._last_launch = 0.0

    # ── presence ──────────────────────────────────────────────────────────
    def desktop_entry(self):
        """The resolved installed .desktop entry for tidal-hifi, or None.
        (open_app's index is the single source for 'installed' — the same
        XDG dirs the app menu shows.)"""
        from riko.desktop_sense import apps
        index = self._index if self._index is not None else apps.AppIndex()
        try:
            return index.resolve(DESKTOP_ID)
        except Exception:
            return None

    def installed(self) -> bool:
        return self.desktop_entry() is not None

    # ── HTTP ──────────────────────────────────────────────────────────────
    def _url(self, path, query=None):
        url = f"http://{self.host}:{self.port}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        return url

    def _request(self, method, path, query=None, timeout=HTTP_TIMEOUT_S):
        """(status, content_type, body_text) or None when unreachable.
        A 4xx/5xx IS an answer (the caller maps it); only transport
        failures are None. The exact URL is what the opener sees — the
        exact-argv rule applies to the wire too."""
        url = self._url(path, query)
        if self._opener is not None:
            return self._opener(method, url)
        req = urllib.request.Request(url, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return (resp.status, resp.headers.get("content-type") or "",
                        resp.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:      # 400/404/…: an answer
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:
                body = ""
            return (e.code, e.headers.get("content-type") or "", body)
        except Exception:
            return None

    # ── health / launch ───────────────────────────────────────────────────
    def health(self) -> dict | None:
        out = self._request("GET", "/health", timeout=HEALTH_TIMEOUT_S)
        if not out or out[0] != 200:
            return None
        try:
            data = json.loads(out[2])
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def wait_for_health(self, timeout=HEALTH_WAIT_S) -> bool:
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            if self.health() is not None:
                return True
            self._sleeper(HEALTH_POLL_S)
        return self.health() is not None

    def launch(self, timeout=HEALTH_WAIT_S) -> dict:
        """Start the installed TIDAL Hi-Fi through the safe .desktop
        launcher (gtk-launch/gio when present, else the sanitized Exec
        argv — never a shell string). Then wait up to `timeout` s for
        /health."""
        if self._launcher is not None:
            launched = self._launcher()
        else:
            from riko.desktop_sense import apps
            launched = apps.open_app(DESKTOP_ID, index=self._index,
                                     runner=self._runner)
        ok = self.wait_for_health(timeout)
        return {"ok": ok, "launched": launched,
                "error": "" if ok else
                "TIDAL Hi-Fi was launched but its local API never answered"}

    def ensure_running(self) -> bool:
        """True when /health answers (launching the app once if needed)."""
        if self.health() is not None:
            return True
        if not self.installed():
            return False
        return bool(self.launch().get("ok"))

    # ── playback ──────────────────────────────────────────────────────────
    def play_by_id(self, kind: str, item_id: str) -> dict:
        """POST /player/play/<kind>/<id>. 200 -> {ok: True}; the app's own
        400 text ('Invalid media type, expected one of: …') is surfaced
        verbatim — it is the authority on its own enum."""
        kind = str(kind or "").strip().lower()
        item_id = str(item_id or "").strip()
        if not item_id:
            raise TidalHiFiError("TIDAL Hi-Fi needs an id to play")
        out = self._request("POST", f"/player/play/{kind}/{item_id}")
        if out is None:
            return {"ok": False, "error": "TIDAL Hi-Fi is not reachable"}
        status, _, body = out
        if status == 200:
            return {"ok": True, "error": ""}
        return {"ok": False,
                "error": (body or f"TIDAL Hi-Fi answered HTTP {status}").strip()[:200]}

    def current(self) -> dict | None:
        out = self._request("GET", "/current")
        if not out or out[0] != 200:
            return None
        try:
            data = json.loads(out[2])
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def verify_playing(self, title: str = "") -> dict:
        """What /current says right now: {playing, title, artists}. The
        tool calls this VERIFY_DELAY_S after a successful play — a claim
        of 'playing' must come from the app, not from the POST's 200."""
        info = self.current() or {}
        status = str(info.get("status") or "").strip().lower()
        have = str(info.get("title") or "").strip().lower()
        want = str(title or "").strip().lower()
        title_ok = (not want) or (want in have) or (have in want and bool(have))
        return {"playing": status == "playing" and title_ok,
                "title": str(info.get("title") or ""),
                "artists": str(info.get("artists") or info.get("artist") or "")}

    # ── volume ────────────────────────────────────────────────────────────
    def volume(self) -> float | None:
        """The app's live player level (0.0..1.0) — /current spreads the
        whole mediaInfo object, and mediaInfo.volume is its only public
        volume read (the API has no GET for it)."""
        info = self.current() or {}
        raw = info.get("volume")
        if raw is None:
            return None
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return None
        return min(1.0, max(0.0, v))

    def set_volume(self, level: float) -> bool:
        """PUT /player/volume?volume=LEVEL — the exact string matters: the
        app parses it as a float, so we send a plain %g (the same form the
        swagger's multipleOf-0.01 describes)."""
        try:
            v = min(1.0, max(0.0, float(level)))
        except (TypeError, ValueError):
            return False
        out = self._request("PUT", "/player/volume", {"volume": f"{v:g}"})
        return bool(out) and out[0] == 200

    def current_level(self) -> float | None:
        return self.volume()


# ── ducking fallback (API path) ─────────────────────────────────────────────

class TidalHifiDuck:
    """Duck via PUT /player/volume when MPRIS Volume is read-only/absent
    (see module docstring for when this is wired). Same contract as
    MprisDuck: only a LOCALLY PLAYING app is touched, the pre-duck level is
    captured once per speech run and restored EXACTLY, nothing ever raises.
    With no volume to read (no /current, app idle) it is a no-op — Riko
    never guesses a level."""

    def __init__(self, api: TidalHiFi, fraction: float = 0.15):
        self.api = api
        try:
            self.fraction = min(1.0, max(0.0, float(fraction)))
        except (TypeError, ValueError):
            self.fraction = 0.15
        self._saved: float | None = None

    def _playing(self) -> bool:
        info = self.api.current() or {}
        return str(info.get("status") or "").strip().lower() == "playing"

    def duck(self) -> None:
        if self._saved is not None:          # already ducked this run
            return
        try:
            if not self._playing():
                return                        # local + active only
            level = self.api.volume()
            if level is None:
                return                        # no level to give back
            if self.api.set_volume(level * self.fraction):
                self._saved = level           # restore target, exact
        except Exception:
            self._saved = None

    def restore(self) -> None:
        level, self._saved = self._saved, None
        if level is None:
            return
        try:
            self.api.set_volume(level)        # the exact captured level
        except Exception:
            pass

    def restore_now(self) -> None:
        self.restore()

    def on_speak(self, speaking: bool) -> None:
        (self.duck if speaking else self.restore)()


class DuckChain:
    """Run several independent ducks as one (e.g. MPRIS for the other
    players + the TIDAL API duck when the app's MPRIS is off). Every duck
    is called; restore runs in REVERSE order so each player's own captured
    level stays the one that player last saw. One player must never have
    two duck owners — the chain composes ducks of DIFFERENT players."""

    def __init__(self, *ducks):
        self.ducks = [d for d in ducks if d is not None]

    def on_speak(self, speaking: bool) -> None:
        chain = self.ducks if speaking else list(reversed(self.ducks))
        for duck in chain:
            try:
                duck.on_speak(speaking)
            except Exception:  # noqa: BLE001 — one duck must not kill the rest
                pass

    def restore_now(self) -> None:
        for duck in reversed(self.ducks):
            try:
                duck.restore_now()
            except Exception:  # noqa: BLE001 — shutdown path, never raise
                pass


# ── the client tool (docs/API.md: `tidal_play_local`) ───────────────────────

# The hub hands over what its resolver found (docs/API.md contract): exactly
# one playable id. The TIDAL web path is /browse/… for artists (the resolver
# emits it there); /style/ pages are not browsable by id in the app.
_URL_ID = re.compile(r"tidal\.com/(?:browse/)?(track|album|playlist)/([\w-]+)")

TIDAL_PLAY_LOCAL_SCHEMA = {
    # client catalogue shape (riko/commands is the reference): the hub
    # sends exactly these five string fields (docs/API.md contract)
    "name": "tidal_play_local", "risk": "act",
    "permission_default": "always",   # starting music she was asked for
    #     is no surprise; an owner-set permission still wins
    "description":
        "Play a resolved TIDAL item on THIS PC's TIDAL Hi-Fi app (starts "
        "the app if it is closed). kind is track|album|playlist with its "
        "id; an artist has no playable id and is refused with its link. "
        "Trust only the returned line — it comes from the app itself.",
    "parameters": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "kind": {"type": "string",
                     "enum": ["track", "album", "playlist", "artist"]},
            "id": {"type": "string",
                   "description": "TIDAL id (digits or playlist UUID)"},
            "url": {"type": "string",
                    "description": "https://tidal.com/<kind>/<id> "
                                   "sharing link"},
            "title": {"type": "string"},
            "artist": {"type": "string",
                       "description": "artist names, comma separated "
                                      "(may be empty)"}}},
}


def make_tidal_play_local(api: TidalHiFi):
    """The `tidal_play_local` executor. Every return is {line, link}:
    spoken text never carries a URL (the link travels in its own field,
    like web_open), the 'Playing' claim comes from /current AFTER the
    play, and a closed app is launched through the safe .desktop path."""

    def executor(args: dict) -> dict:
        args = args if isinstance(args, dict) else {}
        kind = str(args.get("kind") or "").strip().lower()
        url = str(args.get("url") or "").strip()
        title = str(args.get("title") or "").strip()
        link = url
        if url and not link.startswith("http"):
            link = "https://" + url
        if kind == ARTIST_KIND:
            # plain refusal (owner ask) — the link is carried, not read
            return {"line": _ARTIST_LINE, "link": link}
        item_id = str(args.get("id") or "").strip()
        if not item_id and url:
            hit = _URL_ID.search(url)
            if hit:
                kind = kind if kind in PLAYBACK_KINDS else hit.group(1)
                item_id = hit.group(2)
        if not item_id:
            return {"line": "I don't have a playable TIDAL id for that",
                    "link": link}
        # kind is NOT pre-gated here: the app's own 400 text ("Invalid media
        # type, expected one of: …") is the authority on its enum
        if api.health() is None:
            if not api.installed():
                return {"line": "TIDAL isn't set up on this PC", "link": ""}
            out = api.launch()
            if not out.get("ok"):
                return {"line": out.get("error") or
                        "TIDAL Hi-Fi didn't come up", "link": ""}
        played = api.play_by_id(kind, item_id)
        if not played.get("ok"):
            # the app's own 400 text is the authority; it stays plain
            return {"line": played.get("error") or "TIDAL didn't take that",
                    "link": link}
        api._sleeper(VERIFY_DELAY_S)
        now = api.verify_playing(title)
        if now.get("playing"):
            spoken = title or now.get("title") or "that"
            artists = str(now.get("artists") or "").strip() \
                or str(args.get("artist") or "").strip()
            line = f"Playing {spoken} — {artists}" if artists \
                else f"Playing {spoken}"
        else:
            line = "I sent it to TIDAL, but it didn't report playing"
        return {"line": line, "link": link}

    return executor


class TidalLocalPack:
    """The desktop-side TIDAL player: the API wrapper, the client-tool
    registration entry, and the duck fallback. One object so desktop.py
    wires the tool and the duck from the SAME api instance."""

    def __init__(self, api: TidalHiFi, app_cfg: dict):
        self.api = api
        self.app_cfg = app_cfg
        self.executor = make_tidal_play_local(api)
        self.duck = TidalHifiDuck(api, fraction=0.15)


def build_pack(cfg: dict, log=print) -> TidalLocalPack | None:
    """Construct the pack (nothing launched, nothing registered). Returns
    None only when TIDAL Hi-Fi is NOT installed or the section is disabled
    — an installed app with its local API off still registers so the tool
    result can tell the owner what to enable."""
    cfg = cfg if isinstance(cfg, dict) else {}
    section = ((cfg.get("desktop") or {}).get("tidal_hifi")) or {}
    if section.get("enabled") is False:
        return None
    api = TidalHiFi(section, log=log)
    if not api.installed():
        return None
    return TidalLocalPack(api, read_app_config())


def install(pack: TidalLocalPack | None, runtime=None, sense=None,
            bridge=None, log=print) -> bool:
    """Offer `tidal_play_local` on the client tool channel: a provider in
    client_tools' always-lane (docs/READ_ALOUD.md pattern — NOT behind the
    awareness gate: TIDAL is no more private than opening a window). The
    catalogue entry carries permission_default 'always' (docs/API.md)."""
    if pack is None:
        return False
    if runtime is None:
        log("tidal_play_local: no client runtime — not registered")
        return False
    if not pack.app_cfg.get("api"):
        log("TIDAL Hi-Fi's local API is off — enable API in its settings; "
            "tidal_play_local stays registered to say exactly that")
    from riko import client_tools

    def provider(sense=None):
        return ([dict(TIDAL_PLAY_LOCAL_SCHEMA)],
                {"tidal_play_local": pack.executor})

    client_tools.register_extra(provider, always=True)
    runtime.set_tools(client_tools.desktop_tools(sense),
                      client_tools.make_executors(
                          bridge, sense,
                          getattr(runtime, "awareness_toggle", None)))
    log("tidal_play_local → TIDAL Hi-Fi "
        f"{pack.api.host}:{pack.api.port} "
        f"(api={'on' if pack.app_cfg.get('api') else 'off'}, "
        f"mpris={'on' if pack.app_cfg.get('mpris') else 'off'})")
    return True
