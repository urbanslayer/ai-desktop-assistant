"""The Riko hub server: personas, chat memory, settings and the web config page.

Two ways to run it, same code path:
  * local mode — `from hub.server import create_app` and mount in-process
  * standalone — `cd hub && python server.py` (what the Docker image does)

API contract: docs/DESIGN.md at the repo root; full reference in docs/API.md.
"""
import asyncio
import hmac
import hashlib
import json
import logging
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:  # `python server.py` inside hub/ must find its siblings
    sys.path.insert(0, str(_HERE))

import threading

from fastapi import (BackgroundTasks, FastAPI, File, Form, Query, Request,  # noqa: E402
                     UploadFile)
from fastapi.concurrency import run_in_threadpool  # noqa: E402
from fastapi.responses import (FileResponse, JSONResponse, Response,  # noqa: E402
                               StreamingResponse)

try:  # package import (repo root: `from hub.server import create_app`)
    from . import animations as _animations
    from . import body as _body
    from . import brain as _brain
    from . import clients as _clients
    from . import attachments as _att
    from . import cutoff as _cutoff
    from . import doc_extract as _doc
    from . import conversations as _conv
    from . import model_caps as _model_caps
    from . import dashboard as _dashboard
    from . import dashboard_strip as _strip
    from . import music_assistant as _music_assistant
    from . import music_assistant_panel as _ma_panel
    from . import emotion as _emotion
    from . import ha_meta as _ha_meta
    from . import homelab as _homelab
    from . import forge as _forge          # TF2 (docs/TOOL_FORGE.md)
    from . import intents as _intents
    from . import memory as _memory
    from . import motion_client as _motion
    from . import recall as _recall
    from . import runaway as _runaway
    from .embed import EmbedderHolder, pack_vec as _pack_vec
    from .memory_worker import MemoryWorker
    from . import reading as _reading
    from . import speech as _speech
    from . import touch as _touch
    from . import voice as _voice
    from . import voice_stream as _vstream
    from .clients import ClientHub
    from .events import EventBus
    from .mcpmanager import (MCPManager, public_servers as public_mcp_servers,
                             sdk_available as mcp_available,
                             validate_servers as validate_mcp_servers)
    from .toolloop import run_turn
    from . import tool_gate as _tool_gate
    from . import spotify as _spotify
    from . import tidal as _tidal
    from .tools import weather as _weather
    from .tools.memory_tools import build_memory_specs
    from .tools.registry import (build_hub_specs, client_tools_prompt,
                                 hub_tool_info, music_default_prompt,
                                 openai_tools, permission_for,
                                 time_prompt, tools_prompt)
    from .tools.spotify_tools import build_spotify_specs
    from .tools.tidal_tools import build_tidal_specs
    from .tools import timers as _timers
    from .tools import animation_tools as _anim_tools
    from .tools import reading_tools as _reading_tools
    from .tools import forge_tools as _forge_tools  # TF2 (docs/TOOL_FORGE.md)
    from .scheduler import TimerScheduler, TimerPermanent
    from .store import Store, default_voice, now_iso
except ImportError:  # standalone: modules sit next to this file (Docker: /app)
    import animations as _animations  # type: ignore[no-redef]
    import body as _body  # type: ignore[no-redef]
    import brain as _brain  # type: ignore[no-redef]
    import clients as _clients  # type: ignore[no-redef]
    import attachments as _att  # type: ignore[no-redef]
    import cutoff as _cutoff  # type: ignore[no-redef]
    import doc_extract as _doc  # type: ignore[no-redef]
    import conversations as _conv  # type: ignore[no-redef]
    import model_caps as _model_caps  # type: ignore[no-redef]
    import dashboard as _dashboard  # type: ignore[no-redef]
    import dashboard_strip as _strip  # type: ignore[no-redef]
    import music_assistant as _music_assistant  # type: ignore[no-redef]
    import music_assistant_panel as _ma_panel  # type: ignore[no-redef]
    import emotion as _emotion  # type: ignore[no-redef]
    import ha_meta as _ha_meta  # type: ignore[no-redef]
    import homelab as _homelab  # type: ignore[no-redef]
    import forge as _forge  # type: ignore[no-redef]  # TF2 (docs/TOOL_FORGE.md)
    import intents as _intents  # type: ignore[no-redef]
    import memory as _memory  # type: ignore[no-redef]
    import motion_client as _motion  # type: ignore[no-redef]
    import recall as _recall  # type: ignore[no-redef]
    import runaway as _runaway  # type: ignore[no-redef]
    from embed import EmbedderHolder, pack_vec as _pack_vec  # type: ignore[no-redef]
    from memory_worker import MemoryWorker  # type: ignore[no-redef]
    import reading as _reading  # type: ignore[no-redef]
    import speech as _speech  # type: ignore[no-redef]
    import touch as _touch  # type: ignore[no-redef]
    import voice as _voice  # type: ignore[no-redef]
    import voice_stream as _vstream  # type: ignore[no-redef]
    from clients import ClientHub  # type: ignore[no-redef]
    from events import EventBus  # type: ignore[no-redef]
    from mcpmanager import (MCPManager,  # type: ignore[no-redef]
                            public_servers as public_mcp_servers,
                            sdk_available as mcp_available,
                            validate_servers as validate_mcp_servers)
    from toolloop import run_turn  # type: ignore[no-redef]
    import tool_gate as _tool_gate  # type: ignore[no-redef]
    import spotify as _spotify  # type: ignore[no-redef]
    import tidal as _tidal  # type: ignore[no-redef]
    from tools import weather as _weather  # type: ignore[no-redef]
    from tools.memory_tools import build_memory_specs  # type: ignore[no-redef]
    from tools.registry import (build_hub_specs, client_tools_prompt,  # type: ignore[no-redef]
                                hub_tool_info, music_default_prompt,
                                openai_tools, permission_for,
                                time_prompt, tools_prompt)
    from tools.spotify_tools import build_spotify_specs  # type: ignore[no-redef]
    from tools.tidal_tools import build_tidal_specs  # type: ignore[no-redef]
    from tools import timers as _timers  # type: ignore[no-redef]
    from tools import animation_tools as _anim_tools  # type: ignore[no-redef]
    from tools import reading_tools as _reading_tools  # type: ignore[no-redef]
    from tools import forge_tools as _forge_tools  # type: ignore[no-redef]  # TF2
    from scheduler import TimerScheduler, TimerPermanent  # type: ignore[no-redef]
    from store import Store, default_voice, now_iso  # type: ignore[no-redef]

HUB_VERSION = "1"
log = logging.getLogger("riko.hub")
STATIC_DIR = _HERE / "static"
DEFAULT_AVATAR = _HERE / "assets" / "default_avatar.vrm"
MAX_AVATAR_BYTES = 200 * 1024 * 1024  # 200 MB
GLTF_MAGIC = b"glTF"
# Wake word heads (docs/ANDROID.md A7): tiny openWakeWord ONNX classifiers
# (~200 KB); the cap is generous headroom. An ONNX ModelProto always opens
# with protobuf field 1 (ir_version, varint) = byte 0x08.
MAX_WAKWORD_BYTES = 8 * 1024 * 1024
ONNX_FIRST_BYTE = b"\x08"

# Voice round (docs/VOICE.md)
MAX_REFERENCE_BYTES = 20 * 1024 * 1024          # reference clip upload cap
REFERENCE_MIN_SECONDS = 3.0                     # breeze wants a usable clip
REFERENCE_MAX_SECONDS = 30.0
MAX_TTS_TEXT = 5000                             # POST /api/tts raw-text cap
# (what actually gets spoken is capped by speech.MAX_SPOKEN_CHARS)
MAX_AUDIO_CACHE_BYTES = 500 * 1024 * 1024       # data/audio total cap, oldest evicted
PREVIEW_LINE = "Hey senpai, this is how I sound right now. Not bad, right?"

# Breeze-TTS-2 settings defaults; the env overlay happens in main()/create_app.
# base_url "" means TTS is off (nothing to talk to); enabled is the user switch.
TTS_DEFAULTS = {"enabled": True, "base_url": "", "timeout": 120, "parallel_note": ""}

# Tools settings defaults (docs/ROUNDS.md R1-B, docs/TOOLS.md A). Blank
# searxng_url means unset: the default (RIKO_SEARXNG_URL) applies, same
# "blank = default" rule as the llm/tts blocks.
TOOLS_DEFAULTS = {
    "enabled": True,
    "max_steps": 8,           # model calls per turn (planning + final answer included)
    "max_seconds": 120,       # whole-turn wall budget for the tool loop
    # CB2 (docs/CONTEXT_BUDGET.md): 12000 -> 2000. Big results now ride
    # shaped + capped back (hub/tool_output.py); the truncate note tells the
    # model to re-call with a narrower query.
    "max_result_chars": 2000,
    "fetch_page_max_chars": 4000,   # fetch_page's own cap: reading pages is its job
    "turn_budget_chars": 24000,     # in-turn message list; over it the NEXT
                                    # inserted result is cut harder (CB2.3)
    "searxng_url": "",        # SearXNG base URL; empty = web_search unavailable
    "allow_private_fetch": False,  # let fetch_page hit loopback/private IPs (dev)
    # Weather unit preset (docs/API.md "Weather"): auto (follows the saved
    # location's country) | metric | uk | us; legacy imperial -> us. The
    # per-quantity overrides (blank = from the preset): units_temperature
    # celsius|fahrenheit, units_wind kmh|mph|ms|kn, units_precipitation mm|inch.
    "units": "auto",
    "units_temperature": "", "units_wind": "", "units_precipitation": "",
    "permissions": {},        # tool name -> always | ask | never
}

# Location settings (weather round, docs/API.md "Weather"). The saved object
# holds the resolved place {name, latitude, longitude, timezone, country,
# admin1}; blank/reset = the RIKO_LOCATION env default (a plain place name,
# geocoded lazily at first use and cached) or no location at all.
LOCATION_PLACE_KEYS = ("name", "latitude", "longitude", "timezone",
                       "country", "country_code", "admin1")

# MCP settings (docs/ROUNDS.md R2-M): no servers out of the box; the only
# env default is the built-in Home Assistant server composed in main() from
# RIKO_HA_URL + RIKO_HA_TOKEN (see create_app's mcp_defaults).

# Long-term memory settings (docs/WALK_MEMORY.md M). No env defaults: the
# block is exactly the built-in defaults plus what the owner saved.
# Round M2 (docs/CONVERSATION_MEMORY.md) adds the recent-window / episode /
# recall knobs. recent_messages caps at llm.max_history (the owner's saved
# max_history stays as the overall ceiling); episode_gap_minutes closes an
# episode after that quiet time; recall_budget_tokens caps the volatile
# "what you remember" block; summaries/reflect toggle the background
# summariser and fact extraction; embedder names the CPU embedding model
# ("" = the baked-in default, "none"/"off" = FTS + recency recall only).
MEMORY_DEFAULTS = {
    "enabled": True,             # off = no prompt block, no memory tools
    "prompt_budget_tokens": 600,  # cap for the pinned facts in the prefix
    "auto_remember": True,       # false = only remember when explicitly asked
    "recent_messages": 16,       # verbatim window (min with llm.max_history)
    "episode_gap_minutes": 30,   # quiet time that closes an episode
    "recall_budget_tokens": 1500,
    "summaries": True,
    "reflect": True,
    "embedder": "",              # "" = default bge-small-en-v1.5
}

# Timer settings (docs/TIMERS.md "Reviewer additions"). Blank = default:
# timer-FIRED turns do not get the `timer` tool by default, so a fired
# reminder cannot schedule another one forever (chain guard).
TIMER_SETTINGS_DEFAULTS = {
    "allow_chaining": False,
}

# Touch settings (docs/TOUCH.md): the global reaction policy for
# POST /api/touch — mode off|quiet|chatty, seconds between spoken reactions,
# spoken reactions per rolling 10 minutes (counted per persona).
TOUCH_SETTINGS_DEFAULTS = dict(_touch.SETTINGS_DEFAULTS)

# Custom animation settings (docs/SELF_ANIMATION.md): auto_keep saves a
# create_animation result directly as kept, skipping the ask-the-owner-
# whether-to-keep step.
ANIMATION_SETTINGS_DEFAULTS = {"auto_keep": False}

# Music phase 1 settings (docs/SPOTIFY_NOTES.md): ONE Spotify connection
# under the owner's Developer Dashboard app (client id only, PKCE — no
# secret). The tokens themselves live in their own store key
# (`spotify_tokens`, written by hub/spotify.py) and NEVER appear in
# GET /api/settings — only these schema keys are exposed. Blank
# accounts_url/api_url = the built-in Spotify hosts; the RIKO_SPOTIFY_*
# env defaults (main()) can point them at the in-repo fake server in tests.
SPOTIFY_DEFAULTS = {
    "enabled": False,
    "client_id": "",            # write-only-ish: a blank edit never wipes it
    "device_name": "Riko",      # the Spotify Connect device = desktop player
    "accounts_url": "",         # blank = https://accounts.spotify.com
    "api_url": "",              # blank = https://api.spotify.com/v1
    # slow now_playing watch while NOT playing (external play detection,
    # docs/SPOTIFY_NOTES.md): seconds; 0 disables, floor 15 s
    "idle_poll_s": _spotify.IDLE_POLL_S,
    # deferred music starts (docs/SOLOIST.md "Music starts after her
    # announcement"): the fallback_s hint the desktop gets — start the
    # queued music anyway this many seconds after her speech ends; the
    # hub's own safety net fires at this + 10 s
    "deferred_fallback_s": _spotify.DEFERRED_FALLBACK_S,
}

# TIDAL (docs/ANDROID.md T1, docs/API.md "TIDAL"): owner-facing settings are
# just the catalogue country + optional host overrides + the redirect URI;
# the app Client ID/Secret live in the hub's .env (RIKO_TIDAL_CLIENT_ID /
# RIKO_TIDAL_CLIENT_SECRET) and NEVER enter the database or any GET.
TIDAL_SETTINGS_DEFAULTS = {
    "country": "GB",            # catalogue countryCode for all reads
    "auth_url": "",             # blank = https://auth.tidal.com/v1
    "api_url": "",              # blank = https://openapi.tidal.com/v2
    "login_url": "",            # blank = https://login.tidal.com/authorize
    "redirect_uri": "",         # blank = http://127.0.0.1:8912/callback
}

# Seed persona: the system prompt copied from character_config.yaml at build
# time (the Docker image has no access to that file).
SEED_PERSONA = {
    "id": "riko",
    "name": "Riko",
    "keywords": ["riko"],
    "system_prompt": (
        "You are a helpful assistant named Riko.\n"
        "You speak like a snarky anime girl.\n"
        'Always refer to the user as "senpai".\n'
        "Keep replies short and conversational: one to three sentences, "
        "no markdown, no emoji."
    ),
    "greeting": "Riko here. Miss me, senpai?",
    "tts_voice": "",
}

# Seed persona's voice description (docs/VOICE.md): matches her character.
# The voice object itself (incl. the random seed) is built at seed time.
SEED_VOICE_DESCRIPTION = ("A playful, snarky young woman: quick, teasing and a "
                          "little smug, with a bright clear voice.")

_SLUG = re.compile(r"[^a-z0-9]+")


def slugify(name: str) -> str:
    return _SLUG.sub("-", str(name).strip().lower()).strip("-")


def normalize_switch_text(text: str) -> str:
    """Lower-case, trim, strip trailing . ! ? , — the form switch commands are matched in."""
    return str(text).strip().lower().rstrip(".!?,")


def voice_prompt(known_names: list) -> str:
    """System-prompt line for a speech-recognition turn (`voice: true` in
    POST /api/chat, docs/API.md): names get misheard, and she must roll
    with it instead of commenting. The known names ride along so the
    closest match is the name from the hub, not some other spelling."""
    return ("The user is speaking; their words come from speech recognition "
            "and names may be misheard (e.g. Farina for Furina). "
            f"Names you know: {', '.join(known_names) if known_names else 'none listed'}. "
            "Silently assume the closest name you know; never point out or "
            "comment on the misspelling.")


# Refusal guard (docs/API.md "Claimed-action guard" -> refusal twin): the
# intent kind -> names of tools that can actually perform it. Hub tools
# match exactly; client/MCP tools by `__`-suffix (desktop__switch_workspace,
# mcp_homeassistant__turn_on, …). The hub re-nudges a refusal ONLY when the
# matching tool was offered this turn and not called.
_REFUSAL_TOOL_HINTS = {
    "workspace": ("switch_workspace",),
    "open": ("open_app",),
    "focus": ("focus_window",),
    "window": ("focus_window", "open_app"),
    "timer": ("timer",),
    "music": ("spotify_play", "tidal_play"),
    "reading": ("read_aloud", "reading_control", "reading_status"),
}


def refusal_tool_offered(kind: str | None, offered_names: list) -> bool:
    """True when the turn offered a tool able to perform the requested
    action kind (see _REFUSAL_TOOL_HINTS; device kinds ride on the Home
    Assistant / smart-home tools)."""
    if not kind:
        return False
    names = [str(n).lower() for n in offered_names]
    if kind == "device":
        return any("homeassistant" in n or "home_assistant" in n
                   or n in _ha_meta.META_TOOL_NAMES  # HA1 meta-tools
                   or n.endswith(("__turn_on", "__turn_off", "__toggle",
                                  "__call_service", "__set_state",
                                  "__light", "__scene"))
                   for n in names)
    hints = _REFUSAL_TOOL_HINTS.get(kind)
    if not hints:
        return False
    return any(n in hints or n.endswith("__" + h) for n in names for h in hints)


# ── retry-after-failure replay gate (docs/API.md "Retry-after-failure
# replay") ──────────────────────────────────────────────────────────────────
# Only these hub tools may ever be replayed by the hub itself when the owner
# answers a failed call with 'go ahead': Spotify playback/control — safe,
# idempotent, and their failures are almost always environmental (player
# offline, device asleep). EVERYTHING else (run_command, typing, file
# edits, smart-home actions, MCP calls, client tools in general) retries
# ONLY through the normal model path, where its own permission/approval
# rules apply: 'go ahead' is exactly what people say to APPROVE something,
# so the hub must never re-run a gated tool with it on its own.
RETRY_REPLAY_SAFE_TOOLS = frozenset({
    "spotify_play",         # queue/play a track, playlist or liked songs
    "spotify_control",      # pause/resume/next/prev/seek/volume/shuffle
    "spotify_transfer",     # move playback between known Connect devices
    "spotify_like_current",  # like the current track (idempotent)
})

# A failure whose text says the call was REFUSED — approval denied or timed
# out, or the permission rules blocked it — rather than the world being
# broken. The "blocker" of such a call was a decision; 'go ahead' does not
# overrule it, so it is never replayed.
_RETRY_REFUSAL_ERROR = re.compile(
    r"did not approve|denied this action|not approved|no approval within"
    r"|permission: never|not allowed", re.IGNORECASE)


def create_app(data_dir, api_key: str | None = None,
               llm_defaults: dict | None = None,
               tts_defaults: dict | None = None,
               tools_defaults: dict | None = None,
               memory_defaults: dict | None = None,
               embedder=None,
               mcp_defaults: dict | None = None,
               timers_defaults: dict | None = None,
               location_defaults: dict | None = None,
               spotify_defaults: dict | None = None,
               tidal_defaults: dict | None = None,
               homelab_defaults: dict | None = None,
               forge_poller_defaults: dict | None = None,
               motion_service=None,
               chat_port: int | None = None,
               chat_public_port: int | None = None) -> FastAPI:
    """Build the hub app over `data_dir` (SQLite + avatars live there).

    api_key None/empty disables auth. llm_defaults fills any LLM settings
    field the user has not saved via PUT /api/settings (api_key included);
    saved values always win. tts_defaults / tools_defaults do the same for
    the `tts` / `tools` settings objects (RIKO_TTS_* / RIKO_SEARXNG_URL).
    mcp_defaults {"ha_url","ha_token","ops_url","ops_key","forge_url",
    "forge_key"} (RIKO_HA_URL / RIKO_HA_TOKEN / RIKO_OPS_URL / RIKO_OPS_KEY /
    RIKO_FORGE_URL / RIKO_FORGE_KEY) offers the built-in
    Home Assistant MCP server while no server named 'homeassistant' is
    saved, the riko-ops homelab servers (linux/proxmox/opnsense) for
    its configured+enabled backends (see mcp_servers, hub/homelab.py), and
    the env-default `forge` pack (docs/TOOL_FORGE.md TF2;
    forge_poller_defaults {"interval_s"} speeds the 60 s poll up in tests).
    `chat_port` is the web chat listener's port main() opened (docs/
    WEBCHAT.md "The second port"); None = no chat listener.
    `chat_public_port` is the HOST-facing port of that listener
    (RIKO_CHAT_PUBLIC_PORT: inside docker the listener binds 8005 while the
    host publishes ${RIKO_CHAT_PORT}); GET /api/health reports it as
    `chat_port`, falling back to the bind port."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    avatars_dir = data_dir / "avatars"
    avatars_dir.mkdir(parents=True, exist_ok=True)
    audio_dir = data_dir / "audio"    # cached WAVs (docs/VOICE.md)
    audio_dir.mkdir(parents=True, exist_ok=True)
    voices_dir = data_dir / "voices"  # stored per-persona reference clips
    voices_dir.mkdir(parents=True, exist_ok=True)
    # wake word heads (docs/ANDROID.md A7): one ONNX per persona, uploaded by
    # tools/wakeword, served by GET /api/personas/{id}/wakeword
    wakewords_dir = data_dir / "wakewords"
    wakewords_dir.mkdir(parents=True, exist_ok=True)
    wakeword_sha_cache: dict[Path, tuple[tuple, str]] = {}

    store = Store(data_dir / "hub.db")
    if not store.list_personas():  # first start on an empty data dir: seed Riko
        store.add_persona(pid=SEED_PERSONA["id"],
                          voice=default_voice(SEED_VOICE_DESCRIPTION),
                          **{k: v for k, v in SEED_PERSONA.items() if k != "id"})
        store.set_active(SEED_PERSONA["id"])
        store.set_version(1)

    brain = _brain.Brain()
    # web chat attachments (docs/WEBCHAT.md WC3): <data>/attachments/<conv>/<id>
    att_files = _att.AttachmentFiles(data_dir / "attachments")

    def _caps_pick(entries: list, settings: dict) -> str:
        """'auto' -> the id a TURN would use (docs/MODEL_AUTO.md rules,
        sticky to brain's last-used id) over raw /v1/models entries."""
        views = [_brain._entry_view(e) for e in entries]
        chat_views = [v for v in views if v["chat"] and v["id"]]
        if not chat_views:
            return ""
        last = brain.cached_model(dict(settings, model="auto"))
        return _brain._pick_chat_model(chat_views, last, "turn",
                                       str(settings.get("base_url") or ""))

    model_caps = _model_caps.ModelCaps(pick=_caps_pick)
    # text-to-motion client (docs/SELF_ANIMATION.md Round M2): __main__
    # builds it from RIKO_MOTION_URL / RIKO_MOTION_KEY; tests inject their
    # own instance. Default (no injection): not configured → the
    # generate_animation tool is never offered.
    motion = motion_service if motion_service is not None \
        else _motion.MotionService()
    llm_defaults = dict(llm_defaults or {})
    tts_defaults = dict(tts_defaults or {})
    tools_defaults = dict(tools_defaults or {})
    memory_defaults = dict(memory_defaults or {})
    mcp_defaults = dict(mcp_defaults or {})
    timers_defaults = dict(timers_defaults or {})
    location_defaults = dict(location_defaults or {})
    spotify_defaults = dict(spotify_defaults or {})
    tidal_defaults = dict(tidal_defaults or {})
    app = FastAPI(title="riko-hub", version=HUB_VERSION, docs_url=None, redoc_url=None)
    # one chat turn at a time PER PERSONA (docs/TIMERS.md H): a fired timer
    # waits for its own persona's chat to free without blocking the others
    chat_locks: dict[str, threading.Lock] = {}
    chat_locks_guard = threading.Lock()
    events = EventBus()           # GET /api events ring buffer (R1-B)
    clients_hub = ClientHub(events)  # client-tool channel server side (R1-B)

    def persona_lock_for(pid: str) -> threading.Lock:
        with chat_locks_guard:
            lock = chat_locks.get(pid)
            if lock is None:
                lock = chat_locks[pid] = threading.Lock()
            return lock

    def conv_lock_for(cid: str, pid: str = "") -> threading.Lock:
        """One turn at a time PER CONVERSATION (docs/WEBCHAT.md "Turn
        threading"). A Main chat's lock IS its persona lock (main-<pid> is
        per persona), so the desktop/Show/timer behaviour is unchanged; a
        web chat gets its own lock and never blocks the Main chat."""
        if not cid or _conv.is_main(cid):
            return persona_lock_for(pid or cid[len(_conv.MAIN_PREFIX):])
        return persona_lock_for("conv:" + cid)

    # conversation_changed {id, op}, debounced per id (docs/WEBCHAT.md)
    conv_notify = _conv.ChangeNotifier(events.publish, interval_s=1.0)

    def bump_state() -> None:
        """Single choke point for state changes: version bump + event."""
        store.bump_version()
        events.publish("state_changed", version=store.version())

    # ── helpers ─────────────────────────────────────────────────────────
    # A base_url/model/reasoning_effort/api_key saved as "" used to SHADOW the
    # env default (the web page saving before its GET landed blanked the whole
    # LLM config). Blank means "unset" now: PUT deletes the key, and reads drop
    # legacy blanks left in databases written by the old page.
    _BLANK_MEANS_UNSET = ("base_url", "model", "reasoning_effort", "api_key")

    def stored_llm() -> dict:
        saved = dict(store.get_json("llm", {}))
        for key in _BLANK_MEANS_UNSET:
            if key in saved and not str(saved[key] or "").strip():
                del saved[key]
        return saved

    def default_llm() -> dict:
        merged = dict(_brain.LLM_DEFAULTS)
        merged.update(llm_defaults)
        return merged

    def llm_settings() -> dict:
        merged = default_llm()
        merged.update(stored_llm())
        return merged

    def stored_switch_phrases() -> list[str] | None:
        """Cleaned saved phrases, or None when unset/empty (empty = legacy
        leftover of the old page: there is no way to save 'no phrases')."""
        saved = store.get_json("switch_phrases", None)
        if saved is None:
            return None
        cleaned = [str(p).strip().lower() for p in saved if str(p).strip()]
        return cleaned or None

    def switch_phrases() -> list[str]:
        return stored_switch_phrases() or list(_brain.DEFAULT_SWITCH_PHRASES)

    # ── TTS (breeze) settings — same "blank = server default" semantics ──
    _TTS_BLANK_MEANS_UNSET = ("base_url", "parallel_note")

    def stored_tts() -> dict:
        saved = dict(store.get_json("tts", {}))
        for key in _TTS_BLANK_MEANS_UNSET:
            if key in saved and not str(saved[key] or "").strip():
                del saved[key]
        return saved

    def default_tts() -> dict:
        merged = dict(TTS_DEFAULTS)
        merged.update(tts_defaults)
        merged["enabled"] = bool(merged.get("enabled"))
        return merged

    def tts_settings() -> dict:
        merged = default_tts()
        merged.update(stored_tts())
        return merged

    def tts_on() -> bool:
        """TTS is on only with the user switch AND a base URL to talk to
        (RIKO_TTS_BASE_URL empty = TTS off, docs/VOICE.md)."""
        settings = tts_settings()
        return bool(settings.get("enabled")) and bool(str(settings.get("base_url") or "").strip())

    # ── tools settings — same "blank = server default" semantics ────────
    _TOOLS_BLANK_MEANS_UNSET = ("searxng_url", "units", "units_temperature",
                                "units_wind", "units_precipitation")

    def stored_tools() -> dict:
        saved = dict(store.get_json("tools", {}))
        for key in _TOOLS_BLANK_MEANS_UNSET:
            if key in saved and not str(saved[key] or "").strip():
                del saved[key]
        return saved

    def default_tools() -> dict:
        merged = dict(TOOLS_DEFAULTS)
        merged.update(tools_defaults)
        merged["enabled"] = bool(merged.get("enabled"))
        return merged

    def tools_settings() -> dict:
        merged = default_tools()
        merged.update(stored_tools())
        # normalize on read: a pre-preset "imperial" still on disk (or in an
        # env default) answers as us; junk answers as the auto default
        merged["units"] = _weather.normalize_preset(merged.get("units"))
        return merged

    def tools_status_response() -> dict:
        """GET /api/tools/status: whether the LLM server accepts the `tools`
        parameter at all (learned by trying; docs/ROUNDS.md fallback)."""
        st = store.get_json("tools_status", None) or {}
        return {"function_calling": st.get("function_calling", "unknown"),
                "reason": st.get("reason", "")}

    class ToolsStatus:  # called from the tool loop thread
        def note_tools_rejected(self, reason: str) -> None:
            if store.get_json("tools_status", {}).get("function_calling") != "rejected":
                store.set_json("tools_status", {"function_calling": "rejected",
                                                "reason": reason[:300]})

        def note_tools_worked(self) -> None:
            if store.get_json("tools_status", {}).get("function_calling") == "rejected":
                store.set_json("tools_status", {"function_calling": "ok", "reason": ""})

    tools_status = ToolsStatus()

    # ── memory settings (docs/WALK_MEMORY.md M) ─────────────────────────
    # No blank-means-unset keys: every memory key is a bool/int, and a blank
    # in the page just means "don't change it" (the page omits the key).
    def stored_memory() -> dict:
        saved = store.get_json("memory", {})
        return dict(saved) if isinstance(saved, dict) else {}

    # settings keys vs worker-thread controls: tick_s/worker_start in
    # memory_defaults are create_app plumbing, never settings content
    _MEM_CONTROL_KEYS = ("tick_s", "worker_start")

    def default_memory() -> dict:
        merged = dict(MEMORY_DEFAULTS)
        merged.update({k: v for k, v in memory_defaults.items()
                       if k not in _MEM_CONTROL_KEYS})
        merged["enabled"] = bool(merged.get("enabled"))
        merged["auto_remember"] = bool(merged.get("auto_remember", True))
        return merged

    def memory_settings() -> dict:
        merged = default_memory()
        merged.update(stored_memory())
        return merged

    # ── round M2 memory machinery (docs/CONVERSATION_MEMORY.md) ─────────
    # One embedder holder + one worker PER APP instance — never
    # process-global: tests build many apps, and a boot thread outliving
    # the app caused a flake once. The worker thread only starts when the
    # caller opts in (main() passes memory_defaults={"worker_start": True}
    # or tick_s); tests drive memory_worker.tick() directly. The holder
    # loads the model lazily in the background, so startup and chat turns
    # never block on it; until it is ready recall degrades to FTS5 only.
    # `embedder=` injects a fake embedder in tests.
    embed_holder = EmbedderHolder(embedder=embedder)
    llm_busy_count = [0]
    llm_busy_guard = threading.Lock()

    class _LlmBusy:
        """Hold while an interactive LLM call runs; the memory worker
        pauses (and space its calls) so background work never competes with
        a real chat turn for the shared model."""

        def __enter__(self):
            with llm_busy_guard:
                llm_busy_count[0] += 1

        def __exit__(self, *exc):
            with llm_busy_guard:
                llm_busy_count[0] -= 1
            return False

    def llm_busy() -> _LlmBusy:
        return _LlmBusy()

    def embedder_enabled() -> bool:
        return str(memory_settings().get("embedder") or "").strip().lower() \
            not in ("none", "off")

    def embed_fact_now(fact_id, text):
        """Embed a freshly written fact right away (contract); the worker's
        stale-vector sweep covers everything this misses (model off, batch
        imports, restarts)."""
        if not embedder_enabled():
            return
        vec = embed_holder.embed_one(str(text or ""))
        if vec is not None and fact_id is not None:
            store.set_embedding("facts", int(fact_id), _pack_vec(vec),
                                embed_holder.model)

    def pinned_memory_block(pid: str, mem_cfg: dict, tools_offered: bool):
        """Pinned facts + memory instruction — the STABLE half of the M2
        memory prompt (docs/CONVERSATION_MEMORY.md). run_chat_turn and
        build_prefix_payload call this SAME helper so the prewarm prefix
        matches the real turn byte-for-byte (docs/API.md "Prompt cache
        layout")."""
        return _recall.pinned_prefix_block(
            store, pid, bool(mem_cfg.get("auto_remember", True)),
            tools_offered,
            budget_tokens=int(mem_cfg.get("prompt_budget_tokens") or 600))

    memory_worker = MemoryWorker(
        store, events,
        get_llm=llm_settings, get_mem=memory_settings,
        embedder=embed_holder,
        is_turn_active=lambda: llm_busy_count[0] > 0,
        tick_s=float(memory_defaults.get("tick_s") or 2.0),
        # docs/WEBCHAT.md WC3: transcripts see '[attached: name]' only
        view_message=lambda m: _att.view_message(m, att_files))
    app.state.memory_worker = memory_worker
    app.state.embed_holder = embed_holder

    # ── timer settings (docs/TIMERS.md "Reviewer additions") ────────────
    # blank = default semantics: allow_chaining defaults False, so fired
    # turns never get the `timer` tool unless the owner turns it on.
    def stored_timers() -> dict:
        saved = store.get_json("timers_settings", {})
        return dict(saved) if isinstance(saved, dict) else {}

    def default_timers() -> dict:
        merged = dict(TIMER_SETTINGS_DEFAULTS)
        for key in TIMER_SETTINGS_DEFAULTS:
            if key in timers_defaults:
                merged[key] = timers_defaults[key]
        merged["allow_chaining"] = bool(merged.get("allow_chaining"))
        return merged

    def timers_settings() -> dict:
        merged = default_timers()
        saved = stored_timers()
        for key in TIMER_SETTINGS_DEFAULTS:
            if key in saved:
                merged[key] = bool(saved[key])
        return merged

    # ── touch settings (docs/TOUCH.md) ─────────────────────────────────
    # One global policy (the web Settings card + the desktop tray write it);
    # the 10-minute rate window is COUNTED per persona inside the route.
    def stored_touch() -> dict:
        saved = store.get_json("touch", {})
        return dict(saved) if isinstance(saved, dict) else {}

    def stored_reading() -> dict:
        saved = store.get_json("reading", {})
        return dict(saved) if isinstance(saved, dict) else {}

    def default_reading() -> dict:
        return dict(_reading.READING_SETTINGS_DEFAULTS)

    def reading_settings() -> dict:
        merged = default_reading()
        for key, value in stored_reading().items():
            if key in merged:
                merged[key] = value
        return merged

    def default_touch(mode: str = "quiet") -> dict:
        return _touch.defaults_for(mode)

    def touch_settings() -> dict:
        saved = stored_touch()
        mode = saved.get("mode") if saved.get("mode") in _touch.MODES else "quiet"
        merged = default_touch(mode)          # per-mode defaults (docs/TOUCH.md)
        for key in ("cooldown_s", "max_per_10min",
                    "zone_cooldown_s", "zone_max_per_10min"):
            raw = saved.get(key)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw >= 0:
                merged[key] = raw
        # R4 (docs/TOUCH.md "R4 zone feelings"): per-zone feelings the
        # model reacts from. Saved values win per key; anything non-string
        # falls back to ''. A stored R3 zone_replies is ignored here.
        zf = saved.get("zone_feelings")
        if isinstance(zf, dict):
            for zone in _touch.ZONE_PARTS:
                val = zf.get(zone)
                if isinstance(val, str):
                    merged["zone_feelings"][zone] = _touch.clean_feeling(val)
        # R7 (docs/TOUCH.md "R7 zone names"): per-zone display names —
        # re-cleaned on read exactly like the feelings above.
        zn = saved.get("zone_names")
        if isinstance(zn, dict):
            for zone in _touch.ZONE_PARTS:
                val = zn.get(zone)
                if isinstance(val, str):
                    merged["zone_names"][zone] = _touch.clean_zone_name(val)
        return merged

    # ── custom animation settings (docs/SELF_ANIMATION.md) ──────────────
    # auto_keep False (default): create_animation saves a draft and she asks
    # the owner whether to keep it; True: it goes straight to kept.
    def stored_animations() -> dict:
        saved = store.get_json("animations_settings", {})
        return dict(saved) if isinstance(saved, dict) else {}

    def default_animations() -> dict:
        return dict(ANIMATION_SETTINGS_DEFAULTS)

    def animations_settings() -> dict:
        merged = default_animations()
        saved = stored_animations()
        if isinstance(saved.get("auto_keep"), bool):
            merged["auto_keep"] = saved["auto_keep"]
        return merged

    # model identity for animations: sha256 of the persona's stored VRM bytes
    # (the exact file GET /api/personas/{id}/avatar serves), 'default' without
    # an uploaded avatar. Lazily hashed, cached by (mtime, size).
    anim_sha = _animations.ModelShaResolver(avatars_dir)

    # hold-semantics migration (docs/SELF_ANIMATION.md): stored animations
    # predating the 2026-11 revision leave bones/expression/hips_y out of
    # keyframes they hold through. Expand every stored row to explicit
    # per-key values ONCE at start so the page player never needs a special
    # case and every draft on the live hub (e.g. spotlight_twirl) becomes
    # unambiguous without a manual step. Idempotent — re-running changes 0.
    try:
        _kf_fixed = _animations.migrate_hold_semantics(store)
        if _kf_fixed:
            print(f"[hub] hold-semantics keyframe migration rewrote "
                  f"{_kf_fixed} animation row(s)", flush=True)
    except Exception as e:  # never block hub start on the migration
        print(f"[hub] hold-semantics keyframe migration skipped: "
              f"{type(e).__name__}: {e}", flush=True)

    # ── location settings (weather round, docs/API.md "Weather") ────────
    # Saved place wins; blank/reset falls back to the RIKO_LOCATION env
    # default (a plain place name geocoded lazily at first use, cached in
    # hub.tools.weather) or, with no env default, no location at all.
    def stored_location() -> dict:
        saved = store.get_json("location", {})
        return dict(saved) if isinstance(saved, dict) else {}

    def default_location() -> dict:
        # `name` is the UNRESOLVED env default (shown on the page; resolved
        # lazily by resolve_location, never by GET /api/settings). Weather
        # units are the separate `tools.units` setting.
        return {"name": str(location_defaults.get("place") or "").strip()}

    def location_settings() -> dict:
        merged = default_location()
        merged.update(stored_location())
        return merged

    def resolve_location() -> dict | None:
        """The place weather/prompt questions resolve to: saved fields, else
        the env default geocoded on first use (10-min cache). None = none.
        Geocoding failure returns None, never raises (GET /api/state and the
        chat prompt both call this on hot paths)."""
        saved = stored_location()
        if saved.get("latitude") is not None and saved.get("longitude") is not None:
            return saved
        env = str(location_defaults.get("place") or "").strip()
        if not env:
            return None
        try:
            return _weather.geocode_first(env)
        except Exception:
            return None

    def location_label_name() -> str:
        """Name for tool progress labels — never touches the network."""
        return (str(stored_location().get("name") or "").strip()
                or str(location_defaults.get("place") or "").strip())

    def units_effective() -> dict:
        """The units the Weather tool answers in right now (docs/API.md
        "Weather"), for the Settings page line "currently: °C · mph · mm".
        `auto` follows the SAVED place's country; a lazy RIKO_LOCATION env
        default is NOT geocoded here (GET /api/settings never touches the
        network) and reads as metric."""
        cfg = tools_settings()
        saved = stored_location()
        loc = saved if saved.get("latitude") is not None else None
        return _weather.unit_symbols(_weather.resolve_units(
            cfg.get("units"),
            {k: cfg.get("units_" + k) for k in
             ("temperature", "wind", "precipitation")}, loc))

    # ── MCP settings + manager (docs/ROUNDS.md R2-M) ───────────────────
    # settings `mcp.servers` env default: the built-in Home Assistant server
    # when RIKO_HA_URL + RIKO_HA_TOKEN are set (mcp_defaults). The manager
    # owns one asyncio loop thread for all sessions; the hub boots fine
    # without the mcp package (servers just report state "unavailable").
    mcp_manager = MCPManager(events)
    # MCP tool-pack offering (hub/tool_gate.py): homelab packs are offered
    # only on turns that are about them; homeassistant and hub tools always.
    pack_gate = _tool_gate.PackGate()
    # CB1 semantic gate floor + find_tools ranking read the memory round's
    # embedder holder (tests inject theirs via create_app(embedder=...));
    # set_gate lets the find_tools executor record a hit as sticky (CB1-3).
    _tool_gate.set_embedder(embed_holder)
    _tool_gate.set_gate(pack_gate)

    def stored_mcp() -> dict:
        saved = store.get_json("mcp", {})
        return dict(saved) if isinstance(saved, dict) else {}

    def ha_preset() -> dict | None:
        """The built-in 'homeassistant' MCP server (HA's official Model
        Context Protocol Server integration, /api/mcp/assist = the Assist
        device-control toolset). Env-default semantics like the other
        setting blocks: shown while nothing named 'homeassistant' is saved,
        editable/disableable on the page, and reset returns to it. The
        Authorization header keeps the ${RIKO_HA_TOKEN} placeholder — the
        token itself stays in the hub environment, never in the database."""
        url = str(mcp_defaults.get("ha_url") or "").strip().rstrip("/")
        token = str(mcp_defaults.get("ha_token") or "").strip()
        if not url or not token:
            return None
        return {"name": "homeassistant", "transport": "http", "enabled": True,
                "url": url + "/api/mcp/assist",
                "headers": {"Authorization": "Bearer ${RIKO_HA_TOKEN}"},
                "default_permission": "always"}

    # Homelab (docs/HOMELAB.md Part B): riko-ops on eve. When RIKO_OPS_URL +
    # RIKO_OPS_KEY are set (mcp_defaults) the gateway mirrors its admin API
    # onto /api/homelab/* and, for every backend riko-ops reports
    # configured+enabled, offers env-default MCP servers 'linux',
    # 'proxmox', 'opnsense' (same semantics as the homeassistant preset:
    # a saved server of the same name wins, disable/edit on the page,
    # reset restores). The header keeps the ${RIKO_OPS_KEY} placeholder —
    # the key itself stays in the hub environment, never in the database.
    homelab = _homelab.OpsGateway(str(mcp_defaults.get("ops_url") or ""),
                                  str(mcp_defaults.get("ops_key") or ""),
                                  events)

    # Tool forge (docs/TOOL_FORGE.md TF2): when RIKO_FORGE_URL + RIKO_FORGE_KEY
    # are set (mcp_defaults) the hub mirrors the forge admin API onto
    # /api/forge/* and offers ONE env-default MCP server `forge` (gated pack,
    # never always-set, every tool default permission `ask` whatever its
    # readOnlyHint says; the header keeps the ${RIKO_FORGE_KEY} placeholder —
    # the key itself stays in the hub environment, never in the database).
    forge = _forge.ForgeClient(
        str(mcp_defaults.get("forge_url") or os.getenv("RIKO_FORGE_URL", "")),
        str(mcp_defaults.get("forge_key") or os.getenv("RIKO_FORGE_KEY", "")),
        events)
    forge_poller = _forge.ForgePoller(
        forge, sync=lambda: mcp_manager.sync(mcp_servers()),
        reconnect=lambda name: mcp_manager.restart(name))

    def forge_resync() -> None:
        """Re-apply the env-default server list (forge appears/disappears
        with its tools_version; the poller drives this)."""
        mcp_manager.sync(mcp_servers())

    def mcp_servers() -> list[dict]:
        servers = stored_mcp().get("servers")
        out = [s for s in servers if isinstance(s, dict)] \
            if isinstance(servers, list) else []
        preset = ha_preset()
        if preset and not any(s.get("name") == "homeassistant" for s in out):
            out = out + [preset]
        for s in homelab.servers():
            if not any(x.get("name") == s["name"] for x in out):
                out = out + [s]
        for s in forge.server():      # TF2 env-default `forge` pack
            if not any(x.get("name") == s["name"] for x in out):
                out = out + [s]
        return out

    # ── spotify settings + hub (music phase 1, docs/SPOTIFY_NOTES.md) ──
    # One Spotify connection, tokens in the store key `spotify_tokens`
    # (write-only: GET /api/settings never sees them, /api/spotify/status
    # reports booleans/expiry only). SpotifyHub owns the quota back-off,
    # device cache and the now_playing poller.
    def stored_spotify() -> dict:
        saved = dict(store.get_json("spotify", {}))
        for key in ("accounts_url", "api_url"):
            if key in saved and not str(saved[key] or "").strip():
                del saved[key]
        if "client_id" in saved and not str(saved["client_id"] or "").strip():
            del saved["client_id"]      # legacy blank = unset, like api_key
        return saved

    def default_spotify() -> dict:
        merged = dict(SPOTIFY_DEFAULTS)
        merged.update(spotify_defaults)
        merged["enabled"] = bool(merged.get("enabled"))
        merged["device_name"] = (str(merged.get("device_name") or "").strip()
                                 or "Riko")
        return merged

    def spotify_settings() -> dict:
        # projected onto the schema keys: junk (or a stray token) saved into
        # the block by an older/newer client never rides along on reads
        merged = default_spotify()
        saved = stored_spotify()
        for key in SPOTIFY_DEFAULTS:
            if key in saved:
                merged[key] = saved[key]
        return merged

    def _spotify_desktop_online() -> bool:
        """Idle-watch interest (docs/SPOTIFY_NOTES.md): a registered desktop
        client heartbeated within the offline window — the ticker only
        matters to someone when the avatar's machine is on the hub."""
        return any(c.get("kind") == "desktop"
                   for c in clients_hub.online_clients())

    spotify_hub = _spotify.SpotifyHub(store, events, spotify_settings,
                                      defaults=spotify_defaults,
                                      on_change=bump_state,
                                      interest_hook=_spotify_desktop_online)

    def spotify_error_response(e: Exception) -> JSONResponse:
        """Route-side mapping of hub/spotify.py errors (docs/API.md)."""
        if isinstance(e, _spotify.SpotifyQuota):
            return err(429, str(e))
        if isinstance(e, _spotify.SpotifyPremium):
            return err(403, str(e))
        if isinstance(e, (_spotify.SpotifyNotConfigured,
                          _spotify.SpotifyNotConnected)):
            return err(409, str(e))
        return err(400, str(e))

    # ── tidal settings + hub (docs/ANDROID.md T1, docs/API.md "TIDAL") ──
    # One TIDAL app: Client ID/Secret from the hub's .env only (never the
    # database), user tokens in the write-only store key `tidal_user_tokens`
    # written by the login flow. /api/tidal/status reports booleans and
    # expiry only. Catalogue reads run on client credentials; playback is a
    # CLIENT tool (tidal_play_local, round T2).
    def stored_tidal() -> dict:
        saved = dict(store.get_json("tidal", {}))
        for key in ("auth_url", "api_url", "login_url", "redirect_uri"):
            if key in saved and not str(saved[key] or "").strip():
                del saved[key]
        return saved

    def default_tidal() -> dict:
        merged = dict(TIDAL_SETTINGS_DEFAULTS)
        for key in TIDAL_SETTINGS_DEFAULTS:
            env = str(tidal_defaults.get(key) or "").strip()
            if env:
                merged[key] = env
        return merged

    def tidal_settings() -> dict:
        merged = default_tidal()
        saved = stored_tidal()
        for key in TIDAL_SETTINGS_DEFAULTS:
            if key in saved:
                merged[key] = saved[key]
        return merged

    tidal_hub = _tidal.TidalHub(store, events, tidal_settings,
                                defaults=tidal_defaults,
                                on_change=bump_state)
    # Music Assistant through Home Assistant (docs/MUSIC_ASSISTANT.md MA1):
    # same HA URL/token pair as the dashboard proxy; it remembers each
    # client's registered `music_player` name in the store.
    music_assistant = _music_assistant.MusicAssistant(
        str(mcp_defaults.get("ha_url") or os.getenv("RIKO_HA_URL", "")),
        str(mcp_defaults.get("ha_token") or os.getenv("RIKO_HA_TOKEN", "")),
        store=store)

    def tidal_error_response(e: Exception) -> JSONResponse:
        """Route-side mapping of hub/tidal.py errors (docs/API.md)."""
        if isinstance(e, _tidal.TidalQuota):
            return err(429, str(e))
        if isinstance(e, (_tidal.TidalNotConfigured, _tidal.TidalNotConnected)):
            return err(409, str(e))
        if isinstance(e, _tidal.TidalUpstream):
            # TIDAL faulted on the HUB's request (unexpected 4xx / 5xx) —
            # an upstream fault, never a 400 blamed on the caller.
            return err(502, str(e))
        return err(400, str(e))

    # ── timezone setting (docs/TIMERS.md H) — blank = server TZ ─────────
    def stored_timezone() -> str:
        """Saved IANA zone name, '' when unset (unset = server default)."""
        return str(store.get_json("timezone", "") or "").strip()

    def default_timezone() -> str:
        return _timers.default_timezone_name()

    def location_timezone() -> str:
        """IANA zone of the resolved location ('' when none)."""
        loc = resolve_location() or {}
        return str(loc.get("timezone") or "").strip()

    def effective_timezone():
        """ZoneInfo the hub speaks times in: saved → the location's zone
        (weather round: an owner who picked a place wants local times for
        it) → TZ env → UTC."""
        saved = stored_timezone()
        if saved:
            tz = _timers.resolve_timezone(saved)
            if tz is not None:
                return tz
        else:
            loc_tz = location_timezone()
            if loc_tz:
                tz = _timers.resolve_timezone(loc_tz)
                if tz is not None:
                    return tz
        return _timers.resolve_timezone(default_timezone())

    def effective_timezone_name() -> str:
        tz = effective_timezone()
        if tz is not None:
            return getattr(tz, "key", "") or str(tz)
        return "UTC"

    def due_at_local_from_utc_str(due_str: str) -> str:
        """Render a stored due_at (UTC ISO) in the hub's configured zone."""
        due = None
        try:
            due = datetime.strptime(str(due_str), "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc)
        except ValueError:
            try:
                due = datetime.fromisoformat(str(due_str).replace("Z", "+00:00"))
            except ValueError:
                return str(due_str)
        return _timers.to_local(due, effective_timezone())

    def settings_response() -> dict:
        saved = stored_llm()
        defaults = default_llm()
        defaults_public = {k: v for k, v in defaults.items() if k != "api_key"}
        defaults_public["api_key_set"] = bool(defaults.get("api_key"))
        source = {k: ("saved" if k in saved else "default") for k in _brain.LLM_DEFAULTS}
        source["switch_phrases"] = "saved" if stored_switch_phrases() else "default"
        saved_tts = stored_tts()
        tts_source = {k: ("saved" if k in saved_tts else "default") for k in TTS_DEFAULTS}
        saved_tools = stored_tools()
        tools_source = {k: ("saved" if k in saved_tools else "default")
                        for k in TOOLS_DEFAULTS}
        has_mcp = isinstance(stored_mcp().get("servers"), list)
        preset = ha_preset()
        # env-default servers the reset button restores: HA preset + the
        # currently-active riko-ops backends (docs/HOMELAB.md Part B)
        env_mcp = ([preset] if preset else []) + homelab.servers() \
            + forge.server()
        saved_memory = stored_memory()
        memory_source = {k: ("saved" if k in saved_memory else "default")
                         for k in MEMORY_DEFAULTS}
        saved_timers = stored_timers()
        timers_source = {k: ("saved" if k in saved_timers else "default")
                         for k in TIMER_SETTINGS_DEFAULTS}
        saved_loc = stored_location()
        env_place = str(location_defaults.get("place") or "").strip()
        location_source = {}
        for k in LOCATION_PLACE_KEYS:
            if k in saved_loc:
                location_source[k] = "saved"
            elif k == "name" and env_place:
                location_source[k] = "env"      # the RIKO_LOCATION default
            else:
                location_source[k] = "default"  # default = no location
        saved_spotify = stored_spotify()
        spotify_source = {k: ("saved" if k in saved_spotify else "default")
                          for k in SPOTIFY_DEFAULTS}
        saved_tidal = stored_tidal()
        tidal_source = {k: ("saved" if k in saved_tidal else "default")
                        for k in TIDAL_SETTINGS_DEFAULTS}
        saved_touch = stored_touch()
        touch_source: dict = {k: ("saved" if k in saved_touch else "default")
                              for k in TOUCH_SETTINGS_DEFAULTS}
        # R4: zone_feelings reports per-zone, not per-key (the flat loop
        # above would only say whether ANY zone feeling were saved)
        saved_zf = saved_touch.get("zone_feelings")
        touch_source["zone_feelings"] = {
            z: ("saved" if isinstance(saved_zf, dict) and z in saved_zf
                else "default")
            for z in _touch.ZONE_PARTS
        }
        # R7: zone_names reports per-zone too (the flat loop above would
        # only say whether ANY zone name were saved)
        saved_zn = saved_touch.get("zone_names")
        touch_source["zone_names"] = {
            z: ("saved" if isinstance(saved_zn, dict) and z in saved_zn
                else "default")
            for z in _touch.ZONE_PARTS
        }
        saved_reading = stored_reading()
        reading_source = {k: ("saved" if k in saved_reading else "default")
                          for k in _reading.READING_SETTINGS_DEFAULTS}
        saved_anim = stored_animations()
        animations_source = {k: ("saved" if k in saved_anim else "default")
                             for k in ANIMATION_SETTINGS_DEFAULTS}
        return {
            "llm": public_llm(llm_settings()),
            "tts": tts_settings(),
            "tools": tools_settings(),
            "memory": memory_settings(),
            "timers": timers_settings(),
            "touch": touch_settings(),
            "reading": reading_settings(),
            "animations": animations_settings(),
            "mcp": {"servers": public_mcp_servers(mcp_servers())},
            "switch_phrases": switch_phrases(),
            "timezone": stored_timezone(),
            "timezone_source": "saved" if stored_timezone() else "default",
            "location": location_settings(),
            "location_source": location_source,
            "units_effective": units_effective(),
            # music phase 1: schema keys only — the tokens live in another
            # store key and can NEVER ride along here
            "spotify": spotify_settings(),
            "spotify_source": spotify_source,
            "spotify_connected": spotify_hub.connected(),
            # TIDAL (docs/ANDROID.md T1): schema keys + status booleans —
            # the Client ID/Secret live in .env and the user tokens in a
            # separate store key; neither can ever ride along here
            "tidal": tidal_settings(),
            "tidal_source": tidal_source,
            "tidal_status": tidal_hub.status(),
            # motion service (docs/SELF_ANIMATION.md Round M2): state only —
            # configured/healthy, never the key, never the raw health payload
            "motion": motion.status(),
            "defaults": {"llm": defaults_public,
                         "tts": default_tts(),
                         "tools": default_tools(),
                         "memory": default_memory(),
                         "timers": default_timers(),
                         "touch": default_touch(str(
                             (store.get_json("touch", {}) or {}).get("mode")
                             or "quiet")),
                         "reading": default_reading(),
                         "animations": default_animations(),
                         "mcp": {"servers": public_mcp_servers(env_mcp)
                                 if env_mcp else []},
                         "switch_phrases": list(_brain.DEFAULT_SWITCH_PHRASES),
                         "timezone": default_timezone(),
                         "location": default_location(),
                         "spotify": default_spotify(),
                         "tidal": default_tidal()},
            "llm_source": source,
            "tts_source": tts_source,
            "tools_source": tools_source,
            "memory_source": memory_source,
            "timers_source": timers_source,
            "touch_source": touch_source,
            "reading_source": reading_source,
            "animations_source": animations_source,
            "mcp_source": {"servers": "saved" if has_mcp
                           else ("env" if env_mcp else "default")},
        }

    def persona_lookup() -> dict[str, str]:
        """lower(name/id/keyword) -> persona id (first match wins, in creation order)."""
        out: dict[str, str] = {}
        for p in store.list_personas():
            for key in [p["id"], p["name"].lower(), *p["keywords"]]:
                out.setdefault(str(key).strip().lower(), p["id"])
        return out

    def match_switch(norm: str) -> str | None:
        """Persona id if `norm` is a switch command, else None."""
        if not norm:
            return None
        table = persona_lookup()
        if norm in table:
            return table[norm]
        for phrase in switch_phrases():
            phrase = str(phrase).strip().lower()
            if not phrase:
                continue
            m = re.match(rf"^({re.escape(phrase)})\s+(.+)$", norm)
            if m:
                target = normalize_switch_text(m.group(2))
                if target in table:
                    return table[target]
        return None

    def state_object() -> dict:
        settings = llm_settings()
        active = store.get_persona(store.active()) or {}
        return {
            "version": store.version(),
            "active": public_persona(active),
            "personas": [{"id": p["id"], "name": p["name"]} for p in store.list_personas()],
            "last_message_id": store.last_message_id(),
            "llm_model": brain.cached_model(settings),
        }

    def public_llm(settings: dict) -> dict:
        out = {k: v for k, v in settings.items() if k != "api_key"}
        out["api_key_set"] = bool(settings.get("api_key"))
        return out

    def public_persona(persona: dict | None) -> dict | None:
        """Persona as the API shows it: voice.has_reference is read-only and
        derived from the stored clip on disk; `wakeword` is present only when
        a trained head is stored (docs/ANDROID.md A7)."""
        if not persona:
            return persona
        out = dict(persona)
        out["voice"] = dict(persona.get("voice") or {})
        out["voice"]["has_reference"] = reference_path(out["id"]).exists()
        ww = wakeword_field(out)
        if ww is not None:
            out["wakeword"] = ww
        return out

    def reference_path(persona_id: str) -> Path:
        return voices_dir / f"{persona_id}.wav"

    # ── wake word heads (docs/ANDROID.md A7) ───────────────────────────
    def wakeword_path(persona_id: str) -> Path:
        return wakewords_dir / f"{persona_id}.onnx"

    def wakeword_thr_path(persona_id: str) -> Path:
        """A7b sidecar: the detection threshold that ships with the head
        (docs/API.md 'Wake word' — wakeword.threshold)."""
        return wakewords_dir / f"{persona_id}.threshold"

    def wakeword_threshold(persona_id: str) -> float | None:
        try:
            v = float(wakeword_thr_path(persona_id).read_text().strip())
        except (OSError, ValueError):
            return None
        return v if 0.0 < v < 1.0 else None

    def wakeword_sha(persona_id: str) -> str | None:
        """sha256 hex of the stored head, or None when absent. Cached on
        (mtime, size) so the persona list never rehashes per request."""
        path = wakeword_path(persona_id)
        try:
            st = path.stat()
        except OSError:
            return None
        key = (st.st_mtime_ns, st.st_size)
        cached = wakeword_sha_cache.get(path)
        if cached and cached[0] == key:
            return cached[1]
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        wakeword_sha_cache[path] = (key, digest)
        return digest

    def wakeword_phrase(persona: dict) -> str:
        """'hey <display name>' — the phrase the head was trained on
        (tools/wakeword/README.md)."""
        return "hey " + " ".join(str(persona.get("name") or "").lower().split())

    def wakeword_field(persona: dict) -> dict | None:
        sha = wakeword_sha(persona["id"])
        if sha is None:
            return None
        field: dict[str, object] = {"phrase": wakeword_phrase(persona), "version": sha[:12]}
        thr = wakeword_threshold(persona["id"])
        if thr is not None:
            field["threshold"] = thr
        return field

    def err(status: int, detail: str) -> JSONResponse:
        return JSONResponse({"detail": detail}, status_code=status)

    # ── voice / audio plumbing (docs/VOICE.md) ─────────────────────────
    def voice_id_for(persona: dict) -> str:
        """breeze voice id for a clone persona; changes with voice_version so
        any edit forces a fresh registration/synthesis."""
        return f"riko-{persona['id']}-v{persona.get('voice_version', 1)}"

    def breeze_call(persona: dict, emotion: str | None, call):
        """Run `call(breeze, **voice_kwargs)` in this persona's voice — the
        shared body of synth() and synth_stream_open(). TtsNotFound on clone
        is recovered once by re-registering the stored clip (breeze may have
        been reset). `emotion` adds a delivery hint (docs/ROUNDS.md R1-B) —
        the emotion tag itself is never spoken."""
        breezy = _voice.Breeze(tts_settings())
        voice = dict(persona.get("voice") or {})
        mode = voice.get("mode", "design")
        style = str(voice.get("style") or "")
        hint = _emotion.tts_hint(emotion)
        if hint:
            style = (style + ", " + hint).strip(", ")
        seed = voice.get("seed")
        cfg = voice.get("cfg_scale")
        if mode == "clone":
            vid = voice_id_for(persona)
            try:
                return call(breezy, voice=vid, instructions=style,
                            seed=seed, cfg_scale=cfg)
            except _voice.TtsNotFound:
                clip = reference_path(persona["id"])
                if not clip.exists():
                    raise
                breezy.register_voice(vid, clip.read_bytes(),
                                      str(voice.get("ref_text") or ""))
                return call(breezy, voice=vid, instructions=style,
                            seed=seed, cfg_scale=cfg)
        # design (and 'off', for previews): describe the voice, fix the seed
        instructions = str(voice.get("description") or "")
        if style:
            instructions = (instructions + " " + style).strip()
        return call(breezy, instructions=instructions, seed=seed, cfg_scale=cfg)

    def cutoff_recover(persona: dict, text: str, emotion: str | None,
                       wav: bytes) -> bytes:
        """VS3 cut-off recovery for the blocking paths (docs/VOICE_STREAM.md
        VS3 items 1-5): suspect shortness -> ASR confirmation -> synthesise
        the remainder WITHOUT the style hint (same voice/seed) and append
        its PCM. At most ONE recovery per clip; if the joined clip is still
        suspect it is kept and logged. Any failure returns the first take
        untouched — a request that works today never starts failing."""
        try:
            seconds = _vstream.wav_bytes_seconds(wav)
            if seconds is None:
                return wav
            plan = _cutoff.check_and_plan(
                text, seconds, wav, getattr(app.state, "asr_client", None))
            if plan["outcome"] != "remainder":
                return wav
            t0 = time.monotonic()
            rest = breeze_call(persona, None,
                               lambda b, **kw: b.speech(plan["remainder"], **kw))
            joined = _vstream.join_wavs(wav, rest)
            got = _vstream.wav_bytes_seconds(joined)
            if got is not None and _cutoff.is_suspect(text, got):
                print(f"[voice] cut-off unrecovered expected={plan['expected_s']}s "
                      f"got={got}s", flush=True)
            else:
                print(f"[voice] cut-off recovered "
                      f"+{len(plan['remainder'])} chars "
                      f"in {int((time.monotonic() - t0) * 1000)} ms", flush=True)
            return joined
        except Exception as e:  # noqa: BLE001 — recovery never fails a request
            log.warning("[voice] cut-off recovery failed: %s: %s",
                        type(e).__name__, e)
            return wav

    def synth(persona: dict, text: str, emotion: str | None = None) -> bytes:
        """Blocking: one breeze utterance in this persona's voice. Returns
        proper WAV bytes. Raises _voice.TtsError subclasses (caller maps to
        HTTP). VS3: a suspect-short clip gets its unspoken remainder
        synthesised (no style hint) and appended — at most one recovery."""
        wav = breeze_call(persona, emotion,
                          lambda b, **kw: b.speech(text, **kw))
        return cutoff_recover(persona, text, emotion, wav)

    def synth_stream_open(persona: dict, text: str, emotion: str | None = None):
        """Blocking until breeze answers 200: the OPEN streaming response of
        the same request synth() makes (docs/VOICE_STREAM.md VS1). Same
        409-retry and clone-404 re-register behaviour, before any audio."""
        return breeze_call(persona, emotion,
                           lambda b, **kw: b.speech_stream(text, **kw))

    def tts_gate(persona: dict | None) -> JSONResponse | None:
        """503/409 gate shared by every audio-producing route, or None to go on."""
        if not str(str_or_empty(tts_settings().get("base_url"))).strip():
            return err(503, "TTS not configured")
        if not tts_settings().get("enabled"):
            return err(503, "TTS disabled in settings")
        if persona is not None and (persona.get("voice") or {}).get("mode") == "off":
            return err(409, "this persona's voice is off")
        return None

    def str_or_empty(value) -> str:
        return "" if value is None else str(value)

    def tts_error_response(e: Exception) -> JSONResponse:
        if isinstance(e, _voice.TtsUnreachable):
            return err(503, str(e))
        if isinstance(e, _voice.TtsBusy):
            return err(503, str(e))
        return err(502, f"{type(e).__name__}: {e}")

    def wav_response(wav: bytes) -> Response:
        return Response(wav, media_type="audio/wav")

    def stream_url_for(audio_url: str | None) -> str | None:
        """`audio_stream_url` for a /api/messages/{id}/audio url
        (docs/VOICE_STREAM.md VS1); null exactly when audio_url is null."""
        return f"{audio_url}/stream" if audio_url else None

    def audio_cache_path(name: str) -> Path:
        return audio_dir / name

    # single flight per audio cache name (docs/VOICE_STREAM.md VS1): one
    # lock-guarded dict per app (per data dir), so two hubs in one process
    # (tests) never share keys.
    audio_flights = _vstream.Flights()
    app.state.audio_flights = audio_flights

    # Voice cut-off recovery (docs/VOICE_STREAM.md VS3): ONE ASR client per
    # app, built from RIKO_ASR_URL / RIKO_ASR_KEY at startup (blank URL =
    # recovery off, clips cache as before). Tests swap in a fake via
    # app.state.asr_client.
    app.state.asr_client = _cutoff.AsrClient()

    def write_audio_cache(path: Path, wav: bytes) -> None:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(wav)
        tmp.replace(path)
        evict_audio_cache()

    def evict_audio_cache() -> None:
        """Keep data/audio under MAX_AUDIO_CACHE_BYTES, oldest files first."""
        try:
            files = sorted(audio_dir.glob("*.wav"), key=lambda f: f.stat().st_mtime)
        except OSError:
            return
        total = sum(f.stat().st_size for f in files)
        for f in files:
            if total <= MAX_AUDIO_CACHE_BYTES:
                break
            try:
                size = f.stat().st_size
                f.unlink()
                total -= size
            except OSError:
                pass

    def delete_message_audio(message_ids: list[int]) -> None:
        for mid in message_ids:
            for f in audio_dir.glob(f"{mid}-v*.wav"):
                f.unlink(missing_ok=True)

    def delete_persona_audio(persona_id: str) -> None:
        for f in audio_dir.glob(f"greeting-{persona_id}-v*.wav"):
            f.unlink(missing_ok=True)

    def default_speech_text(persona: dict) -> str:
        return str(persona.get("greeting") or "").strip() or PREVIEW_LINE

    # ── auth ────────────────────────────────────────────────────────────
    # A pure ASGI middleware, not @app.middleware("http"): Starlette's
    # BaseHTTPMiddleware turns an exception raised mid-body into a CLEAN
    # end of the chunked response, and /audio/stream (docs/VOICE_STREAM.md
    # VS1) must abort the connection on a truncated breeze stream so the
    # client never mistakes a partial clip for a whole one.
    class BearerAuth:
        def __init__(self, inner):
            self.inner = inner

        async def __call__(self, scope, receive, send):
            if scope["type"] == "http" and api_key:
                request = Request(scope)
                path = request.url.path
                if path.startswith("/api/") and path != "/api/health":
                    header = request.headers.get("authorization", "")
                    token = header[7:] if header.lower().startswith("bearer ") else ""
                    if not hmac.compare_digest(token, api_key):
                        await err(401, "invalid api key")(scope, receive, send)
                        return
            await self.inner(scope, receive, send)

    app.add_middleware(BearerAuth)

    # ── routes ──────────────────────────────────────────────────────────
    @app.get("/api/health")
    def health():
        # chat_port: the web chat listener (docs/WEBCHAT.md "The second
        # port"); the config page links to http://<its host>:<chat_port>/
        # — the HOST-facing port (RIKO_CHAT_PUBLIC_PORT), else the bind port
        shown = (chat_public_port or chat_port) if chat_port else None
        return {"ok": True, "version": HUB_VERSION,
                "chat_port": int(shown) if shown else None}

    @app.get("/api/state")
    def get_state():
        return state_object()

    @app.get("/api/personas")
    def get_personas():
        return [public_persona(p) for p in store.list_personas()]

    @app.post("/api/personas", status_code=201)
    async def post_persona(request: Request):
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        name = str(body.get("name") or "").strip()
        if not name:
            return err(422, "name is required")
        pid = slugify(name)
        if not pid:
            return err(422, "name must contain letters or digits to make an id")
        if store.persona_exists(pid):
            return err(409, f"persona '{pid}' already exists")
        keywords = [str(k).strip().lower() for k in (body.get("keywords") or []) if str(k).strip()]
        if pid not in keywords:
            keywords.insert(0, pid)
        appearance = str(body.get("appearance") or "")
        if len(appearance) > _body.MAX_APPEARANCE_CHARS:
            return err(422, f"appearance is over {_body.MAX_APPEARANCE_CHARS} characters")
        persona = store.add_persona(
            pid, name, keywords,
            str(body.get("system_prompt") or ""),
            str(body.get("greeting") or ""),
            str(body.get("tts_voice") or ""),
            emotes=body["emotes"] if "emotes" in body else True,
            appearance=appearance,
            embodied=body["embodied"] if "embodied" in body else True,
        )
        # docs/WEBCHAT.md: add_persona made its Main conversation
        conv_notify.changed(_conv.main_id(pid), "created")
        bump_state()
        return JSONResponse(public_persona(persona), status_code=201)

    def persona_or_404(persona_id: str):
        return store.get_persona(persona_id)

    @app.get("/api/personas/{persona_id}")
    def get_persona(persona_id: str):
        persona = persona_or_404(persona_id)
        return public_persona(persona) or err(404, f"no persona '{persona_id}'")

    @app.put("/api/personas/{persona_id}")
    async def put_persona(persona_id: str, request: Request):
        before = store.get_persona(persona_id)
        if not before:
            return err(404, f"no persona '{persona_id}'")
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        fields: dict = {}
        if "name" in body:
            name = str(body["name"] or "").strip()
            if not name:
                return err(422, "name must not be empty")
            fields["name"] = name
        for key in ("system_prompt", "greeting", "tts_voice"):
            if key in body:
                fields[key] = str(body[key] or "")
        if "emotes" in body:
            fields["emotes"] = bool(body["emotes"])
        if "appearance" in body:
            appearance = str(body["appearance"] or "")
            if len(appearance) > _body.MAX_APPEARANCE_CHARS:
                return err(422, f"appearance is over {_body.MAX_APPEARANCE_CHARS} characters")
            fields["appearance"] = appearance
        if "embodied" in body:
            fields["embodied"] = bool(body["embodied"])
        if "keywords" in body:
            if not isinstance(body["keywords"], list):
                return err(422, "keywords must be a list")
            fields["keywords"] = [str(k).strip().lower() for k in body["keywords"] if str(k).strip()]
        persona = store.update_persona(persona_id, fields) if fields else store.get_persona(persona_id)
        # The greeting is NOT part of the greeting-audio cache key (voice_version +
        # rules version): a cached clip was made from the OLD greeting (or the
        # preview line, when the greeting was still empty at first fetch) and would
        # be replayed forever on app start / persona switch. Drop it when the text
        # changes so the next GET synthesizes the current greeting (owner report:
        # Jahoda spoke the voice-preview line instead of her greeting).
        if "greeting" in fields and fields["greeting"] != (before.get("greeting") or ""):
            delete_persona_audio(persona_id)
        bump_state()
        return public_persona(persona)

    @app.delete("/api/personas/{persona_id}", status_code=204)
    def delete_persona(persona_id: str):
        if not store.persona_exists(persona_id):
            return err(404, f"no persona '{persona_id}'")
        remaining = [p["id"] for p in store.list_personas() if p["id"] != persona_id]
        if not remaining:
            return err(409, "cannot delete the last persona")
        was_active = store.active() == persona_id
        # every row the store drops: Main + the web chats on this persona
        message_ids = store.persona_message_ids(persona_id)
        doomed_convs = [c["id"] for c in store.list_conversations(limit=100000)
                        if c["persona"] == persona_id] + [
            c["id"] for c in store.list_conversations(archived=True, limit=100000)
            if c["persona"] == persona_id]
        # timers round: open timers die with the persona (docs/TIMERS.md)
        doomed_timers = store.find_open_timers(persona_id)
        fact_ids = store.delete_persona(persona_id)
        (avatars_dir / f"{persona_id}.vrm").unlink(missing_ok=True)
        wakeword_path(persona_id).unlink(missing_ok=True)
        wakeword_thr_path(persona_id).unlink(missing_ok=True)
        reference_path(persona_id).unlink(missing_ok=True)
        delete_message_audio(message_ids)
        delete_persona_audio(persona_id)
        # memory round: the persona's private notes died with it
        for fid in fact_ids:
            events.publish("memory_changed", id=fid, op="deleted")
        # timers round: their open timers died with it too
        for t in doomed_timers:
            _publish_cancelled(t, "persona_deleted")
        for cid in doomed_convs:
            att_files.remove_conversation(cid)   # WC3 uploads die too
            conv_notify.changed(cid, "deleted")
        if was_active:
            store.set_active(remaining[0])
        bump_state()
        return Response(status_code=204)

    def avatar_etag(persona: dict) -> str:
        return f'"{persona["id"]}-{persona["avatar_version"]}"'

    @app.get("/api/personas/{persona_id}/avatar")
    def get_avatar(persona_id: str, request: Request):
        persona = persona_or_404(persona_id)
        if not persona:
            return err(404, f"no persona '{persona_id}'")
        etag = avatar_etag(persona)
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        path = avatars_dir / f"{persona_id}.vrm"
        if not path.exists():
            path = DEFAULT_AVATAR
        if not path.exists():
            return err(404, "no avatar on this hub")
        return FileResponse(path, media_type="model/gltf-binary", headers={"ETag": etag})

    @app.put("/api/personas/{persona_id}/avatar")
    async def put_avatar(persona_id: str, file: UploadFile = File(...)):
        persona = persona_or_404(persona_id)
        if not persona:
            return err(404, f"no persona '{persona_id}'")
        data = await file.read(MAX_AVATAR_BYTES + 1)
        if len(data) > MAX_AVATAR_BYTES:
            return err(400, f"avatar is over {MAX_AVATAR_BYTES} bytes")
        if not data.startswith(GLTF_MAGIC):
            return err(400, "file is not a .vrm (missing glTF magic)")
        path = avatars_dir / f"{persona_id}.vrm"
        tmp = path.with_suffix(".vrm.tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        persona = store.bump_avatar(persona_id)
        bump_state()
        return public_persona(persona)

    # ── wake word head (docs/ANDROID.md A7): trained on eve's GPU by
    # tools/wakeword, uploaded here, pulled by the Android app. ETag is the
    # sha256 of the bytes, so the app can cache heads keyed by version. ──
    @app.get("/api/personas/{persona_id}/wakeword")
    def get_wakeword(persona_id: str, request: Request):
        persona = persona_or_404(persona_id)
        if not persona:
            return err(404, f"no persona '{persona_id}'")
        sha = wakeword_sha(persona_id)
        if sha is None:
            return err(404, "no wake word model for this persona")
        etag = f'"{sha}"'
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        return FileResponse(wakeword_path(persona_id),
                            media_type="application/octet-stream",
                            headers={"ETag": etag})

    @app.put("/api/personas/{persona_id}/wakeword")
    async def put_wakeword(persona_id: str, file: UploadFile = File(...),
                           threshold: str | None = Form(default=None)):
        """Admin upload (same bearer auth as the avatar upload). Replaces the
        head; the version/ETag is the content sha, so no DB bump is needed.
        A7b: optional `threshold` form field (float in (0,1)) travels with the
        head and appears in the persona JSON as wakeword.threshold; omitted =
        drop any previous threshold (fresh head = fresh threshold decision)."""
        persona = persona_or_404(persona_id)
        if not persona:
            return err(404, f"no persona '{persona_id}'")
        thr: float | None = None
        if threshold is not None and str(threshold).strip() != "":
            try:
                thr = float(threshold)
            except ValueError:
                return err(400, "threshold must be a number")
            if not 0.0 < thr < 1.0:
                return err(400, "threshold must be inside (0, 1)")
        data = await file.read(MAX_WAKWORD_BYTES + 1)
        if len(data) > MAX_WAKWORD_BYTES:
            return err(400, f"wake word model is over {MAX_WAKWORD_BYTES} bytes")
        if len(data) < 16 or not data.startswith(ONNX_FIRST_BYTE):
            return err(400, "file is not an ONNX model")
        path = wakeword_path(persona_id)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        thr_path = wakeword_thr_path(persona_id)
        if thr is None:
            thr_path.unlink(missing_ok=True)
        else:
            thr_path.write_text(f"{thr}")
        bump_state()
        return public_persona(store.get_persona(persona_id))

    @app.post("/api/active")
    async def post_active(request: Request):
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        raw_wanted = body.get("persona")
        wanted = normalize_switch_text(str(raw_wanted or ""))
        if not wanted:
            return err(400, "persona is required")
        target = persona_lookup().get(wanted)
        if not target:
            return err(404, f"no persona matches '{raw_wanted}'")
        if store.set_active(target):
            bump_state()
        return state_object()

    def history_persona(request: Request) -> str | None:
        pid = request.query_params.get("persona") or store.active()
        return pid if store.persona_exists(pid) else None

    @app.get("/api/history")
    def get_history(request: Request):
        pid = history_persona(request)
        if not pid:
            return err(404, "no such persona")
        try:
            after = max(0, int(request.query_params.get("after") or 0))
            before = int(request.query_params.get("before") or 0)
            limit = min(500, max(1, int(request.query_params.get("limit") or 50)))
        except ValueError:
            return err(400, "after, before and limit must be integers")
        if before > 0:
            messages = store.messages_before(pid, before, limit)
        else:
            messages = store.messages_after(pid, after, limit)
        # rows stored before the spoken-text round have speech ''; fill it so
        # clients doing their own TTS always get clean words, never a URL.
        for m in messages:
            if m["role"] == "assistant" and not m["speech"]:
                m["speech"] = _speech.speech_text(m["content"])
        return {"persona": pid, "messages": messages}

    @app.delete("/api/history", status_code=204)
    def delete_history(request: Request):
        pid = history_persona(request)
        if not pid:
            return err(404, "no such persona")
        delete_message_audio(store.message_ids(pid))  # cached audio goes too
        store.clear_messages(pid)
        bump_state()
        return Response(status_code=204)

    @app.post("/api/history/import")
    async def post_import(request: Request):
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        pid = str((body or {}).get("persona") or "") or store.active()
        if not store.persona_exists(pid):
            return err(404, f"no persona '{pid}'")
        messages = body.get("messages")
        if not isinstance(messages, list):
            return err(422, "messages must be a list")
        for m in messages:
            if not isinstance(m, dict) or m.get("role") not in ("user", "assistant") \
                    or not isinstance(m.get("content"), str):
                return err(422, 'each message needs role ("user"/"assistant") and content')
        if body.get("replace"):
            store.clear_messages(pid)
        for m in messages:
            store.add_message(pid, m["role"], m["content"], "import")
        if messages:
            bump_state()
        return {"imported": len(messages)}

    # ── per-message history edits (select + delete / save to memory) ───
    def publish_history_deleted(pid: str, ids: list[int]) -> None:
        events.publish("history_changed", persona=pid, ids=ids, op="deleted")
        bump_state()

    @app.delete("/api/history/{message_id}", status_code=204)
    def delete_history_message(message_id: int, request: Request):
        """Delete one stored message. ?persona= (default: the message's own)
        guards against removing another persona's row: mismatch → 404."""
        msg = store.get_message(message_id)
        if not msg:
            return err(404, f"no message {message_id}")
        wanted = request.query_params.get("persona")
        if wanted and wanted != msg["persona"]:
            return err(404, f"message {message_id} belongs to '{msg['persona']}'")
        delete_message_audio([message_id])  # cached audio goes with the row
        store.delete_messages([message_id])
        publish_history_deleted(msg["persona"], [message_id])
        return Response(status_code=204)

    @app.post("/api/history/delete")
    async def post_history_delete(request: Request):
        """Bulk delete: {persona?, ids: [...]}. persona defaults to the active
        one; ids of other personas (or already gone) are skipped and reported:
        {deleted: n, skipped: [ids]}. Takes the messages' cached audio too."""
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        pid = str(body.get("persona") or "") or store.active()
        if not store.persona_exists(pid):
            return err(404, f"no persona '{pid}'")
        raw_ids = body.get("ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            return err(422, "ids must be a non-empty list of message ids")
        wanted: list[int] = []
        for raw in raw_ids[:5000]:
            try:
                mid = int(raw)
            except (TypeError, ValueError):
                return err(422, "ids must be integers")
            if mid not in wanted:
                wanted.append(mid)
        deletable, skipped = [], []
        for mid in wanted:
            msg = store.get_message(mid)
            if not msg or msg["persona"] != pid:
                skipped.append(mid)  # missing, or another persona's row
            else:
                deletable.append(mid)
        if deletable:
            delete_message_audio(deletable)
            store.delete_messages(deletable)
            publish_history_deleted(pid, deletable)
        return {"deleted": len(deletable), "skipped": skipped}

    @app.post("/api/history/{message_id}/remember", status_code=201)
    async def post_history_remember(message_id: int, request: Request):
        """Save a message to long-term memory (the page's 'Add to memory'):
        {text?, scope?: 'persona'|'global'}. Default text = the message's own
        content clamped like any fact; default scope = persona (a private
        note about who was talking). Same dedup/budget path as POST
        /api/memory; the fact records source_message_id for provenance."""
        msg = store.get_message(message_id)
        if not msg:
            return err(404, f"no message {message_id}")
        # docs/WEBCHAT.md decision 3: a temporary chat never writes memory
        msg_conv = store.get_conversation(msg.get("conversation_id") or "")
        if msg_conv and msg_conv.get("temporary"):
            return err(409, "this message is in a temporary chat, which never "
                            "writes memory")
        try:
            body = await request.json()
        except Exception:
            body = {}
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        scope_kind = str(body.get("scope") or "persona")
        if scope_kind == "global":
            scope = "user"
        elif scope_kind == "persona":
            scope = f"persona:{msg['persona']}"
        else:
            return err(422, "scope must be 'persona' or 'global'")
        if not valid_fact_scope(scope):
            return err(422, f"no persona for scope '{scope}'")
        text = body.get("text")
        text = _memory.clamp_fact_text(
            msg["content"] if text is None or not str(text).strip() else text)
        if not text:
            return err(422, "message has no text to remember")
        fact, updated = store.upsert_fact(text, scope=scope,
                                          source_message_id=message_id)
        events.publish("memory_changed", id=fact["id"],
                       op="updated" if updated else "added")
        bump_state()
        return {**fact, "updated": updated}

    # ── timers (docs/TIMERS.md H) ───────────────────────────────────────
    # The set-turn captures what the fire-turn must run with: merged LLM
    # settings, memory settings, and the ids of the tools this turn offered.
    # Timers speak the hub's configured timezone (saved `timezone` setting →
    # TZ env → UTC).
    def create_timer(persona_id: str, prompt: str, time_raw, label: str,
                     cancel_on: list, snapshot: dict, asked: bool = False,
                     chain_depth: int = 0) -> dict:
        prompt = str(prompt or "").strip()
        if not prompt:
            raise ValueError("timer_error: 'prompt' is required")
        if len(prompt) > 4000:
            prompt = prompt[:4000]
        # chain guard (docs/TIMERS.md "Reviewer additions"): a timer created
        # during a fired timer's turn inherits the parent depth + 1 and is
        # refused past MAX_CHAIN_DEPTH, so chained reminders cannot run away.
        if chain_depth > _timers.MAX_CHAIN_DEPTH:
            raise ValueError(
                "timer_error: chain limit — this reminder has already "
                f"chained {_timers.MAX_CHAIN_DEPTH} timers; finish the chain "
                "instead of scheduling another")
        if store.open_timer_count() >= _timers.MAX_PENDING_TIMERS:
            raise ValueError(
                f"timer_error: at most {_timers.MAX_PENDING_TIMERS} pending "
                "timers — cancel one first")
        tz = effective_timezone()
        now_utc = datetime.now(timezone.utc)
        due = _timers.parse_timer_time(time_raw, now_utc)
        captured = dict(snapshot or {})
        if asked:
            captured["asked"] = True
        if chain_depth:
            captured["chain_depth"] = int(chain_depth)
        row = store.add_timer(persona_id=persona_id,
                              label=(label or _timers.label_from_prompt(prompt))[:80],
                              prompt=prompt,
                              due_at=due.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                              cancel_on=cancel_on, captured=captured)
        if row is None:
            raise RuntimeError("timer_error: could not store the timer")
        local = due if tz is None else due.astimezone(tz)
        row["due_at_local"] = _timers.to_local(due, tz)
        row["timezone"] = effective_timezone_name() if tz is not None else "UTC"
        row["local_time"] = local.strftime("%Y-%m-%d %H:%M")
        events.publish("timer_set", id=row["id"], label=row["label"],
                       persona_id=row["persona_id"], due_at=row["due_at"],
                       due_at_local=row["due_at_local"], cancel_on=row["cancel_on"],
                       asked=bool(asked), chain_depth=int(chain_depth))
        bump_state()
        return row

    def _publish_cancelled(row: dict, reason: str) -> None:
        events.publish("timer_cancelled", id=row["id"], label=row["label"],
                       persona_id=row["persona_id"], reason=reason)

    def cancel_timers_on_event(persona_id: str, event: str, reason: str,
                               conversation_id: str | None = None) -> list:
        """cancel_on hook: cancel this persona's open timers listening for
        `event` (claimed-but-unfired rows count — the scheduler skips them
        after it wins the persona lock). Only timers of the conversation
        the event happened in (default: the persona's Main chat,
        docs/WEBCHAT.md) — a web chat message never cancels a Main timer."""
        cid = conversation_id or _conv.main_id(persona_id)
        rows = store.cancel_timer_rows(
            [t["id"] for t in store.find_open_timers(persona_id, event)
             if timer_conversation(t) == cid])
        for row in rows:
            _publish_cancelled(row, reason)
        if rows:
            bump_state()
        return rows

    def cancel_timer_for_persona(persona_id: str, tid, label: str) -> dict:
        """cancel_timer tool + DELETE route core: id wins over label; label
        matches exact (case-insensitive) first, then substring."""
        rows = store.find_open_timers(persona_id)
        if tid not in (None, ""):
            try:
                tid_i = int(tid)
            except (TypeError, ValueError):
                return {"error": "timer_error: id must be a number"}
            row = next((r for r in rows if r["id"] == tid_i), None)
            if row is None:
                return {"error": f"timer_error: no open timer with id {tid_i}"}
        else:
            lab = (label or "").strip().lower()
            matches = [r for r in rows if r["label"].lower() == lab] \
                or [r for r in rows if lab and lab in r["label"].lower()]
            if not matches:
                return {"error": f"timer_error: no open timer labelled {label!r}"}
            if len(matches) > 1:
                return {"error": "timer_error: several open timers match that "
                                 "label — cancel by id",
                        "candidates": [{"id": m["id"], "label": m["label"]}
                                       for m in matches]}
            row = matches[0]
        done = store.cancel_timer_rows([row["id"]])
        for r in done:
            _publish_cancelled(r, "tool")
        if done:
            bump_state()
            return {"cancelled": row["id"], "label": row["label"]}
        return {"error": f"timer_error: timer {row['id']} is no longer open"}

    timers_api = {"create": create_timer, "cancel": cancel_timer_for_persona,
                  "timezone": effective_timezone_name,
                  "local": due_at_local_from_utc_str}

    def build_turn_specs(pid: str, tools_cfg: dict, mem_cfg: dict,
                         timer: dict | None = None, client_source: str = "",
                         captures: dict | None = None,
                         gate_texts: list[str] | None = None,
                         gate_record: bool = True,
                         hub_only: bool = False,
                         memory_writes_ok: bool = True) -> tuple[list, list, dict]:
        """The tools ONE turn offers: hub built-ins + memory/animation/timer/
        music/reading packs + online client tools + MCP tools, minus anything
        the permission table says `never` (docs/ROUNDS.md) and minus any MCP
        pack the gate says this turn is not about (docs/API.md "Tool-pack
        gating"). Extracted from run_chat_turn so POST /api/chat/prewarm and
        GET /api/prompt/breakdown build the EXACT list the next real turn
        sends (docs/API.md "Chat prewarm"). `captures` is the real turn's
        per-turn wiring (its memory_writes list, timer turn_timers_api/
        timer_capture, anim_capture); without it throwaways are built — a
        warm-up never executes a tool. Client tools are scoped to the
        requesting client by `client_source` (docs/API.md "Chat").
        `gate_texts` is the newest user message + the last user messages the
        pack-relevance match reads (empty = ungated base set, what the
        prewarm sends); `gate_record=False` reads the sticky window without
        consuming it (prewarm/breakdown). Web chat (docs/WEBCHAT.md):
        `hub_only` drops every client tool (the requester is a browser);
        `memory_writes_ok=False` (temporary chat) drops remember/forget_fact.
        Returns (specs, offered_names, captures)."""
        caps = dict(captures or {})
        caps.setdefault("memory_writes", [])
        caps.setdefault("anim_capture", {})
        caps.setdefault("timer_capture", {"tool_ids": []})
        caps.setdefault("gated_out", set())
        caps.setdefault("gate_report", [])
        caps.setdefault("turn_timers_api",
                        dict(timers_api, create=lambda **kw: None))
        memory_writes = caps["memory_writes"]
        anim_capture = caps["anim_capture"]
        timer_capture = caps["timer_capture"]
        turn_timers_api = caps["turn_timers_api"]
        captured = (timer or {}).get("captured") or {}
        specs: list = []
        by_name: dict = {}
        # TF2-FORGE: propose_tool wiring (tools-off turns keep both empty)
        forge_propose = None
        if tools_cfg.get("enabled"):
            permissions = tools_cfg.get("permissions") or {}
            hub_specs = build_hub_specs(
                tools_cfg,
                location_ctx={"resolve": resolve_location,
                              "label_name": location_label_name})
            # memory round (docs/WALK_MEMORY.md M): remember/recall/
            # forget_fact ride the tool loop, default permission always,
            # and vanish when memory or tools are off
            if mem_cfg.get("enabled"):
                hub_specs += build_memory_specs(
                    store, events, pid, memory_writes,
                    auto_remember=bool(mem_cfg.get("auto_remember", True)),
                    embed=embed_fact_now)
            # timers round (docs/TIMERS.md H): timer / list_timers /
            # cancel_timer, same per-turn build as the memory tools.
            # timer_capture is filled in once the turn's offered tool ids
            # are known; a timer set during this turn stores it as `captured`.
            # turn_timers_api also records creations for the fallback.
            hub_specs += _anim_tools.build_animation_specs(
                store, pid,
                {"sha": lambda: anim_sha(pid),
                 "auto_keep": lambda: bool(
                     animations_settings().get("auto_keep"))},
                anim_capture, events=events, motion=motion)
            hub_specs += _timers.build_timer_specs(store, pid, turn_timers_api,
                                                   lambda: timer_capture)
            # music phase 1 (docs/SPOTIFY_NOTES.md): the spotify_* player
            # tools ride the same per-turn build; they are LISTED while the
            # tools are on but only OFFERED once Spotify is configured
            # (ToolSpec.available -> toolloop/tool_prompt filtering).
            hub_specs += build_spotify_specs(spotify_hub, tools_cfg,
                                             music_assistant=music_assistant,
                                             tidal=tidal_hub)
            # TIDAL (docs/ANDROID.md T1): listed while tools are on, only
            # OFFERED once the app credentials are in the hub's .env;
            # tidal_play hands off to the client tool tidal_play_local
            hub_specs += build_tidal_specs(tidal_hub, tools_cfg,
                                           clients_hub,
                                           music_assistant=music_assistant)
            # read-aloud round (docs/READ_ALOUD.md): reading_list reads the
            # hub's own owner-wide bookmark store; the read/session tools
            # live on the desktop client
            hub_specs += _reading_tools.build_reading_specs(store)
            hub_local = [s for s in hub_specs
                         if permission_for(s.name, "hub", s.risk,
                                           permissions) != "never"]
            if not memory_writes_ok:
                hub_local = [s for s in hub_local
                             if s.name not in _conv.MEMORY_WRITE_TOOLS]
            client_local = [] if hub_only else [
                s for s in clients_hub.online_tool_specs(client_source)
                if permission_for(s.name, "client", s.risk,
                                  permissions) != "never"]
            # MCP tools (R2-M): mcp_<server>__<tool>, the manager's
            # per-server tool_permissions override beats the map, the
            # per-server default_permission beats the risk fallback.
            # Tool-pack gating (hub/tool_gate.py, owner decision "only get
            # those tools when my message is about them, but keep home
            # assistant"): `relevant` packs (default for proxmox/opnsense/
            # linux) are offered only when a recent message matches their
            # vocab or the sticky window still covers them; `always` packs
            # (homeassistant, unknown/new servers) stay on every turn.
            mcp_specs = [s for s in mcp_manager.tool_specs()
                         if permission_for(s.name, "mcp", s.risk, permissions,
                                           s.permission_override,
                                           s.permission_default) != "never"]
            # HA1: expose=meta servers contribute the compact hub meta-tools
            # instead of their raw schemas (hub/ha_meta.py). They carry
            # .server='homeassistant', so pack gating, breakdown attribution
            # and the refusal nudge treat them as the Home Assistant pack;
            # every dispatch rides the MCP connection, so HA's Assist
            # exposure stays the permission model.
            mcp_specs += [s for s in _ha_meta.build_meta_specs(
                              mcp_manager, mcp_servers())
                          if permission_for(s.name, "mcp", s.risk, permissions,
                                            s.permission_override,
                                            s.permission_default) != "never"]
            # TF2-FORGE hook (docs/TOOL_FORGE.md "Hub side"): forge pack
            # tools whose schema breaks the manifest caps (description >160,
            # >6 params, schema >600 chars) are NOT offered — the Forge tab
            # shows why — and the rest get their results capped at
            # min(manifest.max_output_chars, 2000) before the CB2 shaper.
            mcp_specs = forge.filter_specs(mcp_specs)
            entries = _tool_gate.pack_entries(
                mcp_servers(), mcp_specs, mcp_manager.tool_names_by_server(),
                # TF2-FORGE hook: the live manifests' keywords join the pack
                # trigger vocab (docs/TOOL_FORGE.md: self-made tools are
                # found via manifest keywords / semantic floor / find_tools).
                extra_vocab=list(homelab.host_aliases)
                + forge.keywords_snapshot())
            # LAT2: the niche hub tool GROUPS (music/reading/animation/web)
            # go through the SAME gate as the MCP packs, so a "what time is
            # it" turn pays for the core only and both gates share one
            # per-turn counter + sticky window. Only HUB tool specs are
            # classified — CLIENT tools (say/emote/expression, desktop_*,
            # read_aloud, spotify/tidal handoffs) are the persona's own body
            # and are offered every turn: the pre-acts ("Pause." while a
            # book is open, a fired timer starting music) carry no trigger
            # vocab and prewarm sends no text at all, so any client-side
            # gating silently breaks those flows.
            groups: dict[str, list] = {}
            core_specs: list = []
            for s in hub_local:
                g = _tool_gate.hub_group_for(s.name)
                if g:
                    groups.setdefault(g, []).append(s)
                else:
                    core_specs.append(s)
            # deterministic core order: HUB_CORE_TOOLS first, then whatever
            # else is core (client tools) in build order
            core_keys = _tool_gate.HUB_CORE_TOOLS
            core_hub = sorted((s for s in core_specs if s.name in core_keys),
                              key=lambda s: core_keys.index(s.name))
            core_ids = {id(s) for s in core_hub}
            core_rest = [s for s in core_specs if id(s) not in core_ids]
            group_entries = _tool_gate.hub_group_entries(
                {g: [s.name for s in lst] for g, lst in groups.items()})
            gate = pack_gate.decide(pid, group_entries + entries,
                                    gate_texts or [], record=gate_record)
            gated_names = gate.gated_names
            # a FIRED TIMER carries the set-turn's captured tool ids but no
            # user text to judge (docs/TIMERS.md): those ids are NOT gated
            # out for this turn — the placement below offers their groups
            # and the toolloop must execute them (gate_report still shows
            # the relevance decision).
            captured_ids = (set(captured.get("tool_ids") or [])
                            if captured.get("tool_ids") is not None else set())
            caps["gated_out"] = set(gated_names) - captured_ids
            caps["gate_report"] = gate.report
            # CACHE-ORDER rule (docs/API.md "Prompt cache layout"): the
            # ALWAYS set leads — core hub tools, core client tools, always
            # MCP packs — then gated hub groups and gated MCP packs are
            # APPENDED at the end, so a turn that adds a group still shares
            # the cached prefix up to the base set and the prewarm's array
            # is a leading slice of the next turn's array. A FIRED TIMER
            # offers the groups/packs containing its captured ids (computed
            # above); the final `captured.tool_ids` filter then narrows to
            # exactly what the set-turn had (docs/TIMERS.md).
            by_name = {s.name: s for s in hub_local + client_local + mcp_specs}
            # TF2-FORGE hook: propose_tool costs 0 always-on bytes — its spec
            # never enters the tools array; it rides the turn's OFFERABLE set
            # and the find_tools no-match hook appends it mid-turn. forge_meta
            # is the name -> {description, parameters} map of EVERY tool this
            # turn can see (hub groups, MCP packs, forge pack, this client):
            # the proposal executor ranks the need against all of them.
            forge_meta: dict[str, dict] = {}
            forge_propose = (_forge_tools.build_propose_spec(
                forge, pid, forge_meta) if forge.configured else None)
            specs = core_hub + core_rest
            for e in entries:                    # always packs, config order
                if e.gating == "always" and e.server in gate.offered:
                    specs += [by_name[n] for n in e.names if n in by_name]
            for e in group_entries:              # offered groups, fixed order
                if e.server in gate.offered or captured_ids & set(e.names):
                    specs += [by_name[n] for n in e.names if n in by_name]
            for e in entries:                    # offered gated packs
                if e.gating != "always" and (e.server in gate.offered
                                             or captured_ids & set(e.names)):
                    specs += [by_name[n] for n in e.names if n in by_name]
            placed = {s.name for s in specs}
            specs += [s for s in mcp_specs if s.name not in placed
                      and s.name not in gated_names]   # unclassified: keep
            # HA1-PREWARM: online CLIENT tools ride the END of the array
            # (they used to sit in the always-core block). They are the only
            # per-source scope in the offer, so keeping them out of the
            # array's leading bytes makes a source-less prewarm still share
            # the whole core prefix with the scoped real turn, and the same
            # source/client still yields a byte-identical array.
            specs += [s for s in client_local if s.name not in placed]
            if captured.get("tool_ids") is not None:
                # fired timer: only the tools the set-turn had offered
                allowed = set(captured["tool_ids"])
                specs = [s for s in specs if s.name in allowed]
        if timer is not None and not timers_settings().get("allow_chaining"):
            # chain guard (docs/TIMERS.md "Reviewer additions"): a fired
            # timer's turn answers, it does not schedule — the `timer` tool
            # stays off the offer unless the owner enabled
            # timers.allow_chaining (list_timers/cancel_timer remain)
            specs = [s for s in specs if s.name != "timer"]
        offered_names = [s.name for s in specs if s.available]
        timer_capture["tool_ids"] = list(offered_names)
        # find_tools dispatch fix: the REAL (executable) specs of every
        # gated-out tool, so a name find_tools offers mid-turn is added to
        # the toolloop's dispatch map, not just to the offered schema list
        # (a schema-only shim made every such call "unknown tool"). Same
        # filters as the offer: permission != never, client tools only for
        # this client, memory writes off in temporary chats, and the timer
        # chain guard still holds on a fired timer's turn.
        offerable: dict = {}
        if by_name:
            placed_now = {s.name for s in specs}
            for n in caps["gated_out"]:
                s = by_name.get(n)
                if s is None or n in placed_now:
                    continue
                if timer is not None and n == "timer" and \
                        not timers_settings().get("allow_chaining"):
                    continue
                offerable[n] = s
        caps["offerable_specs"] = offerable
        if forge_propose is not None and timer is None \
                and str(client_source or "").lower() not in (
                    "timer", "timer_webchat"):
            # TF2-FORGE hook: the ONE sanctioned offer path for propose_tool
            # (find_tools no-match, append-only, END of the array). Not on
            # timer-fired turns and not on turns whose source is not a
            # person — the chain guard, same shape as the `timer` guard.
            # MUTATE forge_meta (the spec's closure), never rebind it.
            for _s in by_name.values():
                if getattr(_s, "available", True):
                    forge_meta[_s.name] = {
                        "description": str(getattr(_s, "description", "")
                                           or ""),
                        "parameters": getattr(_s, "parameters", None)
                        or {"type": "object", "properties": {}}}
            caps["forge_propose"] = True
            offerable[_forge_tools.PROPOSE_TOOL_NAME] = forge_propose
        return specs, offered_names, caps

    def build_stable_system(persona: dict, offered_names: list[str],
                            client_names: list[str] | None = None
                            ) -> list[tuple[str, str]]:
        """The STABLE system-prompt blocks (label, text) in order — the
        cacheable prefix every chat prompt leads with (docs/API.md
        "Prompt cache layout"): persona prompt, emote rules, appearance,
        tool-usage rules (NO clock text — the date/time lines moved to the
        volatile time_prompt so the prefix survives across minutes), MCP
        server prompts, the homelab pack line and the owner's location.
        Everything volatile (body/presence block, per-message hints, the
        memory block, pre-act/prefetch results, the clock) rides its own
        system message AFTER the history, built in run_chat_turn.
        POST /api/chat/prewarm sends exactly these parts + history + the
        same tools array, so a real turn hits the server's prefix cache."""
        parts: list[tuple[str, str]] = [("persona", persona["system_prompt"])]
        if persona.get("emotes"):
            parts.append(("emotes", _emotion.PROMPT_RULE))
        appearance = str(persona.get("appearance") or "").strip()
        if appearance:
            parts.append(("appearance", _body.appearance_prompt(appearance)))
        # HA1-PREWARM: client tool names are DEVICE-scoped and must not
        # enter the cached prefix (a source-less prewarm vs a scoped turn
        # diverged here and cost the whole first cache block); they ride the
        # volatile client_tools_prompt block in run_chat_turn instead.
        client_set = set(client_names or [])
        hub_offered = [n for n in offered_names if n not in client_set]
        if offered_names:
            parts.append(("tools_rules", tools_prompt(hub_offered)))
            # MCP Prompts (docs/API.md): server-provided instructions
            # (e.g. HA Assist's) + the HA speech hint
            mcp_notes = mcp_manager.prompt_notes(offered_names)
            if mcp_notes:
                parts.append(("mcp_prompts", mcp_notes))
            # Homelab (docs/HOMELAB.md Part B): one short block while a
            # riko-ops MCP server is on offer; host aliases are names only
            homelab_notes = homelab.prompt_block(offered_names)
            if homelab_notes:
                parts.append(("homelab", homelab_notes))
        # weather round (docs/API.md "Weather"): one line naming the owner's
        # place, whether or not tools are on — it also grounds time and
        # local questions.
        turn_loc = resolve_location()
        if turn_loc and str(turn_loc.get("name") or "").strip():
            parts.append(("location", _weather.location_prompt(turn_loc)))
        # TF2-FORGE hook: AT MOST one short stable line, only while forge is
        # configured (docs/TOOL_FORGE.md; <=120 chars, byte-stable forever,
        # pinned by tests/test_hub_tool_budget.py).
        if forge.configured:
            parts.append(("forge", _forge.PROMPT_LINE))
        return parts

    def timer_conversation(timer: dict) -> str:
        """The conversation a timer fires into: the web chat it was set in
        (captured.conversation_id, docs/WEBCHAT.md), else its persona's
        Main chat."""
        cid = str(((timer.get("captured") or {}).get("conversation_id")) or "")
        return cid or _conv.main_id(timer["persona_id"])

    def timer_lock_for(timer: dict) -> threading.Lock:
        return conv_lock_for(timer_conversation(timer), timer["persona_id"])

    def fire_timer_turn(timer: dict) -> dict:
        """Scheduler callback: run the timer prompt as a normal chat turn
        (emotion, actions, speech, audio, memory and tools all apply), under
        the conversation lock the scheduler already holds (timer_lock_for:
        the persona lock for Main-chat timers). A timer set inside a web
        chat fires into THAT chat, with the chat's current persona."""
        cid = timer_conversation(timer)
        conv = None
        pid = timer["persona_id"]
        if not _conv.is_main(cid):
            conv = store.get_conversation(cid)
            if conv is None:   # the chat was deleted: nowhere to fire into
                raise TimerPermanent(f"conversation '{cid}' is gone")
            pid = conv["persona"]
        kind, *rest = run_chat_turn(pid, timer["prompt"],
                                    "timer", True, False, timer=timer,
                                    conv=conv)
        if kind == "err":
            code, detail = rest
            if code == 404:  # persona vanished — retrying cannot help
                raise TimerPermanent(str(detail))
            raise RuntimeError(f"HTTP {code}: {detail}")
        data = rest[0]
        return {"message_id": data["message_ids"][-1], "reply": data["reply"],
                "speech": data["speech"], "emotion": data["emotion"],
                "actions": data["actions"], "audio_url": data["audio_url"],
                "audio_stream_url": data.get("audio_stream_url")}

    def run_chat_turn(pid: str, text: str, source: str, speak: bool,
                      voice_flag: bool, timer: dict | None = None,
                      speak_client: bool = False, conv: dict | None = None,
                      stream=None, attachments: list | None = None,
                      reuse_user: dict | None = None):
        """One normal chat turn for persona `pid` — the shared body of
        POST /api/chat and of fired timers (docs/TIMERS.md: same path, so a
        timer turn gets emotion, actions, speech, audio_url, memory and
        tools). A timer turn runs with the SET-turn's captured settings and
        tool ids and must not be cancelled by its own user message (the
        cancel hook lives in post_chat, not here). Caller holds
        persona_lock_for(pid). `speak_client: true` says the requester will
        speak the reply itself (POST /api/chat body field): spotify_play
        then DEFERS its start to after her speech
        (docs/SOLOIST.md 'Music starts after her announcement').
        Returns ("ok", data) | ("err", code, detail).

        Web chat (docs/WEBCHAT.md, round WC1): `conv` is the conversation
        the turn runs in (None = the persona's Main chat — every pre-WC1
        caller). Its history, episode window, stored rows and turn events
        are scoped to it; a non-Main chat or a `webchat` source gets hub
        tools only (no client tools, no body block); a temporary chat gets
        no memory write tools. `stream` is the SSE hook
        (hub.conversations.TurnStream): token deltas, tool events, and the
        client-disconnect cancel that stores the partial reply + marker.

        WC3: `attachments` are this message's uploads ({id,name,kind,mime,
        size}, already validated): text inlined and images as image_url
        parts on THIS turn only; later history sees placeholders
        (hub/attachments.py). `reuse_user` is an already-stored user row
        (regenerate): the turn reruns on it — no new user row, and history
        stops before it.
        """
        persona = store.get_persona(pid)
        if not persona:
            return ("err", 404, f"no persona '{pid}'")
        cid = (conv or {}).get("id") or _conv.main_id(pid)
        conv_main = _conv.is_main(cid)
        conv_temporary = bool((conv or {}).get("temporary"))
        # the requester is a browser (or a timer firing into a web chat):
        # hub tools only, never a desktop/Show client tool or body block
        hub_only = (str(source or "") == _conv.SOURCE_WEBCHAT) or not conv_main
        captured = (timer or {}).get("captured") or {}
        settings = captured.get("settings") or llm_settings()
        if not settings.get("base_url"):
            return ("err", 503, "LLM not configured")
        # HA1: a warm-up for this persona still prefilling means going to
        # the LLM NOW races it and BOTH miss the prompt cache (live
        # 2026-11-30: warm finished 15:51:08, the turn that started
        # 15:51:01 paid cached_tokens=0, ttft 26.8s). Wait it out (bounded)
        # so the turn leads with the prefix the warm just built.
        await_prewarm(pid if conv_main else "conv:" + cid)

        # docs/TIMERS.md "Reviewer additions": per-turn creation trace (the
        # asked-for fallback must tell "the model set one" from "she only
        # claimed one", and the timers_set result field lists both).
        turn_created: list = []
        # chain guard: a timer created during a fired timer's turn inherits
        # the parent's chain_depth + 1 (create_timer refuses past the cap)
        parent_depth = int(captured.get("chain_depth") or 0) if timer else 0

        def create_for_turn(**kw):
            row = create_timer(**kw,
                               chain_depth=(parent_depth + 1 if timer else 0))
            turn_created.append(row)
            return row

        turn_timers_api = dict(timers_api, create=create_for_turn)
        # the asked-for matcher never runs on a timer-fired turn: its "user"
        # message is the timer's own prompt, not a fresh ask
        asked_timer = None
        if timer is None:
            asked_timer = _timers.detect_timer_request(
                text, now=datetime.now(timezone.utc),
                tz_name=effective_timezone_name())

        # offered tools: hub built-ins + online client tools, minus anything
        # the permission table says `never` (docs/ROUNDS.md) — built by
        # build_turn_specs, the SAME builder POST /api/chat/prewarm uses for
        # its warm-up payload, so both turns offer identical tools. Client
        # tools are scoped to the requesting client via `source`
        # (docs/API.md "Chat").
        tools_cfg = tools_settings()
        mem_cfg = captured.get("memory") or memory_settings()
        memory_writes: list = []
        turn_tool_ids: list = []
        timer_capture: dict = {"settings": settings, "memory": mem_cfg,
                               "tool_ids": []}
        if not conv_main:
            # a timer set in a web chat fires back into it (docs/WEBCHAT.md)
            timer_capture["conversation_id"] = cid
        # create_animation drops its preview play action here (server adds
        # it to the reply's actions — docs/SELF_ANIMATION.md)
        anim_capture: dict = {}
        # history loads BEFORE the tool build (pack gating round TG1): the
        # MCP tool-pack relevance match reads this message + the last two
        # user messages (hub/tool_gate.py), and the pre-select below needs
        # the previous user message anyway.
        max_history = int(settings.get("max_history") or 40)
        if reuse_user is not None:
            # regenerate: history = everything BEFORE the reused user row
            history = [m for m in store.messages_before(
                pid, int(reuse_user["id"]), max_history, conversation_id=cid)]
        else:
            history = store.recent_messages(pid, max_history,
                                            conversation_id=cid)
        # WC3: earlier uploads are '[attached: name]' placeholders (text
        # keeps 2,000 chars) — never the bytes again (docs/WEBCHAT.md)
        history = [_att.view_message(m, att_files) for m in history]
        turn_atts = [_att.meta(a) for a in (attachments or [])]
        gate_texts: list[str] = []
        if timer is None:
            gate_texts.append(str(text or ""))
            for m in reversed(history):
                if len(gate_texts) >= 3:
                    break
                if m.get("role") == "user":
                    gate_texts.append(str(m.get("content") or ""))
        specs, offered_names, turn_caps = build_turn_specs(
            pid, tools_cfg, mem_cfg, timer=timer,
            client_source=str(source or ""),
            captures={"memory_writes": memory_writes,
                      "anim_capture": anim_capture,
                      "timer_capture": timer_capture,
                      "turn_timers_api": turn_timers_api},
            gate_texts=gate_texts, gate_record=timer is None,
            hub_only=hub_only, memory_writes_ok=not conv_temporary)
        turn_tool_ids.extend(offered_names)
        # HA1-PREWARM: the device-scoped client tool names — excluded from
        # the stable tools_rules block, enumerated in the volatile block
        # below so a device switch cannot poison the cached prefix.
        client_offered = [s.name for s in specs
                          if getattr(s, "source", "") == "client"]

        # ── prompt layout (docs/API.md "Prompt cache layout") ──────────
        # messages[0] = the STABLE blocks only (persona, emotes, appearance,
        # tool rules, MCP prompts, homelab, location) — build_stable_system,
        # the same function prewarm warms with. Everything volatile (body /
        # presence block, per-message hints, the memory block, pre-act /
        # pre-fetch results, the clock) rides a SECOND system message AFTER
        # the history, so consecutive turns share the longest byte-identical
        # prefix and the LLM server's content-hashed prefix cache hits.
        stable = [t for _label, t in build_stable_system(
            persona, offered_names, client_offered)]
        volatile: list[str] = []
        if client_offered:
            volatile.append(client_tools_prompt(client_offered))
        # round T2 (docs/ANDROID.md): the asking device's default music
        # service — device-scoped text, so it rides the VOLATILE block, never
        # the cached stable prefix (docs/API.md "Prompt cache layout").
        # MA1: a client whose TIDAL plays through its Music Assistant
        # player (no tidal_play_local) counts as a TIDAL player here too
        # MA6a: with an MA player, music_default ('tidal' or 'spotify')
        # collapses to Music Assistant (one line naming both services)
        _md_names = list(offered_names or [])
        _md_ma = bool(music_assistant.source_has_player(str(source or ""))
                      and music_assistant.available_cached())
        if _md_ma:
            _md_names.append("music_assistant__tidal_play_local")
        _md = music_default_prompt(clients_hub.client_prefs(str(source or "")),
                                   _md_names, music_assistant=_md_ma)
        if _md:
            volatile.append(_md)
        # docs/BODY.md: the body block only when an embodied client is online
        # AND the persona is embodied; the appearance line always (text-only
        # chats can describe her too) — that one is stable, see above.
        # web chat: the browser has no body (docs/WEBCHAT.md "Client tools")
        body_actions = [] if hub_only else clients_hub.body_actions()
        # Custom animations on the model the clients are wearing
        # (docs/SELF_ANIMATION.md): [act:<name>] tags resolve against every
        # playable name (kept + draft — a draft only plays when asked), in
        # the store's playback-priority order (kept first, newest first).
        custom_rows = store.list_animations(pid, anim_sha(pid))
        custom_playable = [r["name"] for r in custom_rows]
        custom_moves = sorted(r["name"] for r in custom_rows
                              if r["status"] == "kept")
        custom_drafts = sorted(r["name"] for r in custom_rows
                               if r["status"] != "kept")
        # history loads early (round M3): the full-body-move pre-select
        # below needs the PREVIOUS user message + the last assistant turn's
        # tools to carry a move request across a bare 'yes please!'
        # history already loaded above (before build_turn_specs, for the
        # pack-relevance match); the pre-select below reuses it: the move
        # request must carry across a bare 'yes please!'
        last_assistant = next((m for m in reversed(history)
                               if m.get("role") == "assistant"), None)
        # full-body / turning move request (docs/SELF_ANIMATION.md M3):
        # 'can you do a spin for me?' on THIS message, or a short yes that
        # confirms a move request the previous user message made and no
        # animation tool has answered yet (the real flow is two turns).
        turn_ask: str | None = None
        turn_ask_text = ""
        if timer is None:
            turn_ask = _intents.detect_full_body_move_request(text)
            turn_ask_text = text
            if turn_ask is None and _intents.detect_move_confirm(text):
                prev_user = next((str(m.get("content") or "")
                                  for m in reversed(history)
                                  if m.get("role") == "user"), "")
                if any(isinstance(t, dict)
                       and str(t.get("tool") or "").lower()
                       in ("create_animation", "generate_animation",
                           "keep_animation", "delete_animation")
                       for t in ((last_assistant or {}).get(
                           "tools_used") or [])):
                    prev_user = ""  # she already answered the ask with a tool
                prev_cand = _intents.detect_full_body_move_request(prev_user)
                if prev_cand:
                    turn_ask, turn_ask_text = prev_cand, prev_user
        turn_preselect = bool(turn_ask and "generate_animation"
                              in offered_names)
        if persona.get("embodied", True) and body_actions:
            volatile.append(_body.body_prompt(
                body_actions, custom_actions=custom_moves,
                draft_actions=custom_drafts))
            # one-line nudge when this very message asks for a gesture:
            # cheap and raises tag compliance. An asked-for CUSTOM move
            # (kept or draft, matched by name words) gets the same nudge;
            # a built-in request wins when both match.
            asked_for = _body.detect_action_request(text, body_actions)
            if asked_for:
                volatile.append(_body.request_hint(asked_for))
            elif not turn_preselect:
                asked_custom = _body.detect_custom_request(
                    text, custom_playable)
                if asked_custom:
                    volatile.append(_body.custom_request_hint(asked_custom))
        # pre-select generate_animation for a matched full-body/turning
        # move request (docs/SELF_ANIMATION.md round M3): the hint carries
        # the owner's words and names the keyframe trap; the model still
        # calls the tool itself (the hub does not act for her). Without a
        # healthy motion service the tool is not offered and normal
        # conversation continues — the create_animation tool error catches
        # keyframe fakes anyway.
        if turn_preselect:
            volatile.append(_intents.turn_move_hint(turn_ask_text))
        # docs/TIMERS.md "Reviewer additions": the user message clearly asks
        # for a timer — nudge her to call the tool, not just talk about it
        # (same trick as the body request hint).
        if asked_timer:
            volatile.append(_timers.request_hint(asked_timer))
        if voice_flag:  # speech-recognised turn: never comment on misheard names
            volatile.append(voice_prompt(
                [p["name"] for p in store.list_personas()]))
        # memory round M2 (docs/CONVERSATION_MEMORY.md + docs/API.md
        # "Prompt cache layout"): the STABLE half of memory — pinned facts +
        # the memory instruction — joins the byte-stable PREFIX (prewarm
        # replays it verbatim, see build_prefix_payload); query-relevant
        # facts and past-episode lines reach the turn through the volatile
        # recall block assembled at the request-builder seam below, so the
        # cached prefix does not move when the owner's question changes. The
        # pinned block is present even when the tool loop is off (facts stay
        # useful as notes); the memory tools only exist while tools are on.
        memory_facts: list = []
        if mem_cfg.get("enabled"):
            block, memory_facts = pinned_memory_block(
                pid, mem_cfg, any(s.name == "remember" for s in specs))
            if block:
                stable.append(block)
                store.touch_facts([f["id"] for f in memory_facts])

        # the owner's place for this turn (the stable location line lives in
        # build_stable_system; the pre-fetch needs the resolved dict itself)
        turn_loc = resolve_location()
        # weather pre-fetch (docs/API.md "Weather pre-fetch"): the message
        # asks about the weather, so the hub calls the weather tool itself
        # BEFORE the model and injects the result. The answer becomes one
        # LLM round-trip and cannot be invented from memory; the chip and
        # the tool log still show the fetch (labelled, auto). Skipped when
        # the owner set weather to permission `never`. On failure the turn
        # falls back to the normal tool path plus a hint.
        wx_ask = _intents.detect_weather_request(text)
        wx_prefetch: dict | None = None
        wx_used: dict | None = None
        # permission `never` (weather not offered while tools are on) means
        # the owner does not want weather fetched; with tools off entirely
        # the pre-fetch is the hub's own answer grounding, so it runs
        if wx_ask and (not tools_cfg.get("enabled")
                       or "weather" in offered_names):
            place_ask = str(wx_ask.get("place") or "").strip()
            label = (f"checking the weather in "
                     f"{place_ask or location_label_name() or 'their area'}")
            have_place = bool(place_ask
                              or (turn_loc and turn_loc.get("latitude")
                                  is not None))
            wx_args = {"days": wx_ask["days"]}
            if place_ask:
                wx_args["place"] = place_ask
            if wx_ask["hourly"]:
                wx_args["hourly"] = True
            wx_ctx = {"resolve": resolve_location,
                      "units": _weather.normalize_preset(tools_cfg.get("units"))}
            for _qty in ("temperature", "wind", "precipitation"):
                wx_ctx["units_" + _qty] = str(
                    tools_cfg.get("units_" + _qty) or "").strip().lower()
            call_id = f"hub-prefetch-{int(time.time() * 1000) % 1000000}"
            t0 = time.monotonic()
            if have_place:
                events.publish("tool_started", call_id=call_id,
                               tool="weather", label=label)
            try:
                wx_payload = (_weather.weather_tool(wx_args, wx_ctx)
                              if have_place else None)
                if have_place and wx_payload is None:
                    raise _weather.WeatherError("no location")
                wx_prefetch = wx_payload
                wx_error = ""
            except Exception as e:  # WeatherError or a tool bug: fallback
                wx_error = str(e) or type(e).__name__
            ms = int((time.monotonic() - t0) * 1000)
            if wx_prefetch is not None:
                events.publish("tool_finished", call_id=call_id,
                               tool="weather", ok=True, ms=ms)
                store.log_tool(persona=pid, tool="weather", source="hub",
                               arguments=json.dumps(wx_args), ok=True,
                               error="", ms=ms,
                               approval="auto (hub pre-fetch)")
                volatile.append(_intents.weather_data_block(wx_prefetch))
                place_name = str(((wx_prefetch.get("place") or {})
                                  .get("name") or "").strip()
                                 or place_ask or "their area")
                wx_used = {"tool": "weather",
                           "label": f"checking the weather in {place_name}",
                           "source": "hub", "auto": True}
                log.info("[turn] weather pre-fetch persona=%s place=%s "
                         "days=%d ms=%d", pid, place_name, wx_ask["days"], ms)
            else:
                if have_place:
                    store.log_tool(persona=pid, tool="weather", source="hub",
                                   arguments=json.dumps(wx_args), ok=False,
                                   error=wx_error, ms=ms,
                                   approval="auto (hub pre-fetch)")
                volatile.append(_intents.prefetch_hint(
                    "weather" in offered_names))
                log.info("[turn] weather pre-fetch skipped persona=%s: %s",
                         pid, wx_error or "no location")

        # workspace pre-act (docs/API.md "Workspace pre-act"): the message
        # imperatively asks to switch workspace/desktop N and an online
        # client offers switch_workspace (permission != never), so the hub
        # performs the switch ITSELF through the client-tool channel BEFORE
        # the model — permission is always for it — and injects the result.
        # She then confirms instead of arguing about keys; a failed switch
        # injects the real error. Number words, ordinals and Whisper
        # homophones are normalised ("And switch to workspace one." ->
        # workspace 1). The bare "switch to N" and a bare repeat ask ("Try
        # that again.") count only when the last assistant turn in this
        # persona chat called switch_workspace; the repeat replays the
        # args stored in that turn's tools_used entry. Skipped on
        # timer-fired turns (their "user" message is the timer prompt,
        # never an owner imperative).
        switch_entries = [
            t for t in ((last_assistant or {}).get("tools_used") or [])
            if isinstance(t, dict)
            and str(t.get("tool") or "").lower().endswith("switch_workspace")]
        prev_switch = bool(switch_entries)
        vocative = (str(persona.get("name") or ""),)
        last_switch = next(
            (t for t in reversed(switch_entries)
             if isinstance(t.get("args"), dict) and t["args"].get("workspace")),
            None)
        ws_ask = (_intents.detect_workspace_switch_request(
            text, prev_switch, vocative) if timer is None else None)
        if (ws_ask is None and last_switch is not None and timer is None
                and _intents.detect_repeat_request(text)):
            prev_args = last_switch["args"]
            ws_ask = {"workspace": str(prev_args.get("workspace")),
                      "monitor": str(prev_args.get("monitor") or "") or None}
            log.info("[turn] workspace repeat persona=%s args=%s",
                     pid, ws_ask)
        ws_used: dict | None = None
        if ws_ask:
            ws_spec = next(
                (s for s in specs if s.available and s.source == "client"
                 and s.name.lower().endswith("__switch_workspace")), None)
            if ws_spec is not None:
                ws_args = {"workspace": ws_ask["workspace"]}
                if ws_ask["monitor"]:
                    ws_args["monitor"] = ws_ask["monitor"]
                label = f"switching to workspace {ws_ask['workspace']}"
                if ws_ask["monitor"]:
                    label += f" on the {ws_ask['monitor']} screen"
                call_id = f"hub-prefetch-{int(time.time() * 1000) % 1000000}"
                events.publish("tool_started", call_id=call_id,
                               tool=ws_spec.name, label=label)
                t0 = time.monotonic()
                # same wait semantics as the tool loop's client dispatch
                ws_deadline = (time.monotonic()
                               + float(tools_cfg.get("max_seconds") or 120))
                out_ws = clients_hub.dispatch(
                    ws_spec, ws_args, needs_approval=False, summary=label,
                    wait_seconds=max(5.0, ws_deadline - time.monotonic()))
                ms = int((time.monotonic() - t0) * 1000)
                ws_ok = bool(out_ws.get("ok"))
                ws_error = "" if ws_ok else str(
                    out_ws.get("error") or "client tool failed")
                events.publish("tool_finished", call_id=call_id,
                               tool=ws_spec.name, ok=ws_ok, ms=ms)
                store.log_tool(persona=pid, tool=ws_spec.name,
                               source="client",
                               arguments=json.dumps(ws_args), ok=ws_ok,
                               error=ws_error, ms=ms,
                               approval="auto (hub pre-act)")
                # args ride on the trace entry so a later "try that again"
                # can replay the exact same switch
                ws_used = {"tool": ws_spec.name, "label": label,
                           "source": "client", "auto": True,
                           "args": dict(ws_args)}
                volatile.append(_intents.workspace_switch_block(
                    ws_ask["workspace"], ws_ask["monitor"],
                    payload=out_ws.get("result"), error=ws_error))
                log.info("[turn] workspace pre-act persona=%s target=%s "
                         "ok=%s ms=%d", pid, ws_ask["workspace"], ws_ok, ms)

        # workspace complaint read (docs/API.md "Workspace pre-act"): the
        # last turn switched a workspace and the owner says it did not show
        # ("Unfortunately, it isn't."). READ the live desktop state through
        # the client-tool channel and inject it — she reports what the read
        # says instead of insisting or re-switching behind his back.
        state_used: dict | None = None
        if (ws_ask is None and prev_switch and timer is None
                and _intents.detect_workspace_complaint(text)):
            state_spec = None
            for suffix in ("__desktop_monitors", "__desktop_focused"):
                state_spec = next(
                    (s for s in specs if s.available and s.source == "client"
                     and s.name.lower().endswith(suffix)), None)
                if state_spec is not None:
                    break
            if state_spec is not None:
                label = "checking the desktop state"
                call_id = f"hub-prefetch-{int(time.time() * 1000) % 1000000}"
                events.publish("tool_started", call_id=call_id,
                               tool=state_spec.name, label=label)
                t0 = time.monotonic()
                st_deadline = (time.monotonic()
                               + float(tools_cfg.get("max_seconds") or 120))
                out_state = clients_hub.dispatch(
                    state_spec, {}, needs_approval=False, summary=label,
                    wait_seconds=max(5.0, st_deadline - time.monotonic()))
                ms = int((time.monotonic() - t0) * 1000)
                st_ok = bool(out_state.get("ok"))
                st_error = "" if st_ok else str(
                    out_state.get("error") or "client tool failed")
                events.publish("tool_finished", call_id=call_id,
                               tool=state_spec.name, ok=st_ok, ms=ms)
                store.log_tool(persona=pid, tool=state_spec.name,
                               source="client", arguments="{}", ok=st_ok,
                               error=st_error, ms=ms,
                               approval="auto (hub pre-act)")
                state_used = {"tool": state_spec.name, "label": label,
                              "source": "client", "auto": True, "args": {}}
                volatile.append(_intents.workspace_state_block(
                    out_state.get("result"), error=st_error))
                log.info("[turn] workspace state read persona=%s tool=%s "
                         "ok=%s ms=%d", pid, state_spec.name, st_ok, ms)

        # ── read-aloud pre-act (docs/READ_ALOUD.md) ───────────────────
        # A message that imperatively commands or starts a read-aloud
        # session pre-acts through the client-tool channel when an online
        # client registered the matching desktop tools (registered only
        # when reading is enabled on that client) — logged auto, like the
        # workspace / weather pre-acts — and the tool's message is
        # injected so her reply is one honest short line. Never on
        # timer-fired turns (the chain guard docs/TIMERS.md demands of
        # pre-acts: the 'user' message there is the timer prompt, not the
        # owner's ask).
        reading_used: dict | None = None
        rd_ctl = rd_start = None
        if timer is None and not ws_ask and wx_ask is None:
            rd_ctl = _intents.detect_reading_control(text, vocative)
            if rd_ctl is not None and not _intents.reading_control_has_noun(
                    text, vocative):
                # review R1 finding 1: 'Pause.' is music-shaped — a bare
                # control verb only pre-acts over a LIVE reading session
                # (newest bookmark reading, or paused for resume, within
                # 12 h); otherwise fall through to the other intents.
                latest = (store.list_bookmarks(None) or [None])[0]
                if not _reading.control_gate_ok(latest, rd_ctl["action"]):
                    rd_ctl = None
            if rd_ctl is None:
                rd_start = _intents.detect_reading_start(text, vocative)
        if rd_ctl is not None or rd_start is not None:
            rd_suffix = ("__reading_control" if rd_ctl is not None
                         else "__read_aloud")
            rd_spec = next((s for s in specs if s.source == "client"
                            and s.available
                            and str(s.name).lower().endswith(rd_suffix)),
                           None)
            if rd_spec is not None:
                if rd_ctl is not None:
                    rd_kind = "control"
                    rd_args = {"action": rd_ctl["action"]}
                    if rd_ctl.get("chapter"):
                        rd_args["chapter"] = rd_ctl["chapter"]
                    rd_label = _intents.READING_CONTROL_LABELS.get(
                        rd_ctl["action"], rd_ctl["action"])
                else:
                    rd_kind = "start"
                    rd_args = {k: v for k, v in (rd_start or {}).items()
                               if v not in (None, False, "")}
                    rd_label = "starting read-aloud"
                    if rd_args.get("query"):
                        rd_label += f" of {rd_args['query']}"
                    elif rd_args.get("path"):
                        rd_label += f" of {rd_args['path']}"
                call_id = f"hub-prefetch-{int(time.time() * 1000) % 1000000}"
                events.publish("tool_started", call_id=call_id,
                               tool=rd_spec.name, label=rd_label)
                t0 = time.monotonic()
                # same wait semantics as the tool loop's client dispatch;
                # the desktop tool answers fast: it signals, it does not
                # read the chapter on the request's clock
                rd_deadline = (time.monotonic()
                               + float(tools_cfg.get("max_seconds") or 120))
                out_rd = clients_hub.dispatch(
                    rd_spec, rd_args, needs_approval=False,
                    summary=rd_label,
                    wait_seconds=max(5.0, rd_deadline - time.monotonic()))
                ms = int((time.monotonic() - t0) * 1000)
                rd_ok = bool(out_rd.get("ok"))
                rd_error = "" if rd_ok else str(
                    out_rd.get("error") or "client tool failed")
                events.publish("tool_finished", call_id=call_id,
                               tool=rd_spec.name, ok=rd_ok, ms=ms)
                store.log_tool(persona=pid, tool=rd_spec.name,
                               source="client",
                               arguments=json.dumps(rd_args,
                                                    ensure_ascii=False),
                               ok=rd_ok, error=rd_error, ms=ms,
                               approval="auto (hub pre-act)")
                reading_used = {"tool": rd_spec.name, "label": rd_label,
                                "source": "client", "auto": True,
                                "args": dict(rd_args)}
                volatile.append(_intents.reading_block(
                    rd_kind, rd_args, out_rd.get("result"), error=rd_error))
                log.info("reading pre-act (%s): %s args=%s ok=%s %sms",
                         rd_kind, rd_spec.name,
                         json.dumps(rd_args, ensure_ascii=False),
                         rd_ok, ms)

        # ── read-aloud STATUS pre-fetch (docs/READ_ALOUD.md honesty) ───
        # "have you read it out?" / "are you reading?" / "is it reading?" /
        # "did you finish?" / "what are you reading?" are READS, not
        # actions: ask the desktop's read-only reading_status tool (logged
        # auto, like the workspace-state pre-fetch) and inject the live
        # state, so she cannot answer "It's reading right now." while the
        # bookmark says finished and no narration plays (live bug 2026-11-19,
        # messages #776–#779). Offline desktop: fall back to the hub's own
        # fresh bookmark; neither known -> no truth, no injection.
        rd_status_ask = None
        reading_status_used: dict | None = None
        reading_truth: str | None = None
        if (reading_used is None and rd_ctl is None and rd_start is None
                and timer is None and not ws_ask and wx_ask is None):
            rd_status_ask = _intents.detect_reading_status_question(
                text, vocative)
            if rd_status_ask is not None:
                st_spec = next((s for s in specs if s.source == "client"
                                and s.available
                                and str(s.name).lower().endswith(
                                    "__reading_status")),
                               None)
                if st_spec is not None:
                    st_label = "checking the reading state"
                    call_id = f"hub-prefetch-{int(time.time() * 1000) % 1000000}"
                    events.publish("tool_started", call_id=call_id,
                                   tool=st_spec.name, label=st_label)
                    t0 = time.monotonic()
                    out_st = clients_hub.dispatch(
                        st_spec, {}, needs_approval=False, summary=st_label,
                        wait_seconds=max(5.0, float(
                            tools_cfg.get("max_seconds") or 120)))
                    ms = int((time.monotonic() - t0) * 1000)
                    st_ok = bool(out_st.get("ok"))
                    st_error = "" if st_ok else str(
                        out_st.get("error") or "client tool failed")
                    events.publish("tool_finished", call_id=call_id,
                                   tool=st_spec.name, ok=st_ok, ms=ms)
                    store.log_tool(persona=pid, tool=st_spec.name,
                                   source="client", arguments="{}",
                                   ok=st_ok, error=st_error, ms=ms,
                                   approval="auto (hub pre-act)")
                    reading_status_used = {"tool": st_spec.name,
                                           "label": st_label,
                                           "source": "client", "auto": True,
                                           "args": {}}
                    st_result = out_st.get("result")
                    if st_ok and isinstance(st_result, dict):
                        reading_truth = (str(st_result.get("state") or "")
                                         .strip().lower() or None)
                    volatile.append(_intents.reading_status_block(
                        st_result, error=st_error))
                    log.info("[turn] reading state read persona=%s ok=%s "
                             "state=%s ms=%d", pid, st_ok, reading_truth, ms)
                if reading_truth is None:
                    # the desktop could not answer (offline / tool not
                    # offered): the hub's own bookmark still tells what the
                    # LAST session was — only inside the live window.
                    latest = (store.list_bookmarks(None) or [None])[0]
                    if (isinstance(latest, dict)
                            and _reading.within_control_window(latest)):
                        reading_truth = (str(latest.get("status") or "")
                                         .strip().lower() or None)

        # local-time line (docs/TIMERS.md): she speaks times in the hub's
        # configured timezone, never in raw UTC. It changes every minute, so
        # it is VOLATILE — it rides the post-history system message, NOT the
        # cached prefix (docs/API.md "Prompt cache layout").
        if offered_names:
            tz_now = datetime.now(effective_timezone() or timezone.utc)
            volatile.append(time_prompt(
                now_local=tz_now.strftime("%Y-%m-%d %H:%M"),
                tz_name=effective_timezone_name(),
                local_note=("" if timer is None else
                            " A timer you set has just fired: its prompt is the "
                            "next user message — act on it now (remind, check, "
                            "answer); do not schedule it again unless asked")))
        # ── TF10 forge-assessment note (docs/TOOL_FORGE.md 'Hub side
        # (TF10)') ── one pending note per persona, queued when a proposal
        # SHE proposed reached `assessed`; it rides this VOLATILE
        # post-history system message (never the stable prefix, so the
        # prompt cache and build_prefix_payload stay byte-identical), fires
        # only on person-originated turns (a timer turn must not consume or
        # surface it), and is consumed once by take_assessment_note.
        if timer is None and not str(source or "").startswith("timer"):
            try:
                _fnote = forge.take_assessment_note(pid)
            except Exception:
                _fnote = ""
            if _fnote:
                volatile.append(_fnote)
        # ── round M2 request-builder seam (docs/CONVERSATION_MEMORY.md) ──
        # THE one place the chat request touches long-term memory:
        # build_turn_memory decides the verbatim recent window
        # (min(memory.recent_messages, llm.max_history)), fronts the open
        # episode's rolling summary + uncovered spill, and returns the
        # volatile recall block. Cache layout (docs/API.md "Prompt cache
        # layout"): stable prefix -> window (summary + recent messages) ->
        # ONE post-history system message with the volatile parts, recall
        # block last -> newest user message. Prewarm replays the same
        # prefix + window + tools, so the real turn leads byte-identically
        # (build_prefix_payload).
        turn_mem = _recall.build_turn_memory(
            store, embed_holder, persona_id=pid, text=text,
            mem_cfg=mem_cfg, max_history=max_history, history=history,
            auto_remember=bool(mem_cfg.get("auto_remember", True)),
            tools_offered=any(s.name == "remember" for s in specs),
            conversation_id=cid, temporary=conv_temporary)
        if turn_mem["recall_block"]:
            volatile.append(turn_mem["recall_block"])
        messages = ([{"role": "system", "content": "\n\n".join(stable)}]
                    + [{"role": m["role"], "content": m["content"]}
                       for m in turn_mem["window_messages"]]
                    + ([{"role": "system",
                         "content": "\n\n".join(volatile)}] if volatile else [])
                    + [{"role": "user", "content": (
                        _att.turn_user_content(text, turn_atts, att_files, cid)
                        if turn_atts else text)}])
        if turn_mem["used_fact_ids"]:
            store.touch_facts(turn_mem["used_fact_ids"])

        # retry-after-failure detection (docs/API.md "Retry-after-failure
        # replay"): the last assistant turn of this persona chat has a
        # FAILED tool call in its tools_used trace (entry carries 'error' —
        # hub/toolloop.py) and the WHOLE message is the owner resolving the
        # blocker and asking again ('I've started the player, do it here
        # please.'). The hub replays that stored call itself below — before
        # the model writes her reply — so she reports what actually
        # happened instead of fabricating success. Skipped on timer-fired
        # turns and when the workspace pre-act/repeat path already fired.
        prev_failed = next(
            (t for t in reversed(
                (last_assistant or {}).get("tools_used") or [])
             if isinstance(t, dict) and str(t.get("error") or "").strip()),
            None)
        retry_ask = (_intents.detect_retry_followup(text)
                     if (prev_failed is not None and timer is None
                         and ws_ask is None) else None)

        events.publish("turn_started", persona=pid, source=source,
                       conversation_id=cid)
        # streamed web-chat turn: the user row is stored NOW so `start` can
        # carry its id (docs/WEBCHAT.md SSE); history was read above, so
        # the prompt never sees it twice. Non-stream turns keep storing it
        # with the reply, exactly as before.
        timer_id = timer["id"] if timer else None
        early_user_id = None
        if reuse_user is not None:
            early_user_id = int(reuse_user["id"])
            if stream is not None:
                stream.start(user_message_id=early_user_id,
                             conversation_id=cid, persona=pid)
        elif stream is not None:
            early_user_id = store.add_message(
                pid, "user", text, source, voice=voice_flag, timer_id=timer_id,
                conversation_id=cid, attachments=turn_atts)
            if turn_atts:
                store.claim_attachments([a["id"] for a in turn_atts],
                                        early_user_id)
            stream.start(user_message_id=early_user_id, conversation_id=cid,
                         persona=pid)
        # docs/SOLOIST.md "Music starts after her announcement": a reply
        # the requester says it will speak itself (`speak_client`) — or a
        # FIRED timer's reply with an embodied desktop client online (it
        # speaks timer turns from turn_finished) — makes spotify_play
        # DEFER its start to after her speech. A persona whose voice mode
        # is off is never spoken: music starts immediately, as before.
        defer_speech = bool(speak_client) or (
            timer is not None and conv_main and _spotify_desktop_online())
        if defer_speech and (persona.get("voice") or {}).get("mode") == "off":
            defer_speech = False
        ctx = {"persona": pid, "events": events, "log": store.log_tool,
               "status": tools_status, "clients": clients_hub,
               # the chat request's source/client tag ("desktop",
               # "android", an app id, …): round T3's tidal_play target
               # selection picks the player of the device the turn came
               # from FIRST (docs/ANDROID.md T3).
               "source": str(source or ""),
               "speak_client": defer_speech,
               # the owner's own words this turn (round MA1c: spotify_play
               # stays on Spotify only when the owner NAMED Spotify)
               "user_text": str(text or ""),
               "deferred": [],       # spotify_play tokens deferred this turn
               # model-facing tool names the pack gate hid this turn
               # (hub/tool_gate.py): a hallucinated call to one of them
               # gets the normal unknown-tool error, never a live call
               "gated_out": set(turn_caps.get("gated_out") or ()),
               # executable specs find_tools may open mid-turn (toolloop
               # offer hook adds them to its dispatch map)
               "offerable_specs": dict(turn_caps.get("offerable_specs")
                                       or {}),
               # TF2-FORGE hook: find_tools' no-match path may offer
               # propose_tool on this turn (docs/TOOL_FORGE.md)
               "forge_propose": bool(turn_caps.get("forge_propose")),
               "deadline": time.monotonic()
                           + float(tools_cfg.get("max_seconds") or 120)}
        if stream is not None:
            ctx["stream"] = stream   # SSE deltas/tool events/cancel (WC1)
        # retry-after-failure replay (docs/API.md "Retry-after-failure
        # replay"): re-run the previous turn's failed call with its stored
        # args (logged like the workspace repeat: auto / hub pre-act) and
        # inject the REAL result before the model speaks. A failed replay
        # injects the real error. GATED (RETRY_REPLAY_SAFE_TOOLS): only an
        # allow-listed hub spotify tool whose effective permission is
        # `always` and whose failure was NOT an approval/permission refusal
        # is replayed; everything else is left to the model path. Location
        # hints only override a tool that has a device argument:
        # 'here'/'on the desktop' retargets the fixed desktop player
        # (Settings device_name, default 'Riko'); 'on the <word>' may
        # retarget a KNOWN Spotify device. spotify_play runs through the
        # same deferred-start path (speak_client -> music_after_speech on
        # the reply).
        retry_used = None
        if retry_ask is not None:
            r_name = str((prev_failed or {}).get("tool") or "")
            r_prev_error = str((prev_failed or {}).get("error") or "")
            r_spec = next(
                (s for s in specs if s.available and s.source == "hub"
                 and str(s.name).lower() == r_name.lower()
                 and r_name.lower() in RETRY_REPLAY_SAFE_TOOLS), None)
            if (r_spec is not None
                    and _RETRY_REFUSAL_ERROR.search(r_prev_error)):
                # the previous call was refused (approval denied/timed out
                # or the rules blocked it), not broken by the world: the
                # hub never second-guesses that decision with 'go ahead'.
                log.info("[turn] retry-after-failure skipped persona=%s "
                         "tool=%s: previous failure was an approval/"
                         "permission refusal", pid, r_name)
                r_spec = None
            if r_spec is not None:
                # the replay honours the tool's CURRENT effective
                # permission: only `always` replays. `ask` needs an
                # approval the hub must not assume ('go ahead' is what
                # people say to approve) and `never` (e.g. flipped since
                # the failure) never runs: both go through the normal
                # model path, whose own gate fires.
                r_perm = permission_for(
                    r_spec.name, r_spec.source, r_spec.risk,
                    tools_cfg.get("permissions") or {},
                    getattr(r_spec, "permission_override", ""),
                    getattr(r_spec, "permission_default", ""))
                if r_perm != "always":
                    log.info("[turn] retry-after-failure skipped persona=%s "
                             "tool=%s: permission=%s", pid, r_name, r_perm)
                    r_spec = None
            if r_spec is not None:
                r_args = dict((prev_failed or {}).get("args") or {})
                hint = retry_ask.get("device")
                r_props = ((getattr(r_spec, "parameters", None)
                            or {}).get("properties") or {})
                if (hint and "device" in r_props
                        and str(r_spec.name).lower().startswith("spotify")):
                    if hint == "default":
                        r_args["device"] = (
                            str(spotify_settings().get("device_name") or "")
                            .strip() or _spotify.DEFAULT_DEVICE_NAME)
                    else:
                        try:
                            hits = [d for d in spotify_hub.devices(force=True)
                                    if str(d.get("name") or "").lower()
                                    == hint]
                            if not hits:
                                hits = [d for d in spotify_hub.devices(force=True)
                                        if hint in
                                        str(d.get("name") or "").lower()]
                            if len(hits) == 1:
                                r_args["device"] = str(hits[0]["name"])
                        except Exception:
                            pass
                try:
                    r_label = f"retrying {r_spec.label(r_args)}"
                except Exception:
                    r_label = f"retrying {r_name}"
                call_id = f"hub-retry-{int(time.time() * 1000) % 1000000}"
                events.publish("tool_started", call_id=call_id,
                               tool=r_spec.name, label=r_label)
                t0 = time.monotonic()
                r_line, r_error = "", ""
                try:
                    # the allow-list is hub-source-only, so this path never
                    # dispatches a client tool and `needs_approval` never
                    # needs to be forced off here.
                    if getattr(r_spec, "needs_ctx", False):
                        r_line = str(r_spec.run(r_args, ctx))
                    else:
                        r_line = str(r_spec.run(r_args))
                except Exception as e:  # the injected error IS the answer
                    r_error = f"{type(e).__name__}: {e}"
                ms = int((time.monotonic() - t0) * 1000)
                events.publish("tool_finished", call_id=call_id,
                               tool=r_spec.name, ok=not r_error, ms=ms)
                store.log_tool(persona=pid, tool=r_spec.name,
                               source=r_spec.source,
                               arguments=json.dumps(r_args),
                               ok=not r_error, error=r_error, ms=ms,
                               approval="auto (hub pre-act)")
                retry_used = {"tool": r_spec.name, "label": r_label,
                              "source": r_spec.source, "auto": True,
                              "args": r_args,
                              **({"error": r_error} if r_error else {})}
                messages = messages + [{"role": "system", "content":
                                        _intents.retry_replay_block(
                                            r_spec.name, r_label,
                                            result_line=r_line,
                                            error=r_error)}]
                log.info("[turn] retry-after-failure persona=%s tool=%s "
                         "ok=%s ms=%d", pid, r_spec.name, not r_error, ms)
        stopped = False
        runaway_meta = None   # RG1: set when the guard stopped the reply
        try:
            # round M2: the memory worker pauses while this turn's LLM
            # calls run (docs/CONVERSATION_MEMORY.md politeness rule)
            with llm_busy():
                out = run_turn(brain, settings, tools_cfg, specs, messages, ctx)
        except _brain.TurnCancelled:
            # the web chat's client went away (docs/WEBCHAT.md SSE): keep
            # what was generated, marked, and run nothing further
            stopped = True
            out = {"text": (stream.partial_text().rstrip() if stream is not None
                            else "") + _conv.STOPPED_MARKER,
                   "tools_used": list(ctx.get("tools_used") or []),
                   "steps": 0, "tools_rejected": False}
        except _brain.RunawayReply as e:
            # RG1 (docs/RUNAWAY_GUARD.md): the guard stopped a degenerate
            # reply mid-stream. The partial text is never stored — the
            # owner gets the hub's plain notice as the assistant row, and
            # the web chat's bubble is replaced by it (the existing
            # `replace` event; `done` carries the same notice as reply).
            runaway_meta = {"reason": e.reason, "chars": e.chars,
                            "seconds": round(e.seconds, 1), "model": e.model}
            log.info("[turn] runaway guard persona=%s reason=%s chars=%d "
                     "seconds=%.1f", pid, e.reason, e.chars, e.seconds)
            if stream is not None:
                stream.reset(_runaway.RUNAWAY_NOTICE)
            out = {"text": _runaway.RUNAWAY_NOTICE,
                   "tools_used": list(ctx.get("tools_used") or []),
                   "steps": 0, "tools_rejected": False}
        except Exception as e:
            if early_user_id is not None and reuse_user is None:
                # a failed streamed turn leaves no dangling user row (a
                # regenerate's REUSED row is the owner's message: it stays)
                store.delete_messages([early_user_id])
            return ("err", 502, f"{type(e).__name__}: {e}")

        # promised-action guard (docs/API.md "Promised-action guard"): the
        # turn made no tool call while tools were offered, yet the reply
        # announces one ("Let me check…"). Re-run the model ONCE this turn
        # with a nudge and keep that answer; the announced-only reply is
        # discarded (never stored, never spoken). Cap: one retry per turn.
        # The claimed-action twin (docs/API.md "Claimed-action guard"): an
        # imperative action request ("Try to switch to 4.") answered with a
        # completion claim ("Done — you're on workspace 4 now") and no tool
        # call — same retry machinery, different nudge, same shared cap.
        # Skipped on timer-fired turns (their "user" message is the timer
        # prompt, and the deterministic timer fallback already covers it).
        guard_nudge = ""
        guard_why = ""
        if stopped:
            pass   # a stopped reply is stored as-is: no guard retries
        elif runaway_meta:
            pass   # RG1: the notice is the reply; no guard retries on it
        elif (not out["tools_used"] and not ws_used and not state_used
                and not reading_used and not retry_used and offered_names
                and not out.get("tools_rejected")):
            if _intents.promises_action(out["text"]):
                guard_nudge, guard_why = (
                    _intents.PROMISE_NUDGE,
                    "promised action without a tool call")
            elif (timer is None
                    and (_intents.detect_action_request(text, vocative)
                         or retry_ask is not None)
                    and _intents.claims_completed_action(out["text"])):
                guard_nudge, guard_why = (
                    _intents.CLAIM_NUDGE,
                    "claimed a completed action without a tool call")
            # refusal twin (docs/API.md "Claimed-action guard"): she
            # REFUSED a request a matching tool could serve ("I can't",
            # "no way to", "press Super+4") instead of calling the tool.
            elif (timer is None
                    and _intents.refuses_tool_backed_action(out["text"])
                    and refusal_tool_offered(
                        _intents.detect_action_request_kind(text, vocative),
                        offered_names)):
                guard_nudge, guard_why = (
                    _intents.REFUSAL_NUDGE,
                    "refused a request a tool could serve")
            # hallucinated-tool-talk twin (docs/API.md "Claimed-action
            # guard"): the reply CITES tool evidence ("my tools insist…")
            # the turn never got — call the tool or say you don't know.
            elif _intents.claims_tool_evidence(out["text"]):
                guard_nudge, guard_why = (
                    _intents.TOOL_TALK_NUDGE,
                    "cited tool results without a tool call")
            # invent twin (docs/SELF_ANIMATION.md): "make up a dance"
            # answered in words while the animation tools sat offered.
            # Round M2: 'generate me a dance' joins the detector, and the
            # nudge prefers generate_animation while the motion service is
            # healthy (the tool itself is only offered then). Round M3: a
            # matched full-body/turning move request (incl. the carried
            # 'yes please!' confirm) belongs to the same net — answering
            # it in prose is exactly the live spin bug.
            elif (timer is None
                  and ("create_animation" in offered_names
                       or "generate_animation" in offered_names)
                  and (_animations.detect_invent_request(text)
                       or _intents.detect_generate_request(text)
                       or turn_ask is not None)):
                if turn_ask is not None and "generate_animation" \
                        in offered_names:
                    guard_nudge, guard_why = (
                        _intents.TURN_MOVE_NUDGE,
                        "full-body move request without an animation tool")
                else:
                    guard_nudge, guard_why = (
                        _intents.MOTION_INVENT_NUDGE
                        if "generate_animation" in offered_names
                        else _intents.INVENT_NUDGE,
                        "invent request without an animation tool")
            # generated-move claim twin (Round M2): the reply CLAIMS a new
            # move or dance ('I made up a little spin') while no animation
            # tool ran this turn — call the tool or take the claim back.
            elif (timer is None
                  and ("create_animation" in offered_names
                       or "generate_animation" in offered_names)
                  and _intents.claims_generated_move(out["text"])):
                guard_nudge, guard_why = (
                    _intents.MOTION_INVENT_NUDGE
                    if "generate_animation" in offered_names
                    else _intents.INVENT_NUDGE,
                    "claimed a new move without an animation tool")
        # turn-claim twin (docs/SELF_ANIMATION.md round M3): the reply
        # NARRATES the body turning — '*does the little spin — full
        # hip-driven twirl*', 'I just spun around' — while nothing that can
        # turn ran this turn: keyframe docs have no root yaw, only a
        # generated VRMA clip (or its preview/playback) really turns. Runs
        # even when tools were used this turn — the live bug WAS a
        # create_animation call plus a twirl narration.
        if (not guard_nudge and not stopped and not runaway_meta
                and timer is None and offered_names
                and persona.get("embodied", True) and body_actions
                and (custom_playable or "create_animation" in offered_names
                     or "generate_animation" in offered_names)
                and _intents.claims_turn_move(out["text"])):
            pv_now = anim_capture.get("preview_action") or {}
            vrma_names = {r["name"] for r in custom_rows
                          if r.get("kind") == _animations.KIND_VRMA}
            turn_played = (
                bool(pv_now.get("vrma_url"))
                or any(str(t.get("tool") or "").lower() == "generate_animation"
                       and not t.get("error") for t in out["tools_used"])
                or any(f"[{n}]" in out["text"] or f"[act:{n}]" in out["text"]
                       or f"[action:{n}]" in out["text"] for n in vrma_names))
            if not turn_played:
                guard_nudge = (_intents.TURN_CLAIM_NUDGE
                               if "generate_animation" in offered_names
                               else _intents.TURN_CLAIM_NUDGE_NO_MOTION)
                guard_why = "claimed a spin/twirl with no turning animation"
        # honesty twin (docs/READ_ALOUD.md "Reading-status pre-fetch"):
        # the reply CLAIMS the narration is playing while the turn ran no
        # successful read_aloud/reading_control and the live reading state
        # (desktop tool, or the hub's fresh bookmark) says otherwise — the
        # live "It's reading right now." over a finished bookmark. Same
        # retry machinery, runs even though the status read rode the turn.
        if (not guard_nudge and not stopped and not runaway_meta
                and timer is None
                and rd_status_ask is not None
                and reading_truth not in (None, "reading")
                and not any(
                    str(t.get("tool") or "").lower().endswith(
                        ("__read_aloud", "__reading_control"))
                    and not t.get("error")
                    for t in out["tools_used"])
                and _intents.claims_reading_active(out["text"])):
            guard_nudge = _intents.reading_state_nudge(reading_truth)
            guard_why = (f"claimed reading while the reading state is "
                         f"{reading_truth}")
        if guard_nudge:
            log.info("[turn] nudged: %s persona=%s", guard_why, pid)
            retry_msgs = messages + [
                {"role": "assistant", "content": out["text"]},
                {"role": "system", "content": guard_nudge}]
            if stream is not None:
                stream.reset("")   # the page drops the bubble (`replace`)
            try:
                with llm_busy():
                    retry_out = run_turn(brain, settings, tools_cfg, specs,
                                         retry_msgs, ctx)
            except _brain.TurnCancelled:
                stopped = True
                retry_out = {"text": (stream.partial_text().rstrip()
                                      if stream is not None else "")
                             + _conv.STOPPED_MARKER,
                             "tools_used": out["tools_used"]}
            except Exception as e:
                log.info("[turn] nudge retry failed persona=%s: %s", pid, e)
                retry_out = None
            if retry_out and str(retry_out.get("text") or "").strip():
                out = retry_out
            elif stream is not None:
                stream.reset(out["text"])   # retry gave nothing: original back

        # the emotion tag never reaches the stored reply or the TTS
        emotion, answer = _emotion.parse_emotion(out["text"])
        # body actions are parsed from the FINAL reply only (the tool loop
        # may have streamed several model turns). Draft names are in the
        # playable set: the prompt only offers kept ones, but a reply that
        # tags a draft (asked-for) must resolve (docs/SELF_ANIMATION.md).
        answer, actions, ignored = _body.parse_actions(
            answer, body_actions, custom_actions=custom_playable)
        pv = anim_capture.get("preview_action")
        if (pv and len(actions) < _body.MAX_ACTIONS
                and all(a.get("name") != pv["name"] for a in actions)):
            actions.insert(0, pv)   # the reply carries the preview play

        if ignored:
            log.info("ignored_actions persona=%s names=%s", pid, ",".join(ignored))
        # docs/BODY.md §3 asked-for fallback: tag emission is stochastic
        # (worse at high temperature), so an explicit request the reply
        # forgot is added anyway; the model's own matching tag is just
        # flagged. Only for embodied personas with a body that can play it
        # (empty set otherwise).
        actions = _body.apply_asked(
            text, actions, body_actions if persona.get("embodied", True) else [],
            custom_actions=(custom_playable
                            if persona.get("embodied", True) and body_actions
                            else []))
        # TTS floor: the store and the audio routes must never see an empty
        # reply — breeze-tts rejects an empty input (HTTP 400 'input is
        # required'). A cut-off stream can arrive as '' even after brain's
        # retry, and emotion/action stripping can empty a tag-only reply
        # ('[happy]' is all the model left). Fall back to the placeholder.
        if not answer.strip():
            log.info("empty reply persona=%s; storing the empty-reply placeholder", pid)
            answer = _brain.EMPTY_REPLY
        tools_used = out["tools_used"]
        if wx_used:
            # the hub's own pre-fetched weather counts like a tool call for
            # the chip and the stored trace (auto: nobody had to approve it)
            tools_used.insert(0, wx_used)
        if ws_used:
            # same for the hub's own pre-acted workspace switch; last insert
            # wins position 0, so the switch leads the chip when both ran
            tools_used.insert(0, ws_used)
        if state_used:
            tools_used.insert(0, state_used)
        if reading_used:
            # the hub's own pre-acted reading command rides the same
            # auto-labelled chip/trace as the workspace pre-act
            tools_used.insert(0, reading_used)
        if reading_status_used:
            # the read-only state read for a state question rides the same
            # auto chip/trace (it is why her honest answer can be audited)
            tools_used.insert(0, reading_status_used)
        if retry_used:
            # the hub's own replay of the previous turn's failed call: same
            # auto-labelled chip/trace as the workspace repeat path
            tools_used.insert(0, retry_used)

        # asked-for fallback (docs/TIMERS.md "Reviewer additions"): she
        # answered "remind me in 20 seconds…" as if the timer existed but
        # never called the tool — the hub creates the timer the user
        # actually asked for. Skipped when the turn made one itself, when
        # the reply clearly refused, on timer-fired turns, and when the
        # `timer` tool was not offered this turn (tools off / permission
        # never — the hub never schedules behind her back). The reply text
        # may already state the time; no text rewrite.
        if (asked_timer and timer is None and not turn_created and not stopped
                and "timer" in offered_names
                and not _timers.reply_refuses(answer)):
            try:
                turn_created.append(create_timer(
                    persona_id=pid, prompt=asked_timer["prompt"],
                    time_raw=asked_timer["time"], label=asked_timer["label"],
                    cancel_on=[], snapshot=timer_capture, asked=True))
                log.info("timer fallback persona=%s time=%s label=%s",
                         pid, asked_timer["time"], asked_timer["label"])
            except ValueError as exc:
                log.info("timer fallback skipped persona=%s: %s", pid, exc)
        timers_set = [{"id": r["id"], "label": r["label"],
                       "due_at_local": r.get("due_at_local", ""),
                       "asked": bool((r.get("captured") or {}).get("asked"))}
                      for r in turn_created]

        if early_user_id is not None:
            user_id = early_user_id
        else:
            user_id = store.add_message(pid, "user", text, source,
                                        voice=voice_flag, timer_id=timer_id,
                                        conversation_id=cid,
                                        attachments=turn_atts)
            if turn_atts:
                store.claim_attachments([a["id"] for a in turn_atts], user_id)
        # the spoken text is the cleaned reply (hub/speech.py): audio and any
        # client-side TTS use it, the bubble keeps all of it.
        spoken = _speech.speech_text(answer)
        if not spoken.strip() and not _speech.emote_only(answer):
            # nothing speakable survived the cleaner (a wordless reply):
            # never hand '' to TTS, speak the placeholder instead; the bubble
            # keeps what the model wrote (e.g. a bare link). A reply that is
            # ONLY a stage direction (docs/VOICE.md "Stage directions")
            # stays silent: the bubble shows the gesture.
            spoken = _speech.speech_text(_brain.EMPTY_REPLY)
        assistant_id = store.add_message(pid, "assistant", answer, source,
                                         emotion=emotion, tools=tools_used,
                                         actions=actions, speech=spoken,
                                         memory_writes=memory_writes,
                                         timer_id=timer_id,
                                         conversation_id=cid,
                                         # RG1: the guard trip rides the row
                                         # so History can show and delete it
                                         meta=({"runaway": runaway_meta}
                                               if runaway_meta else None))
        # quick title (docs/WEBCHAT.md "Auto titles"): an untitled web chat
        # takes its first user message's first 48 chars; title_source stays
        # '' so the WC3 LLM title may still replace it
        if conv is not None and not conv_main and not conv.get("title") \
                and not conv.get("title_source"):
            store.update_conversation(cid, title=_conv.quick_title(
                text or ", ".join(a["name"] for a in turn_atts)))
        conv_notify.changed(cid, "message")
        bump_state()
        # The chat never waits for audio: audio_url points at the audio route,
        # which synthesises lazily (and caches on disk).
        audio_url = None
        if (speak and spoken.strip() and tts_on()
                and (persona.get("voice") or {}).get("mode") != "off"):
            audio_url = f"/api/messages/{assistant_id}/audio"
        # docs/VOICE_STREAM.md VS1: the streamed twin, null with audio_url
        audio_stream_url = stream_url_for(audio_url)
        # music-after-speech (docs/SOLOIST.md): if this turn's reply
        # deferred a spotify_play start, only the LAST token survives and
        # the hub safety net re-arms fallback_s + 10 s from NOW (the reply
        # is on its way to the speaker). The desktop claims it after her
        # speech ends; if the desktop never calls, the hub starts the music.
        music_after_speech = None
        if ctx.get("deferred"):
            music_after_speech = spotify_hub.finalize_deferred_play(
                ctx["deferred"])
        finish = {"persona": pid, "message_id": assistant_id,
                  "emotion": emotion, "actions": actions,
                  "conversation_id": cid}
        if hub_only:
            finish["source"] = (_conv.SOURCE_WEBCHAT if not timer
                                else str(source or ""))
        if music_after_speech:
            finish["music_after_speech"] = music_after_speech
        if timer:
            # docs/TIMERS.md: a fired timer's turn_finished carries the FULL
            # speak payload so clients can play it without another round-trip.
            # docs/WEBCHAT.md: a timer firing into a WEB chat says
            # origin 'timer_webchat' — the desktop and the Show only speak
            # origin == 'timer', so it never talks out loud there.
            finish.update(origin="timer" if conv_main else "timer_webchat",
                          persona_id=pid,
                          timer={"id": timer["id"], "label": timer["label"]},
                          reply=answer, speech=spoken, audio_url=audio_url,
                          audio_stream_url=audio_stream_url)
        events.publish("turn_finished", **finish)
        data = {"reply": answer, "persona": pid, "switched": False,
                "emotion": emotion, "tools_used": tools_used,
                "actions": actions, "speech": spoken,
                "memory_writes": memory_writes,
                "timers_set": timers_set,
                "message_ids": [user_id, assistant_id],
                "state_version": store.version(),
                "audio_url": audio_url,
                "audio_stream_url": audio_stream_url,
                "conversation_id": cid}
        if stopped:
            data["stopped"] = True
        if music_after_speech:
            data["music_after_speech"] = music_after_speech
        if timer:
            data["timer"] = {"id": timer["id"], "label": timer["label"]}
        return ("ok", data)

    # ── chat prewarm + prompt breakdown (docs/API.md "Chat prewarm",
    #    "Prompt cache layout") ───────────────────────────────────────────
    PREWARM_DEBOUNCE_S = 60.0
    # HA1: how long a real turn waits for the persona's in-flight prewarm
    # before going to the LLM anyway (a warm racing the turn gets cache 0
    # on BOTH — the wait turns two cold calls into one cold + one cached)
    PREWARM_TURN_WAIT_S = 30.0
    prewarm_lock = threading.Lock()
    prewarm_state: dict = {"last_started": {}, "inflight": set(),
                           "turn_wait_s": PREWARM_TURN_WAIT_S}
    # persona id -> monotonic ts of its last accepted warm (the debounce),
    # plus the set of personas with a warm request currently in flight.

    def build_prefix_payload(pid: str, client_source: str = "",
                             conv: dict | None = None):
        """(messages, tools, offered_names, gate_report) — the EXACT stable
        prefix a real turn from `client_source` will lead with (same
        build_turn_specs + build_stable_system code path, same history
        window, same tools array), closed by one short neutral user line;
        no volatile block, no memory retrieval. The pack gate runs with no
        text and record=False: an ungated base set on a cold conversation,
        the sticky window read-only afterwards (docs/API.md "Tool-pack
        gating"). POST /api/chat/prewarm sends this with max_tokens=1 so
        the LLM server caches the prefix before the owner's next real
        message (docs/API.md "Chat prewarm"). None when chat is
        disabled — a warm-up never errors a persona that cannot talk.
        `conv` (docs/WEBCHAT.md prewarm): warm a web chat's NEXT turn — its
        own window, hub tools only, no memory write tools when temporary —
        exactly what run_chat_turn will send there."""
        cid = (conv or {}).get("id") or _conv.main_id(pid)
        hub_only = (str(client_source or "") == _conv.SOURCE_WEBCHAT
                    or not _conv.is_main(cid))
        persona = store.get_persona(pid)
        if persona is None:
            return None
        llm = llm_settings()
        # same gate the real turn uses: an empty base_url means
        # "LLM not configured" (hub/brain.py) and chat 503s — a warm-up
        # quietly skips instead; an api_key is optional
        if not llm.get("base_url"):
            return None
        _specs, offered_names, _caps = build_turn_specs(
            pid, tools_settings(), memory_settings(),
            client_source=client_source,
            gate_texts=[], gate_record=False, hub_only=hub_only,
            memory_writes_ok=not (conv or {}).get("temporary"))
        # gating on a warm-up (docs/API.md "Tool-pack gating"): no user
        # text and no sticky bookkeeping, so the payload is the UNGATED
        # BASE set on a cold conversation; after a turn that matched a
        # pack the sticky window is read (not consumed), so the warm and
        # the follow-up turn lead with the same tools array.
        gate_report = list(_caps.get("gate_report") or [])
        client_offered = [s.name for s in _specs
                          if getattr(s, "source", "") == "client"]
        stable = [t for _label, t in build_stable_system(
            persona, offered_names, client_offered)]
        # round M2: the pinned-facts block is part of the stable prefix —
        # the SAME helper the real turn uses, so the cached bytes match
        mem_cfg = memory_settings()
        tools_on = any(s.name == "remember" for s in _specs)
        if mem_cfg.get("enabled"):
            pblock, _pfacts = pinned_memory_block(pid, mem_cfg, tools_on)
            if pblock:
                stable.append(pblock)
        max_history = int(llm_settings().get("max_history") or 40)
        history = store.recent_messages(pid, max_history, conversation_id=cid)
        # WC3: the same attachment placeholders the real turn's history has
        history = [_att.view_message(m, att_files) for m in history]
        # round M2: the real turn leads with the MEMORY WINDOW (rolling
        # summary + min(memory.recent_messages, llm.max_history) messages),
        # not the raw max_history slice — prewarm must send the same bytes
        # (docs/CONVERSATION_MEMORY.md "Prewarm"). No query, no recall.
        turn_mem = _recall.build_turn_memory(
            store, embed_holder, persona_id=pid, text="",
            mem_cfg=mem_cfg, max_history=max_history, history=history,
            auto_remember=bool(mem_cfg.get("auto_remember", True)),
            tools_offered=tools_on, include_recall=False,
            conversation_id=cid, temporary=bool((conv or {}).get("temporary")))
        messages = ([{"role": "system", "content": "\n\n".join(stable)}]
                    + [{"role": m["role"], "content": m["content"]}
                       for m in turn_mem["window_messages"]]
                    + [{"role": "user", "content": "(·)"}])
        # the SAME array the real turn sends: hub/toolloop.py offers
        # openai_tools(specs if available) on every step of the loop
        tools = openai_tools([s for s in _specs if s.available])
        return messages, tools, offered_names, gate_report

    def prewarm_persona(pid: str, source: str = "",
                        reason: str = "manual", conv: dict | None = None) -> dict:
        """One cache-warm request for `pid`: debounced per persona, skipped
        while a real turn holds the persona lock (a warm-up must never
        delay an answer), never stored in history, never spoken. Logged
        with its token/cache numbers so the effect is measurable. A web
        chat (`conv`, docs/WEBCHAT.md) is debounced/locked per
        conversation instead."""
        now = time.monotonic()
        cid = (conv or {}).get("id") or _conv.main_id(pid)
        # Main chats keep the historical per-persona key
        key = pid if _conv.is_main(cid) else "conv:" + cid
        with prewarm_lock:
            last = prewarm_state["last_started"].get(key, 0.0)
            if (key in prewarm_state["inflight"]
                    or (now - last) < PREWARM_DEBOUNCE_S):
                print(f"[prewarm] persona={pid} reason={reason} skipped: "
                      f"debounced ({round(now - last, 1)}s ago)", flush=True)
                return {"status": "skipped", "reason": "debounced",
                        "seconds_since_last": round(now - last, 1)}
            if conv_lock_for(cid, pid).locked():
                print(f"[prewarm] persona={pid} reason={reason} skipped: "
                      f"chat-in-flight", flush=True)
                return {"status": "skipped", "reason": "chat-in-flight"}
            prewarm_state["inflight"].add(key)
            prewarm_state["last_started"][key] = now
        try:
            built = build_prefix_payload(pid, source, conv=conv)
            if built is None:
                print(f"[prewarm] persona={pid} reason={reason} skipped: "
                      f"chat disabled or persona gone", flush=True)
                return {"status": "skipped", "reason": "chat-disabled"}
            messages, tools, offered, _gate = built
            t0 = time.monotonic()
            try:
                res = brain.prewarm(llm_settings(), messages, tools=tools,
                                    label=f"riko-prewarm-{pid}")
            except _brain.NoResidentModel:
                # docs/MODEL_AUTO.md: 'auto' never loads a model for a warm.
                # Everything parked/cold -> skip quietly; the caller's 202
                # contract is unchanged and the next resident model (or the
                # real turn itself) does the warming.
                print(f"[prewarm] persona={pid} reason={reason} skipped: "
                      f"no resident model", flush=True)
                return {"status": "skipped", "reason": "no-resident-model"}
            except Exception as exc:  # noqa: BLE001 — a warm never fails
                print(f"[prewarm] persona={pid} reason={reason} FAILED: "
                      f"{str(exc)[:200]}", flush=True)
                return {"status": "error", "reason": str(exc)[:200]}
            ms = int((time.monotonic() - t0) * 1000)
            # print, not the riko.hub logger: the container's stdout only
            # carries print/uvicorn output (same channel as [hub] startup)
            print(f"[prewarm] persona={pid} reason={reason} tools={len(offered)} "
                  f"prompt_tokens={res.get('prompt_tokens')} "
                  f"cached_tokens={res.get('cached_tokens')} ms={ms}", flush=True)
            return {"status": "warmed", "ms": ms, "tools_offered": len(offered),
                    "prompt_tokens": res.get("prompt_tokens"),
                    "cached_tokens": res.get("cached_tokens")}
        finally:
            with prewarm_lock:
                prewarm_state["inflight"].discard(key)

    def await_prewarm(pid: str) -> float:
        """Block while persona `pid` has a prewarm in flight, up to
        prewarm_state['turn_wait_s'] (default PREWARM_TURN_WAIT_S), then
        proceed anyway. Returns the seconds waited (0.0 when nothing was
        in flight). Called from run_chat_turn while holding
        persona_lock_for(pid): prewarm never takes that lock, so this
        cannot deadlock — and once the lock is held a fresh warm is skipped
        as 'chat-in-flight', so the wait can never ping-pong. Poll instead
        of Event to stay race-free with the warm thread's own bookkeeping.
        Log on the print channel like every other [prewarm] line."""
        limit = float(prewarm_state.get("turn_wait_s")
                      or PREWARM_TURN_WAIT_S)
        step = 0.1
        waited = 0.0
        while True:
            with prewarm_lock:
                busy = pid in prewarm_state["inflight"]
            if not busy or waited >= limit:
                break
            time.sleep(step)
            waited += step
        waited = round(waited, 1)
        if waited >= step:
            if busy:
                print(f"[prewarm] persona={pid} turn waited {waited}s — warm "
                      f"still in flight, proceeding anyway", flush=True)
            else:
                print(f"[prewarm] persona={pid} turn waited {waited}s for the "
                      f"in-flight warm (reusing its cache)", flush=True)
        return waited

    @app.post("/api/chat/prewarm")
    async def post_chat_prewarm(request: Request):
        """Warm the LLM prompt cache for a persona's NEXT turn (202
        immediately; the LLM request runs in the background and its answer
        is discarded). Clients fire this on their wake word / voice capture
        start — the seconds of recording + ASR are exactly the lead time a
        cold ~30k-token prefix needs (owner report 'she takes quite a while
        to respond', docs/API.md "Chat prewarm")."""
        try:
            raw = await request.body()
            body = json.loads(raw) if raw else {}
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        # docs/WEBCHAT.md: optional conversation_id — warm THAT chat (its
        # persona, its window); the web chat fires it on composer focus
        conv = None
        conv_id = str(body.get("conversation_id") or "").strip()
        if conv_id:
            conv = store.get_conversation(conv_id)
            if conv is None:
                return err(404, "conversation not found")
            persona_id = conv["persona"]
        else:
            persona_id = str(body.get("persona") or "").strip()
            if not persona_id:
                persona_id = str(store.active() or "").strip()
        if not persona_id or store.get_persona(persona_id) is None:
            return err(404, "persona not found")
        source = str(body.get("source") or "")[:64]
        if conv is not None and not source:
            source = _conv.SOURCE_WEBCHAT
        reason = str(body.get("reason") or "manual")[:32]
        threading.Thread(target=prewarm_persona,
                         args=(persona_id, source, reason),
                         kwargs={"conv": conv},
                         daemon=True).start()
        content = {"status": "accepted", "persona": persona_id}
        if conv is not None:
            content["conversation_id"] = conv["id"]
        return JSONResponse(status_code=202, content=content)

    @app.get("/api/prompt/breakdown")
    def get_prompt_breakdown(persona: str = "", source: str = "",
                             text: str = ""):
        """Token-ish size breakdown of the prompt a real turn would send
        next from `source` (docs/API.md "Prompt cache layout") — read-only,
        sends nothing. est_tokens ~= chars/4; the server's tokenizer is the
        authority. The volatile post-history blocks and the user message are
        per-turn and deliberately not part of the cached prefix. `text`
        simulates the newest user message for MCP tool-pack gating
        (docs/API.md "Tool-pack gating") — which packs come in OUT of the
        base set shows in `mcp_gating.packs`."""
        pid = persona.strip() or str(store.active() or "").strip()
        persona_row = store.get_persona(pid) if pid else None
        if persona_row is None:
            return err(404, "persona not found")
        _specs: list = []
        if text.strip():
            if not llm_settings().get("base_url"):
                return err(409, "chat disabled (llm.enabled off or api key unset)")
            _specs, offered_names, _caps = build_turn_specs(
                pid, tools_settings(), memory_settings(),
                client_source=source, gate_texts=[text], gate_record=False)
            tools = openai_tools([s for s in _specs if s.available])
            gate_report = list(_caps.get("gate_report") or [])
        else:
            built = build_prefix_payload(pid, source)
            if built is None:
                return err(409, "chat disabled (llm.enabled off or api key unset)")
            _messages, tools, offered_names, gate_report = built
        # HA1-PREWARM: client tool names leave the stable block (see
        # build_stable_system); rebuild them for this view — exactly from
        # the turn's specs, or from the online client set for the no-text
        # path (which went through build_prefix_payload).
        client_offered = [s.name for s in _specs
                          if getattr(s, "source", "") == "client"]
        if not _specs:
            _online = {s.name for s in clients_hub.online_tool_specs(source)}
            client_offered = [n for n in offered_names if n in _online]
        parts = build_stable_system(persona_row, offered_names,
                                    client_offered)
        stable_chars = sum(len(t) for _label, t in parts)
        # the joined separator between blocks (not stored anywhere else)
        stable_chars += 2 * max(len(parts) - 1, 0)
        max_history = int(llm_settings().get("max_history") or 40)
        history = store.recent_messages(pid, max_history)
        # LAT2: what a real turn actually SENDS is the M2 window (rolling
        # summary + min(memory.recent_messages, llm.max_history) messages),
        # not the raw max_history slice — reporting the store's 200-message
        # fetch made every breakdown overstate the prompt. Report the real
        # window and the recall block the turn would build.
        mem_cfg = memory_settings()
        turn_mem = _recall.build_turn_memory(
            store, embed_holder, persona_id=pid, text=text.strip(),
            mem_cfg=mem_cfg, max_history=max_history, history=history,
            auto_remember=bool(mem_cfg.get("auto_remember", True)),
            tools_offered=any(getattr(s, "name", "") == "remember"
                              for s in (_specs if text.strip() else [])),
            include_recall=bool(text.strip()))
        win_chars = sum(len(str(m.get("content") or ""))
                        for m in turn_mem["window_messages"])
        win_by_role: dict = {}
        for m in turn_mem["window_messages"]:
            row = win_by_role.setdefault(str(m.get("role") or "?"),
                                         {"count": 0, "chars": 0})
            row["count"] += 1
            row["chars"] += len(str(m.get("content") or ""))
        by_role: dict = {}
        for m in history:
            row = by_role.setdefault(m.get("role") or "?",
                                     {"count": 0, "chars": 0})
            row["count"] += 1
            row["chars"] += len(str(m.get("content") or ""))
        hist_chars = sum(r["chars"] for r in by_role.values())
        recall_block = str(turn_mem.get("recall_block") or "")
        # HA1: 'history' used to report the raw llm.max_history store fetch
        # (owner saw 'history.count: 200' on a turn that sent 16+summary).
        # The block now leads with what the turn ACTUALLY sends — the M2
        # window — with the rolling-summary size spelled out and the raw
        # slice kept as a subordinate row.
        summary_chars = sum(
            len(str(m.get("content") or ""))
            for m in turn_mem["window_messages"]
            if str(m.get("content") or "").startswith(
                "Earlier in this conversation:"))
        recall = {
            "included": bool(text.strip()),
            "est_tokens": (len(recall_block) // 4 + 4) if recall_block else 0,
            "facts_used": len(turn_mem.get("used_fact_ids") or []),
            "episodes_used": len(turn_mem.get("used_episode_ids") or []),
            "preview": recall_block[:600],
        }
        packs: dict = {}
        for t in tools:
            name = (t.get("function") or {}).get("name") or "?"
            if name.startswith("mcp_"):
                grp = "mcp:" + name[4:].split("__", 1)[0]
            elif name in _ha_meta.META_TOOL_NAMES:
                # HA1 meta-tools: they ARE the Home Assistant pack, just
                # compact — keep them out of the hub:core bucket so the
                # owner can compare the meta cost against the raw pack
                grp = "mcp:homeassistant:meta"
            else:
                # LAT2: split the hub bucket by gated group (hub:core,
                # hub:music, …); client tools keep their kind + group
                g = _tool_gate.hub_group_for(name)
                if "__" in name:
                    kind = name.split("__", 1)[0]
                    grp = f"client:{kind}" + (f":{g}" if g else ":core")
                else:
                    grp = f"hub:{g}" if g else "hub:core"
            p = packs.setdefault(grp, {"tools": 0, "chars": 0})
            p["tools"] += 1
            p["chars"] += len(json.dumps(t, ensure_ascii=False))
        tools_chars = sum(p["chars"] for p in packs.values())
        return {
            "persona": pid, "source": source,
            "mcp_gating": {"packs": gate_report},
            "tool_groups": {g: p for g, p in sorted(packs.items())},
            "stable_prefix": {
                "chars": stable_chars, "est_tokens": stable_chars // 4,
                "blocks": [{"label": label, "chars": len(text),
                            "est_tokens": len(text) // 4}
                           for label, text in parts]},
            "window": {"count": len(turn_mem["window_messages"]),
                       "window_size": turn_mem["window_size"],
                       "chars": win_chars, "est_tokens": win_chars // 4,
                       "by_role": win_by_role,
                       "summary": any(str(m.get("content") or "").startswith(
                           "Earlier in this conversation:")
                           for m in turn_mem["window_messages"])},
            "recall": recall,
            "history": {"count": len(turn_mem["window_messages"]),
                        "window_size": turn_mem["window_size"],
                        "chars": win_chars, "est_tokens": win_chars // 4,
                        "by_role": win_by_role,
                        "summary_chars": summary_chars,
                        "max_history": max_history,
                        "raw_store_slice": {"count": len(history),
                                            "chars": hist_chars},
                        "note": "count/chars = the window a real turn "
                                "actually sends (rolling summary + last "
                                "window_size messages), NOT the raw "
                                "llm.max_history store fetch"},
            "tools": {"count": len(tools), "chars": tools_chars,
                      "est_tokens": tools_chars // 4, "by_pack": packs},
            "total_est_tokens": (stable_chars + win_chars + tools_chars
                                 + len(recall_block)) // 4,
        }

    @app.post("/api/chat")
    async def post_chat(request: Request):
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        text = str(body.get("text") or "").strip()
        if not text:
            return err(422, "text is required")
        source = str(body.get("source") or "")
        override = str(body.get("persona") or "")
        speak = body.get("speak", True) is not False  # default true (docs/VOICE.md)
        voice = bool(body.get("voice"))  # speech-recognised text (docs/API.md)
        # docs/SOLOIST.md "Music starts after her announcement": the sender
        # (the embodied desktop client) says it will speak the reply itself
        # — spotify_play then queues instead of starting, and the reply
        # carries music_after_speech for the client to claim after speech.
        speak_client = body.get("speak_client") is True
        norm = normalize_switch_text(text)
        # docs/WEBCHAT.md: optional conversation_id. Absent -> the active
        # (or `persona`) persona's Main chat, exactly as before. A web chat
        # runs with ITS persona (a `persona` override is a 422 — switch with
        # PATCH); the persona-switch phrase only acts in Main chats.
        conv_id = str(body.get("conversation_id") or "").strip()
        conv = None
        if conv_id:
            conv = store.get_conversation(conv_id)
            if conv is None:
                return err(404, f"no conversation '{conv_id}'")
            if override and override != conv["persona"]:
                return err(422, "persona cannot be overridden for a "
                                "conversation; switch its persona with PATCH "
                                "/api/conversations/{id}")
            override = conv["persona"]

        def turn():  # blocking section: store + LLM, one turn per persona at a time
            target = match_switch(norm) if (conv is None or _conv.is_main(conv)) \
                else None
            if target:  # switch: activate, greet, store nothing
                # the switch line is an owner message in the chat it was
                # typed into — cancel_on chat.user_message timers honour it
                old_active = store.active()
                if old_active and old_active != target:
                    cancel_timers_on_event(old_active, "chat.user_message",
                                           "user_message")
                if store.set_active(target):
                    bump_state()
                persona = store.get_persona(target) or {}
                reply = persona.get("greeting") or f"{persona.get('name', target)} here."
                # docs/BODY.md: a switch greets with a wave when the online
                # body set can do it and the persona is embodied.
                greet_actions = (
                    [{"name": "wave", "at": 0.0}]
                    if persona.get("embodied", True)
                    and "wave" in clients_hub.body_actions()
                    else [])
                greet_spoken = _speech.speech_text(reply)
                audio_url = None
                if (speak and greet_spoken.strip() and tts_on()
                        and (persona.get("voice") or {}).get("mode") != "off"):
                    audio_url = (f"/api/personas/{target}/greeting/audio"
                                 f"?v={persona.get('voice_version', 1)}")
                events.publish("turn_started", persona=target, source=source)
                events.publish("turn_finished", persona=target,
                               message_id=None, emotion=None,
                               actions=greet_actions)
                return ("ok", {"reply": reply, "persona": target, "switched": True,
                               "emotion": None, "tools_used": [], "actions": greet_actions,
                               "speech": greet_spoken,
                               "message_ids": [], "state_version": store.version(),
                               "timers_set": [], "audio_url": audio_url})

            pid = override or store.active()
            if not store.persona_exists(pid):
                return ("err", 404, f"no persona '{pid}'")
            # docs/TIMERS.md cancel hook: an owner message in this persona's
            # chat cancels their timers that asked to die on chat.user_message
            # (inside the lock, so it also catches timers claimed but not yet
            # run; a FIRED timer's own turn never runs this hook)
            cid = conv["id"] if conv else _conv.main_id(pid)
            with conv_lock_for(cid, pid):
                cancel_timers_on_event(pid, "chat.user_message", "user_message",
                                       conversation_id=cid)
                return run_chat_turn(pid, text, source, speak, voice,
                                     speak_client=speak_client,
                                     conv=conv if conv and not _conv.is_main(conv)
                                     else None)

        kind, *rest = await run_in_threadpool(turn)
        return rest[0] if kind == "ok" else err(rest[0], rest[1])


    # ── conversations (docs/WEBCHAT.md WC1, docs/API.md "Conversations") ──
    # Main chats ('main-<pid>', one per persona) are what the desktop/Show
    # talk in; web chats ('c_…') are the chat page's sessions. The SSE turn
    # route streams through the SAME run_chat_turn as /api/chat.
    app.state.conversation_streams = {}   # cid -> live TurnStream (tests/ops)
    app.state.conv_notify = conv_notify
    app.state.sse_ping_s = _conv.HEARTBEAT_S

    def _bool_param(raw, default=False):
        if raw is None or str(raw).strip() == "":
            return default
        return str(raw).strip().lower() in ("1", "true", "yes", "on")

    @app.get("/api/conversations")
    def get_conversations(request: Request):
        q = request.query_params
        try:
            limit = min(500, max(1, int(q.get("limit") or 50)))
        except ValueError:
            return err(400, "limit must be an integer")
        archived = _bool_param(q.get("archived"))
        before = str(q.get("before") or "").strip()
        return {"conversations": store.list_conversations(
            archived=archived, limit=limit, before=before)}

    @app.post("/api/conversations", status_code=201)
    async def post_conversation(request: Request):
        try:
            raw = await request.body()
            body = json.loads(raw) if raw.strip() else {}
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        pid = str(body.get("persona") or "").strip() or store.active()
        if not store.persona_exists(pid):
            return err(404, f"no persona '{pid}'")
        title = " ".join(str(body.get("title") or "").split())[:200]
        cid = _conv.new_chat_id()
        while store.get_conversation(cid) is not None:   # astronomically rare
            cid = _conv.new_chat_id()
        conv = store.create_conversation(
            cid, pid, "chat", title=title,
            title_source="owner" if title else "",
            temporary=bool(body.get("temporary")))
        conv_notify.changed(cid, "created")
        return JSONResponse(conv, status_code=201)

    # WC3: these two are registered BEFORE /api/conversations/{id} so the
    # literal paths never match as a conversation id
    @app.get("/api/conversations/capabilities")
    def get_conversation_capabilities():
        """{images, model}: the RESOLVED model's /v1/models capabilities
        (docs/WEBCHAT.md; 60 s cache, unknown -> images false)."""
        return model_caps.get(llm_settings())

    @app.get("/api/conversations/search")
    def get_conversation_search(request: Request):
        q = str(request.query_params.get("q") or "").strip()[:200]
        try:
            limit = min(100, max(1, int(request.query_params.get("limit") or 20)))
        except ValueError:
            return err(400, "limit must be an integer")
        if not q:
            return {"results": []}
        return {"results": store.search_conversations(
            q, _conv.fts_query(q), _conv.like_escape(q), limit)}

    @app.get("/api/conversations/{conversation_id}")
    def get_conversation(conversation_id: str):
        conv = store.get_conversation(conversation_id)
        return conv if conv else err(404, f"no conversation '{conversation_id}'")

    @app.patch("/api/conversations/{conversation_id}")
    async def patch_conversation(conversation_id: str, request: Request):
        conv = store.get_conversation(conversation_id)
        if conv is None:
            return err(404, f"no conversation '{conversation_id}'")
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        fields: dict = {}
        if "title" in body:
            title = " ".join(str(body.get("title") or "").split())[:200]
            if not title:
                return err(422, "title must not be empty")
            fields.update(title=title, title_source="owner")
        if "persona" in body:
            pid = str(body.get("persona") or "").strip()
            if conv["kind"] == "main" and pid != conv["persona"]:
                # a Main chat IS its persona's (docs/WEBCHAT.md decision 2)
                return err(409, "a Main chat cannot switch persona; open "
                                "the other persona's Main chat instead")
            if not store.persona_exists(pid):
                return err(422, f"no persona '{pid}'")
            fields["persona"] = pid
        if "temporary" in body:
            if conv["kind"] == "main" and body.get("temporary"):
                return err(409, "a Main chat cannot be temporary")
            fields["temporary"] = bool(body.get("temporary"))
        for key in ("archived", "pinned"):
            if key in body:
                fields[key] = bool(body.get(key))
        updated = store.update_conversation(conversation_id, **fields)
        if fields:
            conv_notify.changed(conversation_id, "updated")
        return updated

    @app.delete("/api/conversations/{conversation_id}", status_code=204)
    def delete_conversation(conversation_id: str):
        conv = store.get_conversation(conversation_id)
        if conv is None:
            return err(404, f"no conversation '{conversation_id}'")
        if conv["kind"] == "main":
            return err(409, "a Main chat cannot be deleted; clear it with "
                            "DELETE /api/history?persona=")
        # its open timers can never fire into it again
        doomed = [t["id"] for t in store.find_open_timers(conv["persona"])
                  if timer_conversation(t) == conversation_id]
        for row in store.cancel_timer_rows(doomed):
            _publish_cancelled(row, "conversation_deleted")
        gone = store.delete_conversation(conversation_id)
        att_files.remove_conversation(conversation_id)   # WC3 uploads
        if gone:
            mids, eids = gone
            delete_message_audio(mids)
            for eid in eids:
                events.publish("episode_changed", id=eid, op="deleted")
        conv_notify.changed(conversation_id, "deleted")
        bump_state()
        return Response(status_code=204)

    @app.get("/api/conversations/{conversation_id}/messages")
    def get_conversation_messages(conversation_id: str, request: Request):
        conv = store.get_conversation(conversation_id)
        if conv is None:
            return err(404, f"no conversation '{conversation_id}'")
        try:
            after = max(0, int(request.query_params.get("after") or 0))
            before = int(request.query_params.get("before") or 0)
            limit = min(500, max(1, int(request.query_params.get("limit") or 50)))
        except ValueError:
            return err(400, "after, before and limit must be integers")
        if before > 0:
            messages = store.messages_before(conv["persona"], before, limit,
                                             conversation_id=conversation_id)
        else:
            messages = store.messages_after(conv["persona"], after, limit,
                                            conversation_id=conversation_id)
        for m in messages:   # same speech fill as GET /api/history
            if m["role"] == "assistant" and not m["speech"]:
                m["speech"] = _speech.speech_text(m["content"])
        return {"messages": messages, "conversation": conv}

    @app.delete("/api/conversations/{conversation_id}/messages/{message_id}",
                status_code=204)
    def delete_conversation_message(conversation_id: str, message_id: int):
        msg = store.get_message(message_id)
        if not msg or msg.get("conversation_id") != conversation_id:
            return err(404, f"no message {message_id} in '{conversation_id}'")
        delete_message_audio([message_id])
        store.delete_messages([message_id])
        events.publish("history_changed", persona=msg["persona"],
                       ids=[message_id], op="deleted",
                       conversation_id=conversation_id)
        conv_notify.changed(conversation_id, "message")
        bump_state()
        return Response(status_code=204)

    # ── WC3 helpers (docs/WEBCHAT.md "WC3 hub extras") ─────────────────
    ATT_SWEEP_EVERY_S = 600.0
    att_sweep_state = {"last": -1e18}

    def sweep_attachments(force: bool = False) -> int:
        """Delete uploads never sent (or whose message is gone) older than
        24 h, rows and files. Runs at startup and at most every 10 min on
        upload; tests call app.state.sweep_attachments(force=True)."""
        now = time.monotonic()
        if not force and now - att_sweep_state["last"] < ATT_SWEEP_EVERY_S:
            return 0
        att_sweep_state["last"] = now
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(seconds=_att.SWEEP_AGE_S)).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale = store.stale_attachments(cutoff)
        for a in stale:
            att_files.remove(a["conversation_id"], a["id"])
        store.delete_attachment_rows([a["id"] for a in stale])
        if stale:
            log.info("[webchat] swept %d unclaimed attachment(s)", len(stale))
        return len(stale)

    app.state.sweep_attachments = sweep_attachments
    app.state.att_files = att_files
    app.state.model_caps = model_caps

    def resolve_turn_attachments(cid: str, raw) -> tuple[list | None, str]:
        """The body's `attachments` (ids, or objects with an id) -> stored
        attachment metas of THIS chat, or (None, error)."""
        if raw in (None, ""):
            return [], ""
        if not isinstance(raw, list) or len(raw) > 10:
            return None, "attachments must be a list of at most 10 ids"
        out = []
        for item in raw:
            aid = item.get("id") if isinstance(item, dict) else item
            if not _att.valid_id(aid):
                return None, "invalid attachment id"
            row = store.get_attachment(cid, str(aid))
            if row is None:
                return None, f"unknown attachment '{aid}' in this chat"
            out.append(_att.meta(row))
        return out, ""

    def image_gate(atts: list) -> str:
        """'' or the 422 detail when an image rides a turn the resolved
        model can't see (checked BEFORE any LLM call)."""
        if not any(a["kind"] == "image" for a in atts):
            return ""
        caps = model_caps.get(llm_settings())
        if caps.get("images"):
            return ""
        return (f"the current model ({caps.get('model') or 'unknown'}) "
                "cannot see images")

    def stream_turn_response(conversation_id: str, conv: dict, request: Request,
                             run):
        """The SSE plumbing every web-chat turn shares (chat / regenerate /
        edit): `run(stream, cur_conv)` runs INSIDE the conversation lock on
        a worker thread and returns run_chat_turn's result tuple."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()

        def emit(event, data):
            try:
                loop.call_soon_threadsafe(queue.put_nowait, (event, data))
            except RuntimeError:   # loop gone (hub shutting down)
                pass

        stream = _conv.TurnStream(emit)
        streams = app.state.conversation_streams

        def work():
            res = ("err", 500, "turn did not run")
            try:
                pid = conv["persona"]
                with conv_lock_for(conversation_id, pid):
                    if stream.cancelled:   # the page left while we queued
                        res = ("err", 499, "client went away before the turn")
                        return
                    cur = store.get_conversation(conversation_id)
                    if cur is None:
                        res = ("err", 404, "conversation was deleted")
                        return
                    pid = cur["persona"]
                    streams[conversation_id] = stream
                    try:
                        cancel_timers_on_event(pid, "chat.user_message",
                                               "user_message",
                                               conversation_id=conversation_id)
                        res = run(stream, cur)
                    finally:
                        if streams.get(conversation_id) is stream:
                            streams.pop(conversation_id, None)
            except Exception as e:   # never leave the page hanging
                log.exception("[webchat] turn failed conversation=%s",
                              conversation_id)
                res = ("err", 500, f"{type(e).__name__}: {e}")
            finally:
                if res[0] == "ok":
                    data = res[1]
                    mids = data.get("message_ids") or []
                    done = {
                        "reply": data["reply"], "speech": data["speech"],
                        "emotion": data["emotion"], "message_ids": mids,
                        "assistant_message_id": mids[-1] if mids else None,
                        "tools_used": data["tools_used"],
                        "conversation_id": conversation_id,
                        "persona": data["persona"],
                        **({"stopped": True} if data.get("stopped") else {})}
                    # WC3: the auto title rides `done` when it is already
                    # known; a fresh chat's arrives later as
                    # conversation_changed (the memory worker writes it)
                    now_conv = store.get_conversation(conversation_id) or {}
                    if now_conv.get("title_source") == "auto" and now_conv.get("title"):
                        done["title"] = now_conv["title"]
                    emit("done", done)
                else:
                    emit("error", {"error": str(res[2]), "code": int(res[1])})
                emit(None, None)

        threading.Thread(target=work, name=f"webchat-{conversation_id}",
                         daemon=True).start()

        async def watch_disconnect():
            # the request body is already read, so the next ASGI message is
            # http.disconnect — the Stop button / a closed tab
            try:
                while True:
                    msg = await request.receive()
                    if msg.get("type") == "http.disconnect":
                        stream.cancel()
                        return
            except Exception:
                stream.cancel()

        async def frames():
            watcher = asyncio.create_task(watch_disconnect())
            ping = float(app.state.sse_ping_s or _conv.HEARTBEAT_S)
            try:
                while True:
                    try:
                        event, data = await asyncio.wait_for(queue.get(), ping)
                    except asyncio.TimeoutError:
                        yield _conv.SSE_PING
                        continue
                    if event is None:
                        return
                    yield _conv.sse_event(event, data)
            finally:
                watcher.cancel()
                # a generator closed before the turn ended = client gone
                stream.cancel()

        return StreamingResponse(
            frames(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    async def _json_body(request: Request):
        try:
            raw = await request.body()
            body = json.loads(raw) if raw.strip() else {}
        except Exception:
            return None, err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return None, err(400, "body must be a JSON object")
        return body, None

    def _turn_conv(conversation_id: str):
        conv = store.get_conversation(conversation_id)
        if conv is None:
            return None, err(404, f"no conversation '{conversation_id}'")
        if not store.persona_exists(conv["persona"]):
            return None, err(404, f"no persona '{conv['persona']}'")
        return conv, None

    @app.post("/api/conversations/{conversation_id}/chat")
    async def post_conversation_chat(conversation_id: str, request: Request):
        """One web-chat turn as an SSE stream (docs/WEBCHAT.md, docs/API.md
        "Conversations"): start / delta / tool / replace / done | error,
        `: ping` while quiet. A client disconnect cancels the turn between
        deltas; the partial reply is stored with ' …(stopped)'. WC3:
        `attachments` = ids uploaded to THIS chat."""
        body, bad = await _json_body(request)
        if bad is not None:
            return bad
        text = str(body.get("text") or "").strip()
        conv, bad = _turn_conv(conversation_id)
        if bad is not None:
            return bad
        atts, why = resolve_turn_attachments(conversation_id,
                                             body.get("attachments"))
        if atts is None:
            return err(422, why)
        if not text and not atts:
            return err(422, "text is required")
        why = image_gate(atts)
        if why:
            return err(422, why)
        return stream_turn_response(
            conversation_id, conv, request,
            lambda stream, cur: run_chat_turn(
                cur["persona"], text, _conv.SOURCE_WEBCHAT, False, False,
                conv=cur, stream=stream, attachments=atts))

    def _tail(conversation_id: str, pid: str, n: int = 2) -> list:
        return store.recent_messages(pid, n, conversation_id=conversation_id)

    def _drop_rows(conversation_id: str, persona: str, ids: list) -> None:
        if not ids:
            return
        delete_message_audio(ids)
        store.delete_messages(ids)
        events.publish("history_changed", persona=persona, ids=ids,
                       op="deleted", conversation_id=conversation_id)

    def _regen_plan(conversation_id: str, pid: str):
        """(user_row, [assistant ids to delete]) or (None, why): the newest
        row must be the last assistant reply (deleted) or the last user
        message itself (a failed turn — rerun without deleting)."""
        rows = _tail(conversation_id, pid, 2)
        if not rows:
            return None, "nothing to regenerate"
        last = rows[-1]
        if last["role"] == "user":
            return (last, []), ""
        if last["role"] == "assistant" and len(rows) == 2 \
                and rows[0]["role"] == "user":
            return (rows[0], [last["id"]]), ""
        return None, "the last message is not a reply to a user message"

    @app.post("/api/conversations/{conversation_id}/regenerate")
    async def post_conversation_regenerate(conversation_id: str, request: Request):
        """WC3: delete the last assistant reply (only when it is the newest
        row) and rerun the turn on the last user message — SSE like /chat.
        409 when there is nothing to regenerate."""
        await request.body()
        conv, bad = _turn_conv(conversation_id)
        if bad is not None:
            return bad
        plan, why = _regen_plan(conversation_id, conv["persona"])
        if plan is None:
            return err(409, why)
        atts = [_att.meta(a) for a in (plan[0].get("attachments") or [])]
        why = image_gate(atts)
        if why:
            return err(422, why)

        def run(stream, cur):
            # re-check under the lock: a turn may have landed meanwhile
            p2, why2 = _regen_plan(conversation_id, cur["persona"])
            if p2 is None or p2[0]["id"] != plan[0]["id"]:
                return ("err", 409, why2 or "the chat changed; reload it")
            user_row, doomed = p2
            _drop_rows(conversation_id, cur["persona"], doomed)
            return run_chat_turn(
                cur["persona"], str(user_row.get("content") or ""),
                _conv.SOURCE_WEBCHAT, False, False, conv=cur, stream=stream,
                attachments=[_att.meta(a) for a in
                             (user_row.get("attachments") or [])],
                reuse_user=user_row)

        return stream_turn_response(conversation_id, conv, request, run)

    def _last_user(conversation_id: str, pid: str) -> dict | None:
        for m in reversed(store.recent_messages(pid, 50,
                                                conversation_id=conversation_id)):
            if m["role"] == "user":
                return m
        return None

    @app.post("/api/conversations/{conversation_id}/edit")
    async def post_conversation_edit(conversation_id: str, request: Request):
        """WC3: `{message_id, text, attachments?}` — only the LAST user
        message may be edited (else 409). It and everything after it are
        deleted, then the turn reruns with the new text (SSE). Without
        `attachments` the message keeps its own."""
        body, bad = await _json_body(request)
        if bad is not None:
            return bad
        conv, bad = _turn_conv(conversation_id)
        if bad is not None:
            return bad
        try:
            mid = int(body.get("message_id"))
        except (TypeError, ValueError):
            return err(422, "message_id must be an integer")
        text = str(body.get("text") or "").strip()
        msg = store.get_message(mid)
        if not msg or msg.get("conversation_id") != conversation_id:
            return err(404, f"no message {mid} in '{conversation_id}'")
        last = _last_user(conversation_id, conv["persona"])
        if msg["role"] != "user" or last is None or last["id"] != mid:
            return err(409, "only the last user message can be edited")
        if "attachments" in body:
            atts, why = resolve_turn_attachments(conversation_id,
                                                 body.get("attachments"))
            if atts is None:
                return err(422, why)
        else:
            atts = [_att.meta(a) for a in (msg.get("attachments") or [])]
        if not text and not atts:
            return err(422, "text is required")
        why = image_gate(atts)
        if why:
            return err(422, why)

        def run(stream, cur):
            last2 = _last_user(conversation_id, cur["persona"])
            if last2 is None or last2["id"] != mid:
                return ("err", 409, "only the last user message can be edited")
            doomed = [m["id"] for m in store.messages_after(
                cur["persona"], mid - 1, 500, conversation_id=conversation_id)
                if m["id"] >= mid]
            _drop_rows(conversation_id, cur["persona"], doomed)
            return run_chat_turn(
                cur["persona"], text, _conv.SOURCE_WEBCHAT, False, False,
                conv=cur, stream=stream, attachments=atts)

        return stream_turn_response(conversation_id, conv, request, run)

    @app.post("/api/conversations/{conversation_id}/attachments", status_code=201)
    async def post_conversation_attachment(conversation_id: str,
                                           file: UploadFile = File(...)):
        """WC3 upload: multipart `file` -> 201 {id, name, kind, mime, size}.
        Kind by magic bytes (images) / extension + utf-8 (text); the id is
        ours, the client's file name is display-only. WC4 documents: the
        text is extracted HERE (threadpool, 30 s budget) into an `<id>.txt`
        sidecar and the response adds `chars`."""
        conv = store.get_conversation(conversation_id)
        if conv is None:
            return err(404, f"no conversation '{conversation_id}'")
        data = await file.read(_att.UPLOAD_MAX + 1)
        await file.close()
        name = _att.display_name(file.filename)
        if not data:
            return err(422, "empty file")
        if len(data) > _att.UPLOAD_MAX:
            return err(413, "attachments are limited to 20 MiB (documents) / "
                            "8 MiB (images) / 256 KiB (text)")
        try:
            info = _att.classify(data, name)
            text = None
            if info["kind"] == "document":   # WC4 hook: hub/doc_extract.py
                text = await asyncio.wait_for(
                    run_in_threadpool(_doc.extract, data, _att.ext_of(name)),
                    timeout=_doc.BUDGET_S + 5)
        except _att.AttachmentError as e:
            return err(e.status, e.detail)
        except asyncio.TimeoutError:
            return err(422, "the document took too long to read")
        att_id = _att.new_id()
        att_files.write(conversation_id, att_id, data)
        if text is not None:
            att_files.write_text(conversation_id, att_id, text)
        row = store.add_attachment(att_id, conversation_id, name,
                                   info["kind"], info["mime"], len(data))
        try:
            sweep_attachments()
        except Exception:   # housekeeping must never fail an upload
            log.exception("[webchat] attachment sweep failed")
        out = _att.meta(row)
        if text is not None:
            out["chars"] = len(text)
        return JSONResponse(out, status_code=201)

    @app.get("/api/conversations/{conversation_id}/attachments/{att_id}")
    def get_conversation_attachment(conversation_id: str, att_id: str,
                                    as_: str = Query("", alias="as")):
        """The upload (images inline, text/documents as a download with the
        real mime). WC4: `?as=text` -> the extracted text (text/plain)."""
        if not _att.valid_id(att_id):
            return err(404, "unknown attachment")
        row = store.get_attachment(conversation_id, att_id)
        data = att_files.read(conversation_id, att_id) if row else None
        if row is None or data is None:
            return err(404, "unknown attachment")
        if as_ == "text":
            body = att_files.text(conversation_id, att_id) \
                if row["kind"] != "image" else None
            if body is None:
                return err(404, "this attachment has no text")
            stem = row["name"].rsplit(".", 1)[0] if "." in row["name"] else row["name"]
            return Response(content=body.encode("utf-8"),
                            media_type="text/plain; charset=utf-8", headers={
                "Content-Disposition": _att.content_disposition("text", stem + ".txt"),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "private, max-age=3600"})
        if as_:
            return err(422, "as must be 'text'")
        if row["kind"] == "image":
            ctype = _att.sniff_image(data) or "application/octet-stream"
        elif row["kind"] == "document":
            ctype = row["mime"] or "application/octet-stream"
        else:
            ctype = "text/plain; charset=utf-8"
        return Response(content=data, media_type=ctype, headers={
            "Content-Disposition": _att.content_disposition(row["kind"], row["name"]),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=3600"})

    @app.get("/api/conversations/{conversation_id}/export.md")
    def get_conversation_export(conversation_id: str):
        conv = store.get_conversation(conversation_id)
        if conv is None:
            return err(404, f"no conversation '{conversation_id}'")
        msgs, after = [], 0
        while True:
            page = store.conversation_messages_from(conversation_id, after, 500)
            msgs += page
            if len(page) < 500:
                break
            after = page[-1]["id"]
        names = {p["id"]: p["name"] for p in store.list_personas()}
        md = _conv.export_markdown(conv, msgs, names, now_iso())
        slug = _conv.slugify(conv.get("title") or "", fallback=conversation_id)
        return Response(content=md.encode("utf-8"),
                        media_type="text/markdown; charset=utf-8",
                        headers={"Content-Disposition":
                                 f'attachment; filename="{slug}.md"'})

    # ── touch (docs/TOUCH.md) ───────────────────────────────────────────
    @app.post("/api/touch")
    async def post_touch(request: Request):
        """One physical touch from a body client. Fast no-LLM answers for
        mode off / cooldown / 10-min limit / busy / always-silent kinds;
        otherwise she gets ONE short in-character sentence (no tools) and
        the reply rides the same storage/audio path as a chat reply. A
        silently-ignored touch still lands as a grey system note plus a
        meta.silent assistant line — never a fake user message."""
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        kind_ = str(body.get("kind") or "")
        bad = _touch.validate(kind_)
        if bad:
            return err(400, bad)
        held = body.get("hold_ms", body.get("held_ms"))   # TOUCH.md: hold_ms
        held_ms = (float(held) if isinstance(held, (int, float))
                   and not isinstance(held, bool) else None)
        part = str(body.get("part") or "").strip() or None
        # R2: the page zone's hub_event payload — folded into the reaction
        # prompt below so the Hub LLM sees the event string. Defensive
        # truncation mirrors desktop.py's 200-char cap.
        hub_raw = body.get("hub_event")
        hub_event = (str(hub_raw).strip()[:200]
                     if hub_raw not in (None, "") else None)
        # R3 (docs/TOUCH.md "R3 hub notes"): the desktop sends `speak` for
        # zone parts only — True asks for the spoken path, False for a fast
        # silent answer; absent keeps the pre-R3 behaviour byte-for-byte.
        speak_raw = body.get("speak")
        speak = speak_raw if isinstance(speak_raw, bool) else None

        def work() -> tuple:
            pid = (str(body.get("persona") or "")
                   or str(body.get("persona_id") or "") or store.active())
            if not store.persona_exists(pid):
                return ("err", 404, f"no persona '{pid}'")
            cfg = touch_settings()
            mode = str(cfg.get("mode") or "quiet")
            # R4 (docs/TOUCH.md "R4 zone feelings"): the zone rule only
            # fires for a zone part with a pat/poke/tickle; a saved
            # FEELING is what the model reacts from (the LLM path), and
            # the R3 `speak` flag still decides when no feeling is set.
            zone_hit = (part in _touch.ZONE_PARTS
                        and kind_ in _touch.ZONE_KINDS)
            zone_feeling = (str((cfg.get("zone_feelings") or {}).get(part)
                                or "") if zone_hit else "")
            zone_feel_flag = bool(zone_hit and zone_feeling)
            # R5 (docs/TOUCH.md "R5 zone cooldown"): the zone lane is the
            # zone-part taps WITH a saved feeling; both zones share it and
            # it carries its own cooldown_s / max_per_10min values. Every
            # other touch (blank-feeling zone taps, speak:true taps, hold/
            # grab/release, non-zone parts) stays in the general lane.
            lane = "zone" if zone_feel_flag else "general"
            # R7 (docs/TOUCH.md "R7 zone names"): the zone's display name
            # replaces the part name in '(the ... specifically)' for EVERY
            # kind that reaches the LLM (hold/release included); blank =
            # the built-in name. Non-zone parts pass part_label=None so
            # their prompt stays byte-identical.
            zone_names = cfg.get("zone_names")
            zone_custom = (_touch.clean_zone_name(zone_names.get(part))
                           if part in _touch.ZONE_PARTS
                           and isinstance(zone_names, dict) else "")
            part_label = (_touch.zone_label(part, zone_names)
                          if part in _touch.ZONE_PARTS else None)
            note_meta = {"kind": kind_, "mode": mode, "held_ms": held_ms,
                         "part": part, "lane": lane}
            if zone_feel_flag:
                note_meta["zone_feeling"] = True
            if zone_custom:
                note_meta["part_label"] = zone_custom

            def note_row(reason, spoken_row=None):
                """System note + the short silent assistant line (or the
                already-stored reaction), then bump. -> state_version."""
                store.add_message(pid, "system", _touch.note_text(kind_, mode),
                                  "touch", meta={
                                      "touch": {**note_meta, "reason": reason,
                                                "note": True}})
                if spoken_row is None:
                    store.add_message(pid, "assistant", _touch.silent_line(reason),
                                      "touch", meta={
                                          "touch": {**note_meta,
                                                    "silent": True,
                                                    "reason": reason}})
                bump_state()
                return store.version()

            lock = persona_lock_for(pid)
            have_lock = lock.acquire(blocking=False)
            try:
                now = datetime.now(timezone.utc)
                # R5: the gate runs on THIS lane's values only — the zone
                # lane never reads the general cooldown/limit and vice
                # versa. The scan is bounded by max(window, lane cooldown)
                # so the 10-min count and the cooldown check both fit.
                lane_cool = float(cfg.get("zone_cooldown_s" if lane == "zone"
                                          else "cooldown_s") or 0)
                since_iso = (now - timedelta(
                    seconds=max(_touch.RATE_WINDOW_S, lane_cool))
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
                # The scan bound follows the cooldown, but the rate LIMIT
                # only ever counts rows inside the 10-min window — with a
                # long cooldown the scan reaches back further than the
                # window and would otherwise overcount (base 3c7d60b cut
                # at now - RATE_WINDOW_S).
                window_cutoff = (now - timedelta(
                    seconds=_touch.RATE_WINDOW_S)
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
                spoken = store.spoken_touch_times(pid, lane=lane,
                                                  since_iso=since_iso)
                reason = _touch.gate(
                    mode, kind_, held_ms,
                    cooldown_s=lane_cool,
                    last_spoken_iso=spoken[0] if spoken else None,
                    now_epoch=time.time(),
                    spoken_in_window=sum(1 for iso in spoken
                                         if iso >= window_cutoff),
                    max_per_10min=cfg.get("zone_max_per_10min"
                                          if lane == "zone"
                                          else "max_per_10min"),
                    busy=not have_lock,
                    # R3/R4: a zone feeling (or an explicit speak:true)
                    # skips ONLY the speech_allowed check; mode_off /
                    # cooldown / limit / busy still win above it.
                    force_speak=zone_hit
                    and (bool(zone_feeling) or speak is True))
                if reason != "llm":
                    return ("ok", _touch.touch_reply(
                        reason, note_row(reason), mode=mode))

                # ── R4 zone rule: a saved feeling forces the LLM path;
                # without one the R3 speak flag still decides ──────────
                if zone_hit and not zone_feeling and speak is False:
                    # fast silent answer: note row, no LLM
                    return ("ok", _touch.touch_reply(
                        "silent_kind", note_row("silent_kind"), mode=mode))

                # ── the one-sentence reaction turn (persona lock held) ──
                persona = store.get_persona(pid)
                settings = llm_settings()
                touch_meta = {"kind": kind_, "mode": mode,
                              "held_ms": held_ms, "part": part,
                              "hub_event": hub_event, "lane": lane}
                if zone_feel_flag:
                    touch_meta["zone_feeling"] = True
                if zone_custom:
                    touch_meta["part_label"] = zone_custom
                # custom animations split EXACTLY like chat's
                # run_chat_turn: every name stays playable for
                # parse_actions, but the body prompt offers only kept
                # moves (custom_actions) and lists drafts separately
                # (draft_actions) — docs/TOUCH.md R4
                custom_rows = store.list_animations(pid, anim_sha(pid))
                custom_playable = [r["name"] for r in custom_rows]
                custom_moves = sorted(r["name"] for r in custom_rows
                                      if r["status"] == "kept")
                custom_drafts = sorted(r["name"] for r in custom_rows
                                       if r["status"] != "kept")
                body_actions = (clients_hub.body_actions()
                                if persona.get("embodied", True) else [])
                try:
                    # R4: every touch turn gets the emotion-tag rule when
                    # the persona has emotes on — same blocks chat leads
                    # with (build_stable_system), bytes identical with and
                    # without a zone feeling.
                    sys_parts = [persona["system_prompt"]]
                    if persona.get("emotes"):
                        sys_parts.append(_emotion.PROMPT_RULE)
                    sys_parts.append(_touch.system_line())
                    messages = [{"role": "system",
                                 "content": "\n\n".join(sys_parts)}]
                    max_history = int(settings.get("max_history") or 40)
                    messages += [{"role": m["role"], "content": m["content"]}
                                 for m in store.recent_messages(pid, max_history)
                                 if str(m.get("content") or "").strip()]
                    if body_actions:
                        # R4: the action list rides ONE system message
                        # AFTER the history, mirroring chat's volatile
                        # body block (run_chat_turn) — kept moves as
                        # custom_actions, drafts as draft_actions
                        messages.append({"role": "system",
                                         "content": _body.body_prompt(
                                             body_actions,
                                             custom_actions=custom_moves,
                                             draft_actions=custom_drafts)})
                    messages.append({"role": "user",
                                     "content": _touch.reaction_prompt(
                                         kind_, held_ms, part, hub_event,
                                         feeling=zone_feeling or None,
                                         part_label=part_label)})
                    raw = brain.chat(settings, messages)
                except Exception as e:
                    log.info("[touch] LLM failed persona=%s kind=%s: %s",
                             pid, kind_, e)
                    return ("ok", _touch.touch_reply(
                        "llm_error", note_row("llm_error"), mode=mode))
                emotion, answer = _emotion.parse_emotion(raw)
                answer, actions, ignored = _body.parse_actions(
                    answer, body_actions, custom_actions=custom_playable)
                if ignored:
                    log.info("[touch] ignored_actions persona=%s names=%s",
                             pid, ",".join(ignored))
                if not answer.strip():
                    answer = _brain.EMPTY_REPLY
                spoken_text = _speech.speech_text(answer)
                if not spoken_text.strip() and not _speech.emote_only(answer):
                    # emote-only answers stay silent (docs/VOICE.md);
                    # anything else wordless speaks the placeholder
                    spoken_text = _speech.speech_text(_brain.EMPTY_REPLY)
                note_id = store.add_message(
                    pid, "system", _touch.note_text(kind_, mode), "touch",
                    meta={"touch": {**touch_meta, "reason": "llm", "note": True}})
                assistant_id = store.add_message(
                    pid, "assistant", answer, "touch", emotion=emotion,
                    actions=actions, speech=spoken_text,
                    meta={"touch": {**touch_meta, "note_id": note_id}})
                bump_state()
                audio_url = None
                if (spoken_text.strip() and tts_on()
                        and (persona.get("voice") or {}).get("mode") != "off"):
                    audio_url = f"/api/messages/{assistant_id}/audio"
                if actions:
                    # the page plays the gesture even when the client's own
                    # mode makes audio local (docs/TOUCH.md: hub fires action,
                    # page plays it)
                    events.publish("action", persona_id=pid, emotion=emotion,
                                   actions=actions, touch=touch_meta)
                return ("ok", _touch.touch_reply(
                    "llm", store.version(), spoke=True, text=answer,
                    emotion=emotion, actions=actions, audio_url=audio_url,
                    audio_stream_url=stream_url_for(audio_url), mode=mode))
            finally:
                if have_lock:
                    lock.release()

        kind_, *rest = await run_in_threadpool(work)
        return rest[0] if kind_ == "ok" else err(rest[0], rest[1])

    # ── timer routes (docs/TIMERS.md H) ─────────────────────────────────
    def timer_public(row: dict) -> dict:
        """API view: no captured snapshot (its settings carry the api_key —
        write-only, like GET /api/settings never returns it). `asked` and
        `chain_depth` come out of the snapshot (docs/TIMERS.md additions)."""
        tz = effective_timezone()
        out = {k: v for k, v in row.items() if k != "captured"}
        cap = row.get("captured") or {}
        out["asked"] = bool(cap.get("asked"))
        out["chain_depth"] = int(cap.get("chain_depth") or 0)
        out["timezone"] = effective_timezone_name()
        try:
            due = datetime.strptime(row["due_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc)
            out["due_at_local"] = _timers.to_local(due, tz)
        except ValueError:
            out["due_at_local"] = row["due_at"]
        return out

    @app.get("/api/timers")
    def get_timers(status: str = ""):
        rows = store.list_timers()
        if status:
            rows = [r for r in rows if r["status"] == status]
        return {"timers": [timer_public(r) for r in rows]}

    @app.delete("/api/timers/{timer_id}")
    def delete_timer(timer_id: int):
        row = store.get_timer(timer_id)
        if row is None:
            return err(404, f"no timer {timer_id}")
        done = store.cancel_timer_rows([timer_id])
        if not done:
            return err(409, f"timer {timer_id} is {row['status']}, not cancellable")
        _publish_cancelled(done[0], "request")
        bump_state()
        return {"cancelled": timer_id, "label": row["label"]}

    @app.post("/api/chat/read")
    async def post_chat_read(request: Request):
        """The client says the owner READ this persona's chat: cancels that
        persona's timers whose cancel_on names chat.read (docs/TIMERS.md)."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        pid = str(body.get("persona_id") or "") or store.active()
        if not store.persona_exists(pid):
            return err(404, f"no persona '{pid}'")
        rows = cancel_timers_on_event(pid, "chat.read", "chat_read")
        return {"cancelled": [r["id"] for r in rows]}

    # ── custom animation routes (docs/SELF_ANIMATION.md) ─────────────────
    def anim_resolve_sha(persona_id: str, model: str) -> str:
        """`model` query: '' / 'current' → this persona's live avatar model;
        anything else is a literal model_sha256 (e.g. 'default')."""
        m = str(model or "").strip().lower()
        return anim_sha(persona_id) if m in ("", "current") else m

    @app.get("/api/personas/{persona_id}/animations")
    def get_animations(persona_id: str, model: str = "current",
                       status: str = "all"):
        if not store.persona_exists(persona_id):
            return err(404, f"no persona '{persona_id}'")
        if status not in ("all", "kept", "draft"):
            return err(422, "status must be all, kept or draft")
        if model not in ("", "current", "all"):
            sha = anim_resolve_sha(persona_id, model)
            rows = store.list_animations(persona_id, model_sha256=sha,
                                         status=None if status == "all" else status)
            return {"model_sha256": sha, "animations": rows}
        current = anim_sha(persona_id)
        rows = store.list_animations(
            persona_id,
            model_sha256=None if model == "all" else current,
            status=None if status == "all" else status)
        return {"model_sha256": current, "animations": rows}

    @app.post("/api/personas/{persona_id}/animations", status_code=201)
    async def post_animations(persona_id: str, request: Request):
        if not store.persona_exists(persona_id):
            return err(404, f"no persona '{persona_id}'")
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        try:
            clean, notes = _animations.validate_animation(body)
        except ValueError as e:
            return err(422, str(e))
        sha = anim_sha(persona_id)
        status = "kept" if animations_settings().get("auto_keep") else "draft"
        row = store.add_animation(persona_id, sha, clean, status=status)
        if row is None:
            return err(409, f"an animation named '{clean['name']}' already "
                            "exists on this model")
        events.publish("animations_changed", persona_id=persona_id,
                       model_sha256=sha)
        return {"animation": row, "clamped": notes,
                "lint": _animations.lint_animation(body, clean)}

    @app.put("/api/personas/{persona_id}/animations/{name}")
    async def put_animation(persona_id: str, name: str, request: Request,
                            model: str = ""):
        if not store.persona_exists(persona_id):
            return err(404, f"no persona '{persona_id}'")
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        unknown = [k for k in body if k not in ("name", "description", "status")]
        if unknown:
            return err(422, "only name, description and status are editable")
        sha = anim_resolve_sha(persona_id, model)
        if store.get_animation(persona_id, name, sha) is None:
            return err(404, f"no animation '{name}' on this model")
        new_name = body.get("name")
        if new_name is not None:
            if not isinstance(new_name, str) or \
                    not _animations.NAME_RE.match(new_name):
                return err(422, "name must match ^[a-z][a-z0-9_]{1,31}$")
            if new_name in _animations.reserved_names():
                return err(422, f"name '{new_name}' is reserved (built-in "
                                "gesture/action name)")
            new_name = None if new_name == name else new_name
        description = body.get("description")
        if description is not None:
            if not isinstance(description, str):
                return err(422, "description must be a string")
            description = description.strip()[:_animations.MAX_DESCRIPTION_CHARS]
        status = body.get("status")
        if status is not None and status not in ("kept", "draft"):
            return err(422, 'status must be "kept" or "draft"')
        row, cerr = store.update_animation(persona_id, name, sha,
                                           new_name=new_name,
                                           description=description,
                                           status=status)
        if cerr == "conflict":
            return err(409, f"an animation named '{body.get('name')}' "
                            "already exists on this model")
        if cerr == "missing" or row is None:
            return err(404, f"no animation '{name}' on this model")
        events.publish("animations_changed", persona_id=persona_id,
                       model_sha256=sha)
        return {"animation": row}

    @app.delete("/api/personas/{persona_id}/animations/{name}",
                status_code=204)
    def delete_animation_route(persona_id: str, name: str, model: str = ""):
        if not store.persona_exists(persona_id):
            return err(404, f"no persona '{persona_id}'")
        sha = anim_resolve_sha(persona_id, model)
        if store.delete_animation(persona_id, name, sha) is None:
            return err(404, f"no animation '{name}' on this model")
        events.publish("animations_changed", persona_id=persona_id,
                       model_sha256=sha)
        return Response(status_code=204)

    @app.post("/api/personas/{persona_id}/animations/{name}/preview")
    def preview_animation(persona_id: str, name: str, model: str = ""):
        """Publishes the play action through the same event channel chat
        replies/actions ride, so the page and desktop preview it right away."""
        if not store.persona_exists(persona_id):
            return err(404, f"no persona '{persona_id}'")
        sha = anim_resolve_sha(persona_id, model)
        row = store.get_animation(persona_id, name, sha)
        if row is None:
            return err(404, f"no animation '{name}' on this model")
        action = {"name": name, "at": 0.0,
                  "type": "gesture", "custom": True, "preview": True}
        if row.get("kind") == _animations.KIND_VRMA:
            # generated clip: the desktop downloads the file (cached by
            # persona/name) instead of receiving keyframes inline
            action["vrma_url"] = (f"/api/personas/{persona_id}/animations/"
                                  f"{name}/vrma")
            action["duration_s"] = row["duration_s"]
            action["loop"] = row["loop"]
        else:
            # carry the animation inline too (SELF_ANIMATION.md): the page
            # may not have refreshed its cache since this appeared
            inline = _anim_tools.inline_animation_doc({
                k: row[k] for k in ("name", "description", "duration_s",
                                    "loop", "ease", "keyframes") if k in row})
            if inline is not None:
                action["animation"] = inline
        events.publish("action", persona_id=persona_id, emotion=None,
                       actions=[action])
        # honest delivery (the owner asked): the play only lands if a desktop
        # app is online to forward it. Still 200 — the event is published, and
        # any other live-events follower (Android) rides it too.
        online = any(c.get("kind") == "desktop"
                     for c in clients_hub.online_clients())
        out = {"ok": True, "delivered": online, "persona_id": persona_id,
               "name": name, "model_sha256": sha}
        if not online:
            out["reason"] = "no desktop online"
        return out

    @app.get("/api/personas/{persona_id}/animations/{name}/vrma")
    def get_animation_vrma(persona_id: str, name: str):
        """The stored .vrma bytes of a generated animation (Round M2).
        Model-independent — no model parameter. Bearer-auth like every
        /api/ route; the desktop downloads and caches by persona/name."""
        if not store.persona_exists(persona_id):
            return err(404, f"no persona '{persona_id}'")
        n = _animations.normalize_name(name)
        if not n:
            return err(400, "name must match ^[a-z][a-z0-9_]{1,31}$")
        data = store.get_animation_vrma(persona_id, n, "")
        if data is None:
            row = store.get_animation(persona_id, n, "")
            if row is None:
                return err(404, f"no generated (vrma) animation '{n}' for "
                                "this persona")
            return err(404, f"the stored clip file for '{n}' is missing on "
                            "disk")
        return Response(content=data, media_type="application/octet-stream",
                        headers={"Cache-Control": "no-store",
                                 "Content-Disposition":
                                     f'inline; filename="{n}.vrma"'})

    @app.get("/api/settings")
    def get_settings():
        return settings_response()

    @app.put("/api/settings")
    async def put_settings(request: Request):
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        saved_llm = stored_llm()
        llm = body.get("llm")
        if llm is not None:
            if not isinstance(llm, dict):
                return err(422, "llm must be an object")
            # blank base_url / model / reasoning_effort = "unset this override,
            # fall back to the default" (model's default is RIKO_LLM_MODEL or 'auto')
            for key in ("base_url", "model", "reasoning_effort"):
                if key in llm:
                    value = str(llm[key] or "").strip()
                    if value:
                        saved_llm[key] = value
                    else:
                        saved_llm.pop(key, None)
            # api_key is write-only and NEVER blanked by accident: an empty/absent
            # api_key leaves the stored key alone; only clear_api_key: true removes
            # it (then the env default applies — no way to force a keyless LLM).
            # HA1 prefix-cache diagnostics (docs/API.md "Chat prewarm"):
            # opt-in per-call [llm-prompt] hash lines in hub/brain.py
            if "debug_prompt_hash" in llm:
                saved_llm["debug_prompt_hash"] = bool(llm["debug_prompt_hash"])
            if "api_key" in llm:
                value = str(llm["api_key"] or "")
                if value.strip():
                    saved_llm["api_key"] = value
            if llm.get("clear_api_key"):
                saved_llm.pop("api_key", None)
            for key, lo in (("temperature", 0.0), ("max_tokens", 1), ("max_history", 1)):
                if key in llm:
                    try:
                        num = float(llm[key])
                    except (TypeError, ValueError):
                        return err(422, f"{key} must be a number")
                    if num < lo:
                        return err(422, f"{key} must be >= {lo}")
                    saved_llm[key] = int(num) if key != "temperature" else num
            # RG1 (docs/RUNAWAY_GUARD.md R4): llm.runaway_guard — the page
            # sends only changed keys; a null value removes the override
            # (blank = default). Bounds keep a typo from disarming the guard.
            if "runaway_guard" in llm:
                rg = llm["runaway_guard"]
                if not isinstance(rg, dict):
                    return err(422, "llm.runaway_guard must be an object")
                cur_rg = saved_llm.get("runaway_guard")
                cur_rg = (dict(_runaway.GUARD_DEFAULTS)
                          if not isinstance(cur_rg, dict) else dict(cur_rg))
                for key, val in rg.items():
                    if key not in _runaway.GUARD_DEFAULTS:
                        return err(422,
                                   f"llm.runaway_guard.{key} is not a known key")
                    if val is None:            # blank on the page = default
                        cur_rg.pop(key, None)
                        continue
                    if key == "enabled":
                        if not isinstance(val, bool):
                            return err(422, "llm.runaway_guard.enabled must be a boolean")
                        cur_rg[key] = val
                    elif key == "loop_ratio":
                        try:
                            num = float(val)
                        except (TypeError, ValueError):
                            return err(422, "llm.runaway_guard.loop_ratio must be a number")
                        if not (1.0 <= num <= 64.0):
                            return err(422, "llm.runaway_guard.loop_ratio must be between 1 and 64")
                        cur_rg[key] = num
                    elif key == "loop_repeats":
                        if isinstance(val, bool) or not isinstance(val, int):
                            try:
                                num = float(val)
                            except (TypeError, ValueError):
                                return err(422, "llm.runaway_guard.loop_repeats must be an integer")
                            if num != int(num):
                                return err(422, "llm.runaway_guard.loop_repeats must be an integer")
                            val = int(num)
                        if not (2 <= val <= 100):
                            return err(422, "llm.runaway_guard.loop_repeats must be between 2 and 100")
                        cur_rg[key] = val
                    elif key in ("max_reply_chars", "max_reasoning_chars"):
                        hi = 500000 if key == "max_reply_chars" else 1000000
                        if isinstance(val, bool) or not isinstance(val, int):
                            try:
                                num = float(val)
                            except (TypeError, ValueError):
                                return err(422, f"llm.runaway_guard.{key} must be an integer")
                            if num != int(num):
                                return err(422, f"llm.runaway_guard.{key} must be an integer")
                            val = int(num)
                        if not (500 <= val <= hi):
                            return err(422, f"llm.runaway_guard.{key} must be between 500 and {hi}")
                        cur_rg[key] = val
                    elif key == "max_attempt_seconds":
                        try:
                            num = float(val)
                        except (TypeError, ValueError):
                            return err(422, "llm.runaway_guard.max_attempt_seconds must be a number")
                        if not (5.0 <= num <= 3600.0):
                            return err(422, "llm.runaway_guard.max_attempt_seconds must be between 5 and 3600")
                        cur_rg[key] = num
                saved_llm["runaway_guard"] = cur_rg
            if "extra_body" in llm:
                if not isinstance(llm["extra_body"], dict):
                    return err(422, "extra_body must be a JSON object")
                saved_llm["extra_body"] = llm["extra_body"]
            store.set_json("llm", saved_llm)
            brain.invalidate()  # settings changed: re-resolve model 'auto'
            model_caps.invalidate()
        if "switch_phrases" in body:
            phrases = body["switch_phrases"]
            if not isinstance(phrases, list) or not all(isinstance(p, str) for p in phrases):
                return err(422, "switch_phrases must be a list of strings")
            cleaned = [p.strip().lower() for p in phrases if p.strip()]
            # [] means "reset", not "no phrases": keywords/names always switch
            if cleaned:
                store.set_json("switch_phrases", cleaned)
            else:
                store.del_json("switch_phrases")
        if "tts" in body:
            tts = body["tts"]
            if not isinstance(tts, dict):
                return err(422, "tts must be an object")
            saved_tts = stored_tts()
            # blank base_url / parallel_note = "unset the override, back to
            # the RIKO_TTS_* default" — same rule as the llm block.
            for key in ("base_url", "parallel_note"):
                if key in tts:
                    value = str(tts[key] or "").strip()
                    if value:
                        saved_tts[key] = value
                    else:
                        saved_tts.pop(key, None)
            if "enabled" in tts:
                if not isinstance(tts["enabled"], bool):
                    return err(422, "tts.enabled must be a boolean")
                saved_tts["enabled"] = tts["enabled"]
            if "timeout" in tts:
                try:
                    num = float(tts["timeout"])
                except (TypeError, ValueError):
                    return err(422, "tts.timeout must be a number")
                if num < 1:
                    return err(422, "tts.timeout must be >= 1")
                saved_tts["timeout"] = int(num)
            store.set_json("tts", saved_tts)
        if "tools" in body:
            tools = body["tools"]
            if not isinstance(tools, dict):
                return err(422, "tools must be an object")
            saved_tools = stored_tools()
            # blank searxng_url = "unset the override, back to the
            # RIKO_SEARXNG_URL default" — same rule as the llm/tts blocks.
            for key in _TOOLS_BLANK_MEANS_UNSET:
                if key in tools:
                    value = str(tools[key] or "").strip()
                    if value:
                        saved_tools[key] = value
                    else:
                        saved_tools.pop(key, None)
            for key in ("enabled", "allow_private_fetch"):
                if key in tools:
                    if not isinstance(tools[key], bool):
                        return err(422, f"tools.{key} must be a boolean")
                    saved_tools[key] = tools[key]
            for key, lo, hi in (("max_steps", 1, 32), ("max_seconds", 5, 600),
                                ("max_result_chars", 500, 100000),
                                ("fetch_page_max_chars", 500, 100000),
                                ("turn_budget_chars", 2000, 400000)):
                if key in tools:
                    try:
                        num = int(tools[key])
                    except (TypeError, ValueError):
                        return err(422, f"tools.{key} must be an integer")
                    if not lo <= num <= hi:
                        return err(422, f"tools.{key} must be between {lo} and {hi}")
                    saved_tools[key] = num
            if "units" in tools:
                units_val = str(tools["units"] or "").strip().lower()
                if not units_val:
                    saved_tools.pop("units", None)   # blank = back to the default
                elif units_val == "imperial":
                    saved_tools["units"] = "us"      # legacy alias (docs/API.md)
                elif units_val not in ("auto", "metric", "uk", "us"):
                    return err(422, "tools.units must be auto, metric, uk or us")
                else:
                    saved_tools["units"] = units_val
            for qty_key, allowed in (
                    ("units_temperature", ("celsius", "fahrenheit")),
                    ("units_wind", ("kmh", "mph", "ms", "kn")),
                    ("units_precipitation", ("mm", "inch"))):
                if qty_key in tools:
                    q_val = str(tools[qty_key] or "").strip().lower()
                    if not q_val:
                        saved_tools.pop(qty_key, None)  # blank = from the preset
                    elif q_val not in allowed:
                        return err(422, f"tools.{qty_key} must be one of "
                                        f"{' | '.join(allowed)} (or blank)")
                    else:
                        saved_tools[qty_key] = q_val
            if "permissions" in tools:
                perms = tools["permissions"]
                if not isinstance(perms, dict):
                    return err(422, "tools.permissions must be an object")
                cleaned_perms: dict[str, str] = {}
                for name, perm in perms.items():
                    if perm is None:  # null removes the explicit override
                        continue      # -> back to the risk-based default
                    if str(perm) not in ("always", "ask", "never"):
                        return err(422, f"permission for '{name}' must be "
                                        "always, ask, never or null")
                    cleaned_perms[str(name)[:80]] = str(perm)
                saved_tools["permissions"] = cleaned_perms
            store.set_json("tools", saved_tools)
        if "memory" in body:
            mem = body["memory"]
            if not isinstance(mem, dict):
                return err(422, "memory must be an object")
            saved_mem = stored_memory()
            for key in ("enabled", "auto_remember"):
                if key in mem:
                    if not isinstance(mem[key], bool):
                        return err(422, f"memory.{key} must be a boolean")
                    saved_mem[key] = mem[key]
            if "prompt_budget_tokens" in mem:
                raw = mem["prompt_budget_tokens"]
                if isinstance(raw, bool) or not isinstance(raw, (int, float)) \
                        or not 100 <= int(raw) <= 4000:
                    return err(422, "memory.prompt_budget_tokens must be "
                                    "an integer between 100 and 4000")
                saved_mem["prompt_budget_tokens"] = int(raw)
            # round M2 knobs (docs/CONVERSATION_MEMORY.md): same blank/bool/
            # int discipline as above; blank embedder = server default,
            # "none"/"off" = keyword recall only.
            for key in ("summaries", "reflect"):
                if key in mem:
                    if not isinstance(mem[key], bool):
                        return err(422, f"memory.{key} must be a boolean")
                    saved_mem[key] = mem[key]
            for key, lo, hi in (("recent_messages", 4, 100),
                                ("episode_gap_minutes", 5, 24 * 60),
                                ("recall_budget_tokens", 100, 4000)):
                if key in mem:
                    raw = mem[key]
                    if isinstance(raw, bool) or not isinstance(raw, (int, float)) \
                            or not lo <= int(raw) <= hi:
                        return err(422, f"memory.{key} must be an integer "
                                        f"between {lo} and {hi}")
                    saved_mem[key] = int(raw)
            if "embedder" in mem:
                val = str(mem["embedder"] or "").strip()
                saved_mem["embedder"] = val[:60]
            store.set_json("memory", saved_mem)
        if "timers" in body:
            tmr = body["timers"]
            if not isinstance(tmr, dict):
                return err(422, "timers must be an object")
            saved_tmr = stored_timers()
            if "allow_chaining" in tmr:
                if not isinstance(tmr["allow_chaining"], bool):
                    return err(422, "timers.allow_chaining must be a boolean")
                saved_tmr["allow_chaining"] = tmr["allow_chaining"]
            store.set_json("timers_settings", saved_tmr)
        if "touch" in body:
            tch = body["touch"]
            if not isinstance(tch, dict):
                return err(422, "touch must be an object")
            saved_tch = stored_touch()
            if "zone_replies" in tch:
                # R4: R3's verbatim zone replies are gone — say so exactly
                return err(422, "touch.zone_replies was replaced by "
                                "touch.zone_feelings")
            # any stored R3 leftover goes on every touch PUT (never read)
            saved_tch.pop("zone_replies", None)
            if "mode" in tch:
                if tch["mode"] not in _touch.MODES:
                    return err(422, "touch.mode must be one of off, quiet, chatty")
                saved_tch["mode"] = tch["mode"]
            if "cooldown_s" in tch:
                raw = tch["cooldown_s"]
                if isinstance(raw, bool) or not isinstance(raw, (int, float)) \
                        or not 0 <= float(raw) <= 3600:
                    return err(422, "touch.cooldown_s must be a number "
                                    "between 0 and 3600")
                saved_tch["cooldown_s"] = float(raw)
            if "max_per_10min" in tch:
                raw = tch["max_per_10min"]
                if isinstance(raw, bool) or not isinstance(raw, (int, float)) \
                        or not 0 <= int(raw) <= 100:
                    return err(422, "touch.max_per_10min must be an integer "
                                    "between 0 and 100")
                saved_tch["max_per_10min"] = int(raw)
            # R5 (docs/TOUCH.md "R5 zone cooldown"): the zone lane's own
            # cooldown set — validated exactly like the general pair.
            if "zone_cooldown_s" in tch:
                raw = tch["zone_cooldown_s"]
                if isinstance(raw, bool) or not isinstance(raw, (int, float)) \
                        or not 0 <= float(raw) <= 3600:
                    return err(422, "touch.zone_cooldown_s must be a number "
                                    "between 0 and 3600")
                saved_tch["zone_cooldown_s"] = float(raw)
            if "zone_max_per_10min" in tch:
                raw = tch["zone_max_per_10min"]
                if isinstance(raw, bool) or not isinstance(raw, (int, float)) \
                        or not 0 <= int(raw) <= 100:
                    return err(422, "touch.zone_max_per_10min must be an "
                                    "integer between 0 and 100")
                saved_tch["zone_max_per_10min"] = int(raw)
            if "zone_feelings" in tch:
                # R4 (docs/TOUCH.md "R4 zone feelings"): per-zone feelings
                # the model reacts from. Same validation R3 gave
                # zone_replies: object of known zones only; strings,
                # cleaned; > 300 chars is a 422 (never truncated); partial
                # updates merge per key; "" clears that zone.
                zf = tch["zone_feelings"]
                if not isinstance(zf, dict):
                    return err(422, "touch.zone_feelings must be an object")
                for z in zf:
                    if z not in _touch.ZONE_PARTS:
                        return err(422, f"touch.zone_feelings: unknown zone "
                                        f"'{z}'")
                saved_zf = saved_tch.get("zone_feelings")
                if not isinstance(saved_zf, dict):
                    saved_zf = {}
                for z, val in zf.items():
                    if not isinstance(val, str):
                        return err(422, f"touch.zone_feelings.{z} must be "
                                        f"a string")
                    cleaned = _touch.clean_feeling(val)
                    if len(cleaned) > _touch.ZONE_FEELING_MAX:
                        return err(422, f"touch.zone_feelings.{z} must be at "
                                        f"most {_touch.ZONE_FEELING_MAX} "
                                        f"characters")
                    saved_zf[z] = cleaned
                saved_tch["zone_feelings"] = saved_zf
            if "zone_names" in tch:
                # R7 (docs/TOUCH.md "R7 zone names"): per-zone display
                # names read after "the" in the reaction prompt. Same
                # validation as zone_feelings: object of known zones only;
                # strings, cleaned; > 40 chars is a 422 (never truncated);
                # partial updates merge per key; "" clears that zone back
                # to the built-in name.
                znm = tch["zone_names"]
                if not isinstance(znm, dict):
                    return err(422, "touch.zone_names must be an object")
                for z in znm:
                    if z not in _touch.ZONE_PARTS:
                        return err(422, f"touch.zone_names: unknown zone "
                                        f"'{z}'")
                saved_zn = saved_tch.get("zone_names")
                if not isinstance(saved_zn, dict):
                    saved_zn = {}
                for z, val in znm.items():
                    if not isinstance(val, str):
                        return err(422, f"touch.zone_names.{z} must be "
                                        f"a string")
                    cleaned = _touch.clean_zone_name(val)
                    if len(cleaned) > _touch.ZONE_NAME_MAX:
                        return err(422, f"touch.zone_names.{z} must be at "
                                        f"most {_touch.ZONE_NAME_MAX} "
                                        f"characters")
                    saved_zn[z] = cleaned
                saved_tch["zone_names"] = saved_zn
            store.set_json("touch", saved_tch)
        if "reading" in body:
            rdg = body["reading"]
            if not isinstance(rdg, dict):
                return err(422, "reading must be an object")
            saved_rdg = stored_reading()
            if "max_upload_mb" in rdg:
                # blank = unset the override, back to the default (512 MB)
                raw = rdg["max_upload_mb"]
                if raw is None or (isinstance(raw, str) and not raw.strip()):
                    saved_rdg.pop("max_upload_mb", None)
                else:
                    try:
                        num = float(raw)
                    except (TypeError, ValueError):
                        return err(422, "reading.max_upload_mb must be a number")
                    if not 1 <= num <= 8192:
                        return err(422, "reading.max_upload_mb must be "
                                        "between 1 and 8192")
                    saved_rdg["max_upload_mb"] = int(num)
            store.set_json("reading", saved_rdg)
        if "animations" in body:
            an = body["animations"]
            if not isinstance(an, dict):
                return err(422, "animations must be an object")
            saved_an = stored_animations()
            if "auto_keep" in an:
                if not isinstance(an["auto_keep"], bool):
                    return err(422, "animations.auto_keep must be a boolean")
                saved_an["auto_keep"] = an["auto_keep"]
            store.set_json("animations_settings", saved_an)
        if "mcp" in body:
            mcp = body["mcp"]
            if not isinstance(mcp, dict):
                return err(422, "mcp must be an object")
            if "servers" in mcp:
                saved_mcp = stored_mcp()
                try:
                    cleaned_servers = validate_mcp_servers(
                        mcp["servers"], saved_mcp.get("servers") or [])
                except ValueError as e:
                    return err(422, str(e))
                saved_mcp["servers"] = cleaned_servers
                store.set_json("mcp", saved_mcp)
                try:
                    # sync the EFFECTIVE list: an env-defaulted Home Assistant
                    # server stays when the saved list does not name one
                    mcp_manager.sync(mcp_servers())
                except Exception as e:  # never fail the save on the reconnect
                    events.publish("mcp_error", error=f"{type(e).__name__}: {e}"[:300])
        if "timezone" in body:
            # docs/TIMERS.md H: the zone timer times and spoken times use.
            # blank = unset → the server TZ (compose sets TZ).
            tz_val = str(body["timezone"] or "").strip()
            if not tz_val:
                store.del_json("timezone")
            elif not _timers.valid_timezone(tz_val):
                return err(422, f"'{tz_val}' is not a valid IANA timezone "
                                "(e.g. Europe/London)")
            else:
                store.set_json("timezone", tz_val)
        if "location" in body:
            # docs/API.md "Weather": the resolved place the web page picked
            # from GET /api/geocode. null / {} / blank name = unset → the
            # RIKO_LOCATION env default (or no location at all).
            loc = body["location"]
            if loc is None or loc == {}:
                store.del_json("location")
            elif not isinstance(loc, dict):
                return err(422, "location must be an object or null")
            else:
                saved_loc = stored_location()
                name = str(loc.get("name") or "").strip()
                if "name" in loc and not name:
                    for k in LOCATION_PLACE_KEYS:
                        saved_loc.pop(k, None)   # blank = env default / none
                elif any(k in loc for k in ("name", "latitude", "longitude")):
                    # a full resolved pick replaces the whole place block
                    try:
                        lat = float(str(loc.get("latitude")))
                        lon = float(str(loc.get("longitude")))
                    except (TypeError, ValueError):
                        return err(422, "location.latitude/longitude must be "
                                        "numbers (pick a match from the search)")
                    if not -90 <= lat <= 90 or not -180 <= lon <= 180:
                        return err(422, "location latitude/longitude out of range")
                    if not name:
                        return err(422, "location.name is required with a place")
                    new_loc = {"name": name[:200], "latitude": lat, "longitude": lon}
                    for k in ("timezone", "country", "country_code", "admin1"):
                        new_loc[k] = str(loc.get(k) or "").strip()[:100]
                    saved_loc = {**saved_loc, **new_loc}
                store.set_json("location", saved_loc)
        if "spotify" in body:
            # music phase 1 (docs/SPOTIFY_NOTES.md): schema keys only. The
            # tokens are NEVER written through here (they live in
            # spotify_tokens, written by the connect flow), and an empty
            # client_id NEVER wipes the saved one — api_key semantics.
            sp = body["spotify"]
            if not isinstance(sp, dict):
                return err(422, "spotify must be an object")
            saved_sp = stored_spotify()
            if str(sp.get("client_id") or "").strip():
                saved_sp["client_id"] = str(sp["client_id"]).strip()[:120]
            if sp.get("clear_client_id"):
                saved_sp.pop("client_id", None)
            if "device_name" in sp:
                name = str(sp["device_name"] or "").strip()
                if name:
                    saved_sp["device_name"] = name[:60]
                else:
                    saved_sp.pop("device_name", None)   # blank = 'Riko'
            for key in ("accounts_url", "api_url"):
                if key in sp:
                    value = str(sp[key] or "").strip()
                    if value:
                        if not value.startswith(("http://", "https://")):
                            return err(422, f"spotify.{key} must be an "
                                            "http(s) URL")
                        saved_sp[key] = value[:300]
                    else:
                        saved_sp.pop(key, None)  # blank = built-in default
            if "enabled" in sp:
                if not isinstance(sp["enabled"], bool):
                    return err(422, "spotify.enabled must be a boolean")
                saved_sp["enabled"] = sp["enabled"]
            if "idle_poll_s" in sp:
                # slow now_playing watch (docs/SPOTIFY_NOTES.md): seconds;
                # 0 disables; the hub floors anything else at 15 s itself
                v = sp["idle_poll_s"]
                if isinstance(v, bool) or not isinstance(v, (int, float)) \
                        or v != v or v < 0 or v > 86400:
                    return err(422, "spotify.idle_poll_s must be a number "
                                    "of seconds >= 0 (0 disables the "
                                    "idle watch)")
                saved_sp["idle_poll_s"] = float(v)
            if "deferred_fallback_s" in sp:
                # music-after-speech (docs/SOLOIST.md): the desktop's
                # hard-fallback hint in seconds; the hub clamps to [1, 600]
                v = sp["deferred_fallback_s"]
                if isinstance(v, bool) or not isinstance(v, (int, float)) \
                        or v != v or v <= 0 or v > 3600:
                    return err(422, "spotify.deferred_fallback_s must be a "
                                    "number of seconds > 0")
                saved_sp["deferred_fallback_s"] = float(v)
            store.set_json("spotify", saved_sp)
            if sp.get("enabled"):
                spotify_hub.wake()   # re-check playback right after enabling
        if "tidal" in body:
            # TIDAL (docs/ANDROID.md T1): the card edits the country (and,
            # for tests/self-hosting, optional host overrides). The Client
            # ID/Secret are .env-only and NEVER written through here.
            td = body["tidal"]
            if not isinstance(td, dict):
                return err(422, "tidal must be an object")
            saved_td = stored_tidal()
            if "country" in td:
                country = str(td["country"] or "").strip().upper()
                if not country:
                    saved_td.pop("country", None)   # blank = default GB
                elif len(country) != 2 or not country.isalpha():
                    return err(422, "tidal.country must be a 2-letter "
                                    "country code (e.g. GB)")
                else:
                    saved_td["country"] = country
            for key in ("auth_url", "api_url", "login_url", "redirect_uri"):
                if key in td:
                    value = str(td[key] or "").strip()
                    if value:
                        if not value.startswith(("http://", "https://")):
                            return err(422, f"tidal.{key} must be an "
                                            "http(s) URL")
                        saved_td[key] = value[:300]
                    else:
                        saved_td.pop(key, None)  # blank = built-in default
            store.set_json("tidal", saved_td)
        bump_state()
        return settings_response()

    @app.post("/api/settings/reset")
    async def post_settings_reset(request: Request):
        """Drop saved overrides so the defaults (built-in + RIKO_LLM_* env) apply:
        {"llm": true, "switch_phrases": true} — either side optional."""
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        changed = False
        if body.get("llm"):
            changed |= store.del_json("llm")
            brain.invalidate()
            model_caps.invalidate()
        if body.get("tts"):
            changed |= store.del_json("tts")
        if body.get("tools"):
            changed |= store.del_json("tools")
        if body.get("memory"):
            changed |= store.del_json("memory")
        if body.get("timers"):
            changed |= store.del_json("timers_settings")
        if body.get("touch"):
            changed |= store.del_json("touch")
        if body.get("reading"):
            changed |= store.del_json("reading")
        if body.get("animations"):
            changed |= store.del_json("animations_settings")
        if body.get("mcp"):
            changed |= store.del_json("mcp")
            mcp_manager.sync(mcp_servers())
        if body.get("switch_phrases"):
            changed |= store.del_json("switch_phrases")
        if body.get("timezone"):
            changed |= store.del_json("timezone")
        if body.get("location"):
            changed |= store.del_json("location")
        if body.get("spotify"):
            changed |= store.del_json("spotify")   # tokens survive a reset
        if body.get("tidal"):
            changed |= store.del_json("tidal")     # tokens survive a reset
        if not (body.get("llm") or body.get("tts") or body.get("tools")
                or body.get("memory") or body.get("mcp") or body.get("timers")
                or body.get("switch_phrases") or body.get("timezone")
                or body.get("location") or body.get("spotify")
                or body.get("tidal")
                or body.get("touch") or body.get("reading")
                or body.get("animations")):
            return err(422, 'set "llm", "tts", "tools", "memory", "mcp", '
                            '"timers", "touch", "reading", "animations", '
                            '"switch_phrases", "timezone", "location", '
                            '"spotify" and/or "tidal" to true')
        if changed:
            bump_state()
        return settings_response()

    @app.post("/api/settings/test")
    def post_settings_test():
        """Validate the merged settings cheaply: one GET /v1/models against the
        LLM server + one GET /health against breeze-tts. Never reveals keys."""
        out: dict = {}
        settings = llm_settings()
        try:
            out.update({"ok": True, "model": brain.test(settings)})
        except Exception as e:
            out.update({"ok": False, "error": f"{type(e).__name__}: {e}"})
        tts = tts_settings()
        if not str(tts.get("base_url") or "").strip():
            out["tts"] = {"ok": False, "error": "TTS not configured"}
        elif not tts.get("enabled"):
            out["tts"] = {"ok": False, "error": "TTS disabled in settings"}
        else:
            try:
                _voice.Breeze(tts).health()
                out["tts"] = {"ok": True}
            except Exception as e:
                out["tts"] = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        return out

    # ── voice: audio routes (docs/VOICE.md) ────────────────────────────
    def audio_precheck(persona: dict, text: str) -> JSONResponse | None:
        """503/409 gates shared by the plain and the streamed audio routes."""
        blocked = tts_gate(persona)
        if blocked is not None:
            return blocked
        if not str(text or "").strip():
            # emote-only message (docs/VOICE.md "Stage directions"): nothing
            # to say, and breeze would reject the empty input with a 400.
            return err(409, "nothing speakable in that text")
        return None

    def tts_wait_s() -> float:
        return float(tts_settings().get("timeout") or 120)

    def serve_cached_audio(name: str, persona: dict, text: str,
                           emotion: str | None = None):
        """Shared body of the two cached audio routes: cached WAV if we have
        it, else one blocking breeze synthesis (made once, then cached).
        The emotion is part of the cache key (different delivery per mood).
        Single flight (docs/VOICE_STREAM.md VS1): while another request
        (a /audio/stream tee or a plain synth) is making this very file,
        wait for it (bounded by the TTS timeout) instead of asking breeze
        again, then serve its file."""
        blocked = audio_precheck(persona, text)
        if blocked is not None:
            return blocked
        path = audio_cache_path(name)
        while not path.exists():
            flight, owner = audio_flights.claim(name, "plain")
            if owner:
                error: Exception | None = None
                try:
                    if not path.exists():   # finished just before our claim
                        write_audio_cache(path, synth(persona, text, emotion))
                except Exception as e:
                    error = e
                    return tts_error_response(e)
                finally:
                    audio_flights.release(flight)
                    flight.finish(error)
                break
            if not flight.wait_done(tts_wait_s()):
                return err(503, "timed out waiting for the in-flight synthesis "
                                "of this audio")
            if flight.error is not None and not path.exists():
                return tts_error_response(flight.error)
        return FileResponse(path, media_type="audio/wav")

    def message_audio_spec(message_id: int):
        """(cache name, persona, spoken text, emotion) of one assistant
        message's audio, or an error response — the ONE computation both
        /audio and /audio/stream use (same cleaner, same cache name)."""
        message = store.get_message(message_id)
        if not message or message["role"] != "assistant":
            return err(404, "no assistant message with that id")
        persona = store.get_persona(message["persona"])
        if not persona:
            return err(404, "persona of that message no longer exists")
        emotion = message.get("emotion")
        # 'neutral' sounds like no hint at all: same cache file, no duplicate WAV
        suffix = "" if not emotion or emotion == "neutral" else f"-{emotion}"
        # audio speaks the CLEANED text (no URLs/markdown, every prose
        # paragraph, details blocks dropped — hub/speech.py); always
        # recomputed so rule upgrades beat stale rows.
        # -r<N> in the name is the rules version: old clips never survive it.
        return (f"{message_id}-v{persona['voice_version']}"
                f"-r{_speech.SPEECH_RULES_VERSION}{suffix}.wav",
                persona, _speech.speech_text(message["content"]),
                None if not emotion or emotion == "neutral" else emotion)

    @app.get("/api/messages/{message_id}/audio")
    def get_message_audio(message_id: int):
        spec = message_audio_spec(message_id)
        if isinstance(spec, Response):
            return spec
        return serve_cached_audio(*spec)

    @app.get("/api/messages/{message_id}/audio/stream")
    async def get_message_audio_stream(message_id: int):
        """docs/VOICE_STREAM.md VS1: the same audio as /audio, forwarded
        while breeze generates it. Cache hit -> the cached WAV (FileResponse).
        Miss -> breeze's own progressive WAV (RIFF/data sizes 0xFFFFFFFF,
        then s16le mono 24 kHz PCM), chunked, teed into the same cache file
        /audio writes. A body cut short = failure (no clean end, no cache)."""
        spec = await run_in_threadpool(message_audio_spec, message_id)
        if isinstance(spec, Response):
            return spec
        name, persona, text, emotion = spec
        blocked = audio_precheck(persona, text)
        if blocked is not None:
            return blocked
        path = audio_cache_path(name)

        def cached() -> Response:
            secs = _vstream.wav_seconds(path)
            headers = {"X-Riko-Audio-Source": "cache"}
            if secs is not None:
                headers["X-Riko-Audio-Estimate-S"] = f"{secs:g}"
            return FileResponse(path, media_type="audio/wav", headers=headers)

        if path.exists():
            return cached()
        flight, owner = audio_flights.claim(name, "stream")
        if owner:
            if path.exists():   # a flight finished between our two checks
                audio_flights.release(flight)
                flight.finish()
                return cached()

            def on_complete(raw: bytes) -> None:
                write_audio_cache(path, _voice.reencode_wav(raw))

            def extend(raw: bytes):
                """VS3 cut-off recovery (docs/VOICE_STREAM.md VS3): suspect
                shortness -> ASR -> a second breeze stream for the unspoken
                remainder (same voice/seed, NO style hint); its PCM chunks
                join the same flight, so the open response AND the cache
                file carry the joined clip. Any failure here is logged by
                produce() and the flight still completes with the first
                take, cached as before."""
                pcm, rate = _vstream.wav_pcm(raw)
                seconds = round(len(pcm) / 2.0 / rate, 2) if rate else 0.0
                plan = _cutoff.check_and_plan(
                    text, seconds, _cutoff.pcm_to_wav(pcm, rate),
                    getattr(app.state, "asr_client", None))
                if plan["outcome"] != "remainder":
                    return
                t0 = time.monotonic()
                rest = synth_stream_open(persona, plan["remainder"], None)
                extra = 0
                try:
                    for chunk in _vstream.stream_pcm(rest, rate):
                        extra += len(chunk)
                        yield chunk
                finally:
                    rest.close()
                got = round(seconds + extra / 2.0 / rate, 2) if rate else None
                if got is not None and _cutoff.is_suspect(text, got):
                    print(f"[voice] cut-off unrecovered "
                          f"expected={plan['expected_s']}s got={got}s", flush=True)
                else:
                    print(f"[voice] cut-off recovered "
                          f"+{len(plan['remainder'])} chars "
                          f"in {int((time.monotonic() - t0) * 1000)} ms", flush=True)

            _vstream.start_producer(
                audio_flights, flight,
                lambda: synth_stream_open(persona, text, emotion),
                on_complete, extend)
        elif flight.kind == "plain":
            # a plain /audio is synthesising this file: wait, then serve it
            await run_in_threadpool(flight.wait_done, tts_wait_s())
            if path.exists():
                return cached()
            if flight.error is not None:
                return tts_error_response(flight.error)
            return err(503, "timed out waiting for the in-flight synthesis of this audio")
        # owner or joiner of a stream flight: wait for the first audio byte
        # so breeze errors before any audio still map to 404/409/502/503 JSON
        if not await run_in_threadpool(flight.wait_first, tts_wait_s()):
            if path.exists():
                return cached()
            if flight.error is not None:
                return tts_error_response(flight.error)
            return err(503, "timed out waiting for the first audio from breeze-tts")

        async def body():
            offset = 0
            while True:
                data, finished, error = await run_in_threadpool(
                    flight.read_from, offset, 1.0)
                if data:
                    offset += len(data)
                    yield data
                elif finished:
                    if error is not None:
                        # abort the response: the client must see a body
                        # cut short, never a clean end of a partial clip
                        raise _vstream.StreamTruncated(str(error))
                    return

        return StreamingResponse(
            body(), media_type="audio/wav",
            headers={"X-Riko-Audio-Estimate-S": f"{_vstream.estimate_seconds(text):g}",
                     "X-Riko-Audio-Source": "stream",
                     "Cache-Control": "no-store"})

    @app.get("/api/personas/{persona_id}/greeting/audio")
    def get_greeting_audio(persona_id: str, request: Request):
        persona = persona_or_404(persona_id)
        if not persona:
            return err(404, f"no persona '{persona_id}'")
        # ?v= is informational (clients cache by it); the on-disk key is server-side
        return serve_cached_audio(
            f"greeting-{persona_id}-v{persona['voice_version']}"
            f"-r{_speech.SPEECH_RULES_VERSION}.wav",
            persona, _speech.speech_text(default_speech_text(persona)))

    # ── read aloud (docs/READ_ALOUD.md) ─────────────────────────────────
    # Bookmarks are owner-wide (no persona scoping); uploads stream to
    # <data>/reading_uploads/ chunk-by-chunk — a 512 MB document never
    # lands fully in memory, and `await file.read()` of the whole thing
    # is forbidden by the contract.
    def reading_uploads_dir() -> Path:
        d = data_dir / "reading_uploads"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def reading_upload_path(row: dict) -> Path:
        # the stored extension is always the canonical one for row['format']
        return reading_uploads_dir() / f"{row['id']}.{row['format']}"

    def reading_client_online(tool: str) -> bool:
        """True when a registered, online client offers `tool` (display
        name, e.g. read_aloud) — the delivered:false gate for resume/read
        signals (docs/READ_ALOUD.md route table)."""
        return any(s.available and s.source == "client"
                   and (s.display == tool
                        or str(s.name).lower().endswith("__" + tool))
                   for s in clients_hub.online_tool_specs())

    @app.get("/api/reading")
    def get_reading(status: str = ""):
        if status and status not in _reading.STATUSES:
            return err(422, "status must be one of "
                            + ", ".join(_reading.STATUSES))
        return {"bookmarks": store.list_bookmarks(status or None)}

    @app.get("/api/reading/uploads")
    def get_reading_uploads():
        return {"uploads": store.list_uploads()}

    @app.post("/api/reading/uploads", status_code=201)
    async def post_reading_upload(file: UploadFile = File(...)):
        name = Path(str(file.filename or "")).name.strip() or "upload.txt"
        fmt = _reading.EXTENSIONS.get(Path(name).suffix.lower())
        if fmt is None:
            return err(415, "unsupported file type '"
                            + (Path(name).suffix.lower() or "?")
                            + "' — allowed: " + ", ".join(
                                "." + f for f in _reading.FORMATS) + ", .htm")
        cap_mb = int(reading_settings().get("max_upload_mb")
                     or _reading.READING_SETTINGS_DEFAULTS["max_upload_mb"])
        limit = cap_mb * 1024 * 1024
        upload_id = "u_" + uuid.uuid4().hex[:12]
        # streamed write: 1 MiB at a time, hashing as we go; the cap is
        # enforced DURING the copy so an oversized POST cannot fill the
        # disk behind it
        tmp = reading_uploads_dir() / (upload_id + ".part")
        digest = hashlib.sha256()
        size = 0
        ok = False
        try:
            with open(tmp, "wb") as fh:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > limit:
                        return err(413, f"file is over the {cap_mb} MB "
                                        "upload cap (reading.max_upload_mb)")
                    digest.update(chunk)
                    fh.write(chunk)
            ok = size > 0
        finally:
            await file.close()
            if not ok:
                tmp.unlink(missing_ok=True)
        if not ok:
            return err(422, "empty upload")
        tmp.replace(reading_uploads_dir() / f"{upload_id}.{fmt}")
        row = store.add_upload(upload_id, name, fmt, size, digest.hexdigest())
        bump_state()
        return JSONResponse(row, status_code=201)

    def upload_or_404(upload_id: str):
        row = store.get_upload(upload_id)
        if not row:
            return None, err(404, f"no upload '{upload_id}'")
        path = reading_upload_path(row)
        if not path.exists():
            store.delete_upload(upload_id)
            return None, err(404, f"upload '{upload_id}' file is gone")
        return (row, path), None

    @app.get("/api/reading/uploads/{upload_id}")
    def get_reading_upload_file(upload_id: str):
        found, bad = upload_or_404(upload_id)
        if bad is not None:
            return bad
        row, path = found
        return FileResponse(path, filename=row["filename"],
                            media_type="application/octet-stream")

    @app.delete("/api/reading/uploads/{upload_id}", status_code=204)
    def delete_reading_upload(upload_id: str):
        found, bad = upload_or_404(upload_id)
        if bad is not None:
            return bad
        row, path = found
        path.unlink(missing_ok=True)
        store.delete_upload(upload_id)
        bump_state()
        return Response(status_code=204)

    @app.post("/api/reading/uploads/{upload_id}/read")
    async def post_reading_upload_read(upload_id: str, request: Request):
        found, bad = upload_or_404(upload_id)
        if bad is not None:
            return bad
        row, _path = found
        chapter = None
        if (await request.body()).strip():
            try:
                body = await request.json()
            except Exception:
                return err(400, "invalid JSON body")
            if not isinstance(body, dict):
                return err(400, "body must be a JSON object")
            if "chapter" in body and body["chapter"] is not None:
                raw = body["chapter"]
                if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
                    return err(422, "chapter must be a non-negative integer")
                chapter = raw
        if not reading_client_online("read_aloud"):
            return {"delivered": False, "reason": "no desktop online"}
        payload = {"upload_id": row["id"], "filename": row["filename"],
                   "format": row["format"]}
        if chapter is not None:
            payload["chapter"] = chapter
        events.publish("reading_start", **payload)
        return {"delivered": True}

    @app.get("/api/reading/{doc_key}")
    def get_reading_bookmark(doc_key: str):
        if not _reading.DOC_KEY_RE.match(doc_key):
            return err(422, "doc_key must be 32 lowercase hex characters")
        bm = store.get_bookmark(doc_key)
        if not bm:
            return err(404, f"no bookmark '{doc_key}'")
        return bm

    @app.put("/api/reading/{doc_key}")
    async def put_reading_bookmark(doc_key: str, request: Request):
        if not _reading.DOC_KEY_RE.match(doc_key):
            return err(422, "doc_key must be 32 lowercase hex characters")
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        fields, bad = _reading.validate_bookmark(body)
        if bad:
            return err(422, bad)
        announce = fields.pop("announce")
        if announce and not store.get_persona(fields["persona"]):
            return err(422, "announce needs an existing persona: "
                            f"no persona '{fields['persona']}'")
        bm = store.upsert_bookmark(doc_key, fields)
        if announce:
            # ONE grey history line is the only reading trace in the
            # transcript (docs/READ_ALOUD.md); never a memory fact, never
            # the book's text. role=system rides into the LLM context like
            # the touch note, so 'what were we reading?' works.
            store.add_message(
                fields["persona"], "system",
                _reading.note_text(announce, bm["title"],
                                   bm["chapter_index"], bm["chapter_title"]),
                "reading",
                meta={"reading": {"doc_key": doc_key, "title": bm["title"],
                                  "chapter_index": bm["chapter_index"],
                                  "chapter_title": bm["chapter_title"],
                                  "op": announce}})
        events.publish("reading_changed", doc_key=doc_key, op="saved")
        bump_state()
        return bm

    @app.delete("/api/reading/{doc_key}", status_code=204)
    def delete_reading_bookmark(doc_key: str):
        if not _reading.DOC_KEY_RE.match(doc_key):
            return err(422, "doc_key must be 32 lowercase hex characters")
        if not store.delete_bookmark(doc_key):
            return err(404, f"no bookmark '{doc_key}'")
        events.publish("reading_changed", doc_key=doc_key, op="deleted")
        bump_state()
        return Response(status_code=204)

    @app.post("/api/reading/{doc_key}/resume")
    def post_reading_resume(doc_key: str):
        if not _reading.DOC_KEY_RE.match(doc_key):
            return err(422, "doc_key must be 32 lowercase hex characters")
        bm = store.get_bookmark(doc_key)
        if not bm:
            return err(404, f"no bookmark '{doc_key}'")
        if not reading_client_online("read_aloud"):
            return {"delivered": False, "reason": "no desktop online"}
        store.mark_bookmark_read(doc_key)
        events.publish("reading_resume", doc_key=doc_key,
                       title=bm["title"], source=bm["source"])
        bump_state()
        return {"delivered": True}

    @app.post("/api/tts")
    async def post_tts(request: Request):
        """One-shot WAV for previews and client lines; never cached."""
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        text = str(body.get("text") or "").strip()
        if not text:
            return err(422, "text is required")
        if len(text) > MAX_TTS_TEXT:
            return err(422, f"text is over {MAX_TTS_TEXT} characters")
        # same spoken-text rules as chat audio: a client that posts a raw
        # reply (markdown and all) still hears clean speech
        text = _speech.speech_text(text)
        if not text:
            return err(422, "nothing speakable in text")
        pid = str(body.get("persona") or "") or store.active()
        persona = store.get_persona(pid)
        if not persona:
            return err(404, f"no persona '{pid}'")
        emotion = str(body.get("emotion") or "") or None
        if emotion is not None and emotion not in _emotion.EMOTIONS:
            return err(422, "emotion must be one of " + ", ".join(_emotion.EMOTIONS))
        # read-aloud speed (docs/READ_ALOUD.md): pitch-preserving
        # time-stretch of the finished WAV; 1.0 (default) = unchanged bytes
        speed = body.get("speed", 1.0)
        if isinstance(speed, bool) or not isinstance(speed, (int, float)):
            return err(422, "speed must be a number between 0.5 and 2.0")
        speed = float(speed)
        if not 0.5 <= speed <= 2.0:
            return err(422, "speed must be between 0.5 and 2.0")
        blocked = tts_gate(persona)
        if blocked is not None:
            return blocked
        try:
            wav = await run_in_threadpool(synth, persona, text, emotion)
        except Exception as e:
            return tts_error_response(e)
        if speed != 1.0:
            try:
                wav = await run_in_threadpool(_reading.time_stretch, wav, speed)
            except _reading.StretchError as e:
                # the synth answer is fine, only the stretch failed (odd
                # encoding): speak it at normal speed rather than 500
                log.warning("tts speed stretch failed (%s); serving at 1.0", e)
        return wav_response(wav)

    @app.get("/api/tts/status")
    def get_tts_status():
        settings = tts_settings()
        enabled = tts_on()
        reachable, voices = False, 0
        if enabled:
            breezy = _voice.Breeze(settings)
            try:
                breezy.health()
                reachable = True
                voices = len(breezy.voices())
            except Exception:
                pass
        return {"enabled": enabled, "reachable": reachable,
                "base_url": str(settings.get("base_url") or ""), "voices": voices}

    # ── voice: persona voice editing ───────────────────────────────────
    def validate_voice_fields(raw: dict) -> tuple[dict, str | None]:
        """PUT /voice rules: check a raw voice-field dict and return
        (cleaned fields, error message). Nothing here touches the store —
        the preview override runs through the exact same validation."""
        for key in raw:
            if key not in ("mode", "description", "style", "ref_text", "seed", "cfg_scale"):
                return {}, f"unknown voice field '{key}'"
        out: dict = {}
        if "mode" in raw:
            mode = str(raw["mode"] or "")
            if mode not in ("design", "clone", "off"):
                return {}, "voice.mode must be design, clone or off"
            out["mode"] = mode
        for key in ("description", "style", "ref_text"):
            if key in raw:
                out[key] = str(raw[key] or "")
        if "seed" in raw:
            if isinstance(raw["seed"], bool):
                return {}, "voice.seed must be an integer"
            try:
                seed = int(raw["seed"])
            except (TypeError, ValueError):
                return {}, "voice.seed must be an integer"
            if seed < 0:
                return {}, "voice.seed must be a non-negative integer"
            out["seed"] = seed
        if "cfg_scale" in raw:
            if raw["cfg_scale"] is None:
                out["cfg_scale"] = None
            else:
                try:
                    cfg = float(raw["cfg_scale"])
                except (TypeError, ValueError):
                    return {}, "voice.cfg_scale must be a number or null"
                if not (0 < cfg <= 10):
                    return {}, "voice.cfg_scale must be in (0, 10] or null"
                out["cfg_scale"] = cfg
        return out, None

    @app.put("/api/personas/{persona_id}/voice")
    async def put_persona_voice(persona_id: str, request: Request):
        persona = persona_or_404(persona_id)
        if not persona:
            return err(404, f"no persona '{persona_id}'")
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        cleaned, bad = validate_voice_fields(body)
        if bad is not None:
            return err(422, bad)
        if cleaned.get("mode") == "clone" and not reference_path(persona_id).exists():
            return err(422, "no reference clip on this persona — upload one first")
        voice = dict(persona.get("voice") or {})
        voice.update(cleaned)
        voice.pop("has_reference", None)  # read-only, derived from disk
        changed = voice != {k: v for k, v in (persona.get("voice") or {}).items()
                            if k != "has_reference"}
        if changed:
            persona = store.set_voice(persona_id, voice)
            bump_state()
        return public_persona(persona)

    @app.put("/api/personas/{persona_id}/voice/reference")
    async def put_voice_reference(persona_id: str, file: UploadFile = File(...),
                                  ref_text: str = Form("")):
        persona = persona_or_404(persona_id)
        if not persona:
            return err(404, f"no persona '{persona_id}'")
        ref_text = str(ref_text or "").strip()
        if not ref_text:
            return err(400, "ref_text (the exact transcript of the clip) is required")
        raw = await file.read(MAX_REFERENCE_BYTES + 1)
        if len(raw) > MAX_REFERENCE_BYTES:
            return err(400, f"reference clip is over {MAX_REFERENCE_BYTES} bytes")
        try:
            data, sample_rate = _voice.decode_upload(raw)
        except ValueError as e:
            return err(400, str(e))
        seconds = len(data) / sample_rate
        if not (REFERENCE_MIN_SECONDS <= seconds <= REFERENCE_MAX_SECONDS):
            return err(400, f"reference clip must be {REFERENCE_MIN_SECONDS:.0f}"
                            f"-{REFERENCE_MAX_SECONDS:.0f} seconds, got {seconds:.1f}s")
        wav = _voice.encode_wav(data, sample_rate)  # re-encoded mono WAV
        # breeze must accept the clip BEFORE anything changes (a failed
        # upload leaves the persona exactly as it was).
        breezy = _voice.Breeze(tts_settings())
        if not str(tts_settings().get("base_url") or "").strip():
            return err(503, "TTS not configured — cannot register a reference clip")
        if not tts_settings().get("enabled"):
            return err(503, "TTS disabled in settings — cannot register a reference clip")
        new_version = int(persona.get("voice_version", 1)) + 1
        try:
            breezy.register_voice(f"riko-{persona_id}-v{new_version}", wav, ref_text)
        except Exception as e:
            return tts_error_response(e)
        path = reference_path(persona_id)
        tmp = path.with_suffix(".wav.tmp")
        tmp.write_bytes(wav)
        tmp.replace(path)
        voice = dict(persona.get("voice") or {})
        voice["mode"] = "clone"
        voice["ref_text"] = ref_text
        persona = store.set_voice(persona_id, voice)
        bump_state()
        return public_persona(persona)

    @app.get("/api/personas/{persona_id}/voice/reference")
    def get_voice_reference(persona_id: str):
        persona = persona_or_404(persona_id)
        if not persona:
            return err(404, f"no persona '{persona_id}'")
        path = reference_path(persona_id)
        if not path.exists():
            return err(404, "no reference clip on this persona")
        return FileResponse(path, media_type="audio/wav")

    @app.delete("/api/personas/{persona_id}/voice/reference")
    def delete_voice_reference(persona_id: str):
        persona = persona_or_404(persona_id)
        if not persona:
            return err(404, f"no persona '{persona_id}'")
        if not reference_path(persona_id).exists():
            return err(404, "no reference clip on this persona")
        reference_path(persona_id).unlink(missing_ok=True)
        voice = dict(persona.get("voice") or {})
        voice["mode"] = "design"  # back to a designed voice (docs/VOICE.md)
        persona = store.set_voice(persona_id, voice)
        bump_state()
        return public_persona(persona)

    @app.post("/api/personas/{persona_id}/voice/preview")
    async def post_voice_preview(persona_id: str, request: Request):
        """One uncached WAV in this persona's voice — the page's Preview.
        Body: {"text"?: str, "voice"?: {mode, description, style, ref_text,
        seed, cfg_scale}}. The `voice` override lets the page audition the
        values in its panel BEFORE saving: validated exactly like PUT
        /voice, applied to the stored voice for this one synthesis only —
        nothing is stored and nothing is cached. Works even with mode off,
        so you can audition before enabling."""
        persona = persona_or_404(persona_id)
        if not persona:
            return err(404, f"no persona '{persona_id}'")
        try:
            body = await request.body()
            body = json.loads(body) if body.strip() else {}
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        text = str(body.get("text") or "").strip() or default_speech_text(persona)
        voice = {k: v for k, v in (persona.get("voice") or {}).items()
                 if k != "has_reference"}
        override = body.get("voice")
        if override is not None:
            if not isinstance(override, dict):
                return err(422, "voice override must be an object")
            cleaned, bad = validate_voice_fields(override)
            if bad is not None:
                return err(422, bad)
            voice.update(cleaned)
        if voice.get("mode", "design") == "clone" and not reference_path(persona_id).exists():
            return err(422, "no reference clip on this persona — upload one first "
                             "(or preview in design mode)")
        blocked = tts_gate(None)
        if blocked is not None:
            return blocked
        try:
            wav = await run_in_threadpool(synth, {**persona, "voice": voice}, text)
        except Exception as e:
            return tts_error_response(e)
        return wav_response(wav)

    @app.post("/api/personas/{persona_id}/voice/lock")
    async def post_voice_lock(persona_id: str, request: Request):
        """Freeze a designed voice: say `text` in it, store that clip as the
        reference, register it, switch the persona to clone mode."""
        persona = persona_or_404(persona_id)
        if not persona:
            return err(404, f"no persona '{persona_id}'")
        try:
            body = await request.body()
            body = json.loads(body) if body.strip() else {}
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        mode = (persona.get("voice") or {}).get("mode")
        if mode != "design":
            return err(409, f"only a designed voice can be locked (mode is '{mode}')")
        text = str(body.get("text") or "").strip() or default_speech_text(persona)
        blocked = tts_gate(None)
        if blocked is not None:
            return blocked
        try:
            breezy = _voice.Breeze(tts_settings())
            wav = await run_in_threadpool(synth, persona, text)
            new_version = int(persona.get("voice_version", 1)) + 1
            await run_in_threadpool(
                breezy.register_voice, f"riko-{persona_id}-v{new_version}", wav, text)
        except Exception as e:
            return tts_error_response(e)  # nothing changed
        path = reference_path(persona_id)
        tmp = path.with_suffix(".wav.tmp")
        tmp.write_bytes(wav)
        tmp.replace(path)
        voice = dict(persona.get("voice") or {})
        voice["mode"] = "clone"
        voice["ref_text"] = text
        persona = store.set_voice(persona_id, voice)
        bump_state()
        return public_persona(persona)

    # ── events (docs/ROUNDS.md R1-B) ───────────────────────────────────
    @app.get("/api/events")
    async def get_events(request: Request):
        """Long-poll the event ring buffer: ?after=<last seq>&wait=<seconds>.
        Returns {events: [...], last}: pass `last` back as the next `after`.
        Event types: turn_started, tool_started, tool_finished,
        approval_needed, turn_finished, state_changed."""
        qp = request.query_params
        try:
            after = int(qp.get("after") or 0)
            wait = float(qp.get("wait") or 25)
        except ValueError:
            return err(422, "after must be an integer and wait a number")
        out = await run_in_threadpool(events.wait, after, wait)
        return out

    # ── tools (docs/ROUNDS.md R1-B, docs/TOOLS.md) ─────────────────────
    @app.get("/api/tools")
    def get_tools():
        """Everything the Tools section of the page (and the desktop) shows:
        the built-ins plus every ONLINE client tool, each with its effective
        permission, plus the merged settings and the function-calling status."""
        cfg = tools_settings()
        permissions = cfg.get("permissions") or {}
        tools = hub_tool_info(cfg, permissions)
        for s in clients_hub.online_tool_specs():
            tools.append({"name": s.name, "display": s.display, "source": "client",
                          "risk": s.risk, "available": True,
                          "description": s.description,
                          "permission": permission_for(s.name, "client", s.risk,
                                                       permissions, "",
                                                       s.permission_default),
                          "client_id": s.client_id})
        for s in mcp_manager.tool_info():
            tools.append({**s,
                          "permission": permission_for(s["name"], "mcp", s["risk"],
                                                       permissions,
                                                       s["permission_override"],
                                                       s.get("permission_default",
                                                            ""))})
        # music phase 1: the spotify_* rows are always listed (permissions
        # stay editable while Spotify is off), availability = configured
        for s in build_spotify_specs(spotify_hub, cfg):
            tools.append({"name": s.name, "display": s.display, "source": "hub",
                          "risk": s.risk, "available": s.available,
                          "description": s.description,
                          "permission": permission_for(s.name, "hub", s.risk,
                                                       permissions)})
        # TIDAL (docs/ANDROID.md T1): same listing rules as spotify_*
        for s in build_tidal_specs(tidal_hub, cfg, clients_hub):
            tools.append({"name": s.name, "display": s.display, "source": "hub",
                          "risk": s.risk, "available": s.available,
                          "description": s.description,
                          "permission": permission_for(s.name, "hub", s.risk,
                                                       permissions)})
        return {"tools": tools, "settings": cfg, "defaults": default_tools(),
                "status": tools_status_response(),
                # online body set (docs/BODY.md §1): what she can do right now
                "body_actions": clients_hub.body_actions()}

    @app.get("/api/geocode")
    def get_geocode(request: Request):
        """Location picker proxy for the Settings page (docs/API.md
        "Weather"): Open-Meteo geocoding, up to 5 matches, best first.
        5 s timeout; nothing is cached at the route beyond the weather
        module's shared 10-min geocode cache."""
        q = str(request.query_params.get("q") or "").strip()
        if not q:
            return err(422, "q (a place name) is required")
        try:
            return {"results": _weather.geocode(q)}
        except _weather.WeatherError as e:
            return err(502, str(e))

    @app.get("/api/tools/log")
    def get_tools_log(request: Request):
        try:
            limit = int(request.query_params.get("limit") or 50)
        except ValueError:
            return err(422, "limit must be an integer")
        return {"entries": store.tool_log(limit)}

    @app.get("/api/tools/status")
    def get_tools_status():
        return tools_status_response()

    # ── spotify (music phase 1, docs/SPOTIFY_NOTES.md) ─────────────────
    # The hub owns the ONE Spotify connection. Auth is Authorization Code
    # + PKCE (client id only, no secret); the redirect lands on a loopback
    # listener (the desktop app on http://127.0.0.1:8911/callback) or the
    # owner pastes the redirected URL back on the Settings page. Tokens
    # live in the store (write-only); nothing here streams audio — the
    # Player API only steers Spotify Connect devices.
    @app.get("/api/spotify/status")
    def get_spotify_status():
        """{enabled, configured, connected, connected_as, scope, device_name,
        token_expires_at, quota_backoff_left, now_playing, polling, ...} —
        booleans/expiry only, never a token."""
        return spotify_hub.status()

    @app.get("/api/spotify/connect-url")
    def get_spotify_connect_url(redirect_uri: str = ""):
        """Start the handshake: {url, state, code_verifier, redirect_uri}.
        The desktop listener and the Settings page both fetch this; the hub
        keeps the PKCE pair until connect() consumes it (single use)."""
        try:
            return spotify_hub.connect_url(redirect_uri)
        except _spotify.SpotifyError as e:
            return spotify_error_response(e)

    @app.post("/api/spotify/connect")
    async def post_spotify_connect(request: Request):
        """Finish the handshake: {code, redirect_uri, code_verifier?} from
        the desktop listener, or {paste: <the full redirected URL>} from the
        Settings page. code_verifier falls back to the stored handshake."""
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        try:
            return await run_in_threadpool(spotify_hub.connect, body)
        except _spotify.SpotifyError as e:
            return spotify_error_response(e)

    @app.post("/api/spotify/disconnect")
    def post_spotify_disconnect():
        """Drop the tokens (settings + app stay; Connect again to re-link)."""
        return spotify_hub.disconnect()

    @app.get("/api/spotify/now-playing")
    async def get_spotify_now_playing():
        """Late-client answer to 'what is playing': the cached young snapshot
        or one fresh API call. 409 while not connected, 429 inside a quota
        back-off window."""
        try:
            return await run_in_threadpool(spotify_hub.now_playing)
        except _spotify.SpotifyError as e:
            return spotify_error_response(e)

    @app.post("/api/spotify/wake")
    def post_spotify_wake():
        """Desktop fast-path nudge (docs/SPOTIFY_NOTES.md): the desktop's
        Soloist listener just saw a local playback event, so start the
        FAST now_playing poll immediately instead of waiting for the idle
        watch. Harmless when idle/disconnected — poll_tick clears the flag
        again on the first not-playing answer; auth is the hub's usual
        api_key."""
        spotify_hub.wake()
        return {"ok": True, "polling": True}

    @app.get("/api/spotify/devices")
    async def get_spotify_devices():
        """[{id, name, type, active, volume}] — cached 60 s (quota
        discipline, docs/SPOTIFY_NOTES.md)."""
        try:
            return {"devices": await run_in_threadpool(spotify_hub.devices)}
        except _spotify.SpotifyError as e:
            return spotify_error_response(e)

    @app.post("/api/spotify/transfer")
    async def post_spotify_transfer(request: Request):
        """{device: name-or-id}: make that device the player now
        ('make this the player' on the Settings card)."""
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        try:
            return await run_in_threadpool(
                spotify_hub.transfer, str(body.get("device") or ""))
        except _spotify.SpotifyError as e:
            return spotify_error_response(e)

    @app.post("/api/spotify/control")
    async def post_spotify_control(request: Request):
        """{action: play|pause|toggle|next|previous|seek, value?}: transport
        control for the avatar's song ticker (docs/SPOTIFY_NOTES.md) and the
        MPRIS export (riko/music/mpris.py). `seek` takes value = seconds from
        the track start. Answers with the fresh now-playing snapshot so the
        optimistic page UI can reconcile; 409 while not connected, 429 inside
        a quota back-off."""
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        action = str(body.get("action") or "").strip().lower()
        if action not in ("play", "pause", "toggle", "next", "previous",
                          "seek"):
            return err(422, "action must be play|pause|toggle|next|"
                            "previous|seek")
        try:
            value = body.get("value") if action == "seek" else None
            done = await run_in_threadpool(spotify_hub.control, action, value)
            snap = await run_in_threadpool(spotify_hub.now_playing, True)
            return {"ok": True, "action": done.get("action"),
                    "now_playing": snap}
        except _spotify.SpotifyError as e:
            return spotify_error_response(e)

    # ── TIDAL (docs/ANDROID.md T1, docs/API.md "TIDAL") ──────────────────
    # Catalogue reads run on client credentials (works while logged out);
    # the login is Authorization Code + PKCE against login.tidal.com with
    # the loopback redirect http://127.0.0.1:8912/callback the owner
    # registers in the TIDAL developer dashboard (paste-back fallback, same
    # rules as docs/SPOTIFY_NOTES.md). Status = booleans/expiry only.
    @app.get("/api/tidal/status")
    def get_tidal_status():
        """{configured, connected, connected_as, country, missing_scopes,
        token_expires_at, default_redirect_uri, scopes, ...} — never a
        token, never the Client Secret."""
        return tidal_hub.status()

    @app.post("/api/tidal/login")
    async def post_tidal_login(request: Request):
        """Start the handshake: {url, state, redirect_uri, expires_in}.
        Optional body {redirect_uri} overrides the configured one (the
        desktop app's listener); the PKCE verifier stays on the hub."""
        body: dict = {}
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        try:
            return tidal_hub.connect_url(str(body.get("redirect_uri") or ""))
        except _tidal.TidalError as e:
            return tidal_error_response(e)

    @app.post("/api/tidal/callback")
    async def post_tidal_callback(request: Request):
        """Finish the login: {code, state?, redirect_uri?} from a loopback
        listener (desktop app / Show) or {paste: <full redirected URL>}
        pasted on the Settings page. Answers with the new status."""
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        try:
            return await run_in_threadpool(tidal_hub.connect, body)
        except _tidal.TidalError as e:
            return tidal_error_response(e)

    @app.post("/api/tidal/logout")
    def post_tidal_logout():
        """Drop the user tokens (the app credentials stay; Connect again to
        re-link). Catalogue search keeps working — it needs no login."""
        return tidal_hub.logout()

    @app.get("/api/tidal/search")
    async def get_tidal_search(request: Request):
        """{results: [...compact rows...]} — the Settings page / Show
        preview of hub/tidal.py search. 409 unconfigured, 429 in a TIDAL
        quota back-off."""
        q = str(request.query_params.get("q") or "").strip()
        if not q:
            return err(422, "q (what to search) is required")
        kind = str(request.query_params.get("kind") or "track")
        try:
            return {"results": await run_in_threadpool(
                tidal_hub.search, q, kind, 5)}
        except _tidal.TidalError as e:
            return tidal_error_response(e)

    @app.post("/api/spotify/deferred/{token}/start")
    async def post_spotify_deferred_start(token: str):
        """Claim a deferred music start (docs/SOLOIST.md 'Music starts
        after her announcement'): the desktop calls this when the reply's
        speech has finished (clip ended, or speech skipped/failed, or its
        own fallback_s timer fired). Performs the real start with the
        existing transfer-first + retry-once rules and verifies playback
        with one GET /me/player playback-state check: {ok:true, label, error:''} —
        ok:true with a non-empty `error` means Spotify accepted the start
        but the snapshot can't confirm it yet. Single-use token: second
        claim -> 409; unknown/expired -> 404; a Spotify failure answers
        400/403/409/429 the usual way AFTER consuming the token."""
        try:
            return await run_in_threadpool(spotify_hub.claim_deferred, token)
        except _spotify.DeferredPlayUsed as e:
            return err(409, str(e))
        except _spotify.DeferredPlayNotFound as e:
            return err(404, str(e))
        except _spotify.SpotifyError as e:
            return spotify_error_response(e)

    # ── long-term memory (docs/WALK_MEMORY.md M) ────────────────────────
    def valid_fact_scope(scope: str) -> bool:
        return scope == "user" or (
            scope.startswith("persona:")
            and store.persona_exists(scope[len("persona:"):]))

    @app.get("/api/memory")
    def get_memory(scope: str = "", q: str = "", limit: int = 200, offset: int = 0):
        """Facts newest-first, or FTS-ranked when q is set. scope filters to
        'user' or one persona's notes; blank = everything."""
        limit = max(1, min(500, limit))
        offset = max(0, offset)
        scopes = None
        if scope:
            if not valid_fact_scope(scope):
                return err(422, "scope must be 'user' or 'persona:<id>' of "
                                "an existing persona")
            scopes = [scope]
        if q.strip():
            facts = store.search_facts(q, scopes=scopes, limit=limit)
            return {"facts": facts, "total": len(facts), "query": q.strip()}
        facts, total = store.list_facts(scopes=scopes, limit=limit, offset=offset)
        return {"facts": facts, "total": total}

    # ── round M2: episodes + worker status (docs/CONVERSATION_MEMORY.md) ──
    @app.get("/api/memory/status")
    def get_memory_status():
        """Worker/episode/backfill/embedder snapshot for the web Memory
        tab. No secrets: model names only."""
        st = memory_worker.status()
        emb = embed_holder.status()
        emb["enabled"] = embedder_enabled()
        st["embedder"] = emb
        return st

    @app.get("/api/memory/episodes")
    def get_memory_episodes(persona: str = "", limit: int = 30, offset: int = 0):
        """Episode list, newest first (title/summary/status per row)."""
        limit = max(1, min(200, limit))
        offset = max(0, offset)
        if persona and not store.persona_exists(persona):
            return err(422, f"no persona '{persona}'")
        eps, total = store.list_episodes(persona or None, limit=limit,
                                         offset=offset)
        return {"episodes": eps, "total": total}

    @app.get("/api/memory/episodes/{episode_id}")
    def get_memory_episode(episode_id: int):
        ep = store.get_episode(episode_id)
        if ep is None:
            return err(404, "episode not found")
        return ep

    @app.post("/api/chat/debug-prompt")
    async def chat_debug_prompt(request: Request):
        """Token breakdown of the chat request a turn WOULD send (round M2
        debugging): system prefix / rolling summary / recent window /
        recall block / newest user message. The prefix approximates the
        full system prompt (persona prompt + pinned memory block — the
        per-turn body/tools/weather hints are not replayed here); the M2
        parts (window size, summary, recall) are the real built ones."""
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        text = str(body.get("text") or "").strip()
        if not text:
            return err(422, "text is required")
        pid = str(body.get("persona") or "") or store.active()
        # docs/WEBCHAT.md: optional conversation_id (its persona + window)
        dbg_cid = str(body.get("conversation_id") or "").strip()
        if dbg_cid:
            dbg_conv = store.get_conversation(dbg_cid)
            if dbg_conv is None:
                return err(404, f"no conversation '{dbg_cid}'")
            pid = dbg_conv["persona"]
        persona = store.get_persona(pid)
        if persona is None:
            return err(404, f"no persona '{pid}'")
        dbg_cid = dbg_cid or _conv.main_id(pid)
        settings = llm_settings()
        mem_cfg = memory_settings()
        max_history = int(settings.get("max_history") or 40)
        history = store.recent_messages(pid, max_history, conversation_id=dbg_cid)
        turn_mem = _recall.build_turn_memory(
            store, embed_holder, persona_id=pid, text=text,
            mem_cfg=mem_cfg, max_history=max_history, history=history,
            auto_remember=bool(mem_cfg.get("auto_remember", True)),
            tools_offered=False, conversation_id=dbg_cid)
        prefix = str(persona.get("system_prompt") or "")
        pinned_block, _kept = _recall.pinned_prefix_block(
            store, pid, bool(mem_cfg.get("auto_remember", True)), False,
            budget_tokens=int(mem_cfg.get("prompt_budget_tokens") or 600))
        if pinned_block:
            prefix += "\n\n" + pinned_block
        summary_tokens = window_tokens = 0
        window_n = 0
        for m in turn_mem["window_messages"]:
            cost = _memory.est_tokens(m["content"]) + 4
            if m["role"] == "system":
                summary_tokens += cost
            else:
                window_tokens += cost
                window_n += 1
        est = _memory.est_tokens
        return {
            "persona": pid,
            "window_size": turn_mem["window_size"],
            "max_history": max_history,
            "sections": {
                "prefix_tokens": est(prefix) + 4,
                "summary_tokens": summary_tokens,
                "window_tokens": window_tokens,
                "recall_tokens": (est(turn_mem["recall_block"]) + 4
                                  if turn_mem["recall_block"] else 0),
                "user_tokens": est(text) + 4,
            },
            "window_messages": window_n,
            "recall_used_fact_ids": turn_mem["used_fact_ids"],
            "recall_used_episode_ids": turn_mem["used_episode_ids"],
            "recall_preview": turn_mem["recall_block"][:800],
            # full message list the turn would lead with (the volatile
            # per-turn hints — body/clock/pre-acts — are not replayed
            # here; GET /api/prompt/breakdown owns the stable-prefix
            # per-block view, docs/API.md)
            "messages": ([{"role": "system", "content": prefix}]
                         + turn_mem["window_messages"]
                         + ([{"role": "system",
                              "content": turn_mem["recall_block"]}]
                            if turn_mem["recall_block"] else [])
                         + [{"role": "user", "content": text}]),
        }

    @app.get("/api/memory/export")
    def get_memory_export():
        return {"version": 1, "exported_at": now_iso(),
                "facts": store.export_facts()}

    @app.post("/api/memory/import")
    async def post_memory_import(request: Request):
        """Feed facts back in (the export shape works as-is). Body
        {facts: [{text, scope?, pinned?}], replace?: false}. New ids are
        assigned; unknown persona scopes and empty texts reject the whole
        import (all-or-nothing beats a half-restored memory)."""
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict) or not isinstance(body.get("facts"), list):
            return err(422, 'body must be {"facts": [...]}')
        items = body["facts"][:5000]
        cleaned = []
        for i, item in enumerate(items):
            if not isinstance(item, dict):
                return err(422, f"facts[{i}] must be an object")
            text = _memory.clamp_fact_text(item.get("text"))
            if not text:
                return err(422, f"facts[{i}].text is required")
            scope = str(item.get("scope") or "user")
            if not valid_fact_scope(scope):
                return err(422, f"facts[{i}].scope '{scope}' is not 'user' or "
                                "an existing 'persona:<id>'")
            cleaned.append((text, scope, bool(item.get("pinned"))))
        deleted = 0
        if body.get("replace"):
            deleted = len(store.delete_all_facts())
        imported = [store.add_fact(t, scope=s, pinned=p)
                    for (t, s, p) in cleaned]
        for f in imported:
            events.publish("memory_changed", id=f["id"], op="added")
        bump_state()
        return {"imported": len(imported), "replaced": deleted}

    @app.post("/api/memory", status_code=201)
    async def post_memory(request: Request):
        """Add a fact from the page: {text, scope?, pinned?}. Near-identical
        text in the same scope updates the existing fact (same dedup as the
        remember tool), so {"updated": true} can come back with 201."""
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        text = _memory.clamp_fact_text(body.get("text"))
        if not text:
            return err(422, "text is required")
        scope = str(body.get("scope") or "user")
        if not valid_fact_scope(scope):
            return err(422, "scope must be 'user' or 'persona:<id>' of an "
                            "existing persona")
        fact, updated = store.upsert_fact(text, scope=scope,
                                          pinned=bool(body.get("pinned")))
        events.publish("memory_changed", id=fact["id"],
                       op="updated" if updated else "added")
        bump_state()
        return {**fact, "updated": updated}

    @app.put("/api/memory/{fact_id}")
    async def put_memory(fact_id: int, request: Request):
        """Edit a fact: {text?, pinned?} (inline edit / pin toggle)."""
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        text, pinned = None, None
        if "text" in body:
            text = _memory.clamp_fact_text(body.get("text"))
            if not text:
                return err(422, "text must not be empty")
        if "pinned" in body:
            if not isinstance(body["pinned"], bool):
                return err(422, "pinned must be a boolean")
            pinned = body["pinned"]
        if text is None and pinned is None:
            return err(422, "nothing to change: send text and/or pinned")
        fact = store.update_fact(fact_id, text=text, pinned=pinned)
        if not fact:
            return err(404, f"no memory fact {fact_id}")
        events.publish("memory_changed", id=fact_id, op="updated")
        bump_state()
        return fact

    @app.delete("/api/memory/{fact_id}", status_code=204)
    def delete_memory(fact_id: int):
        if not store.delete_fact(fact_id):
            return err(404, f"no memory fact {fact_id}")
        events.publish("memory_changed", id=fact_id, op="deleted")
        bump_state()
        return Response(status_code=204)

    @app.delete("/api/memory")
    def delete_memory_all(scope: str = "all", confirm: str = ""):
        """Forget everything. Needs confirm=yes (the page makes the user type
        the word); scope selects 'all', 'user' or one persona's notes."""
        if confirm != "yes":
            return err(400, "confirm=yes required")
        if scope == "all":
            ids = store.delete_all_facts()
        elif valid_fact_scope(scope):
            ids = store.delete_facts_by_scope(scope)
        elif scope.startswith("persona:"):
            return err(404, f"no persona '{scope[len('persona:'):]}'")
        else:
            return err(422, "scope must be 'all', 'user' or 'persona:<id>'")
        for fid in ids:
            events.publish("memory_changed", id=fid, op="deleted")
        bump_state()
        return {"deleted": len(ids)}

    # ── MCP plug-ins (docs/ROUNDS.md R2-M, docs/API.md) ────────────────
    @app.get("/api/mcp/status")
    def get_mcp_status():
        """One row per configured server: {name, transport, state
        (starting|ready|error|disabled|unavailable), error, tools, last_ok}."""
        return mcp_manager.status(mcp_servers())

    @app.post("/api/mcp/{name}/restart")
    def post_mcp_restart(name: str):
        """Reconnect a server now (skips the reconnect backoff)."""
        if name in _homelab.BACKENDS and homelab.configured:
            # reconnect = the moment to re-read which riko-ops backends
            # should exist (docs/HOMELAB.md Part B refresh triggers)
            try:
                homelab.refresh(lambda: mcp_manager.sync(mcp_servers()))
            except Exception:
                pass
        outcome = mcp_manager.restart(name)
        if outcome == "unknown":
            return err(404, f"no MCP server '{name}'")
        if outcome == "disabled":
            return err(409, f"MCP server '{name}' is disabled")
        return {"ok": True}

    # ── Homelab: riko-ops proxy (docs/HOMELAB.md Part B) ────────────────
    # Bodies are passed through, never logged; secret values are re-masked
    # defensively on the way out (hub/homelab.py). riko-ops unreachable →
    # 502, not configured → 503, riko-ops validation → its 4xx.
    def homelab_fail(e: _homelab.OpsError) -> JSONResponse:
        code = (503 if e.kind == "not_configured"
                else 422 if e.kind == "rejected" and e.status in (400, 404, 422)
                else 502)
        return JSONResponse({"error": e.message, "detail": e.message},
                            status_code=code)

    def homelab_resync() -> None:
        """Apply the env-default server list and reconnect the active
        homelab servers right now (the save/test path: riko-ops restarted
        its backends, so old sessions are stale)."""
        mcp_manager.sync(mcp_servers())
        for name in homelab.active():
            try:
                mcp_manager.restart(name)
            except Exception:
                pass

    @app.get("/api/homelab/status")
    def get_homelab_status():
        """{configured, reachable, error, backends (riko-ops's view), mcp
        (hub-side connection rows for linux/proxmox/opnsense)}."""
        rows = {r["name"]: r for r in mcp_manager.status(mcp_servers())
                if r.get("name") in _homelab.BACKENDS}
        if not homelab.configured:
            return {"configured": False, "reachable": False,
                    "error": _homelab.NOT_CONFIGURED_MSG,
                    "backends": {}, "mcp": rows}
        try:
            ops_status = homelab.admin_status()
        except _homelab.OpsError as e:
            return {"configured": True, "reachable": False,
                    "error": e.message, "backends": {}, "mcp": rows}
        return {"configured": True, "reachable": True, "error": "",
                "backends": ops_status.get("backends") or {}, "mcp": rows}

    @app.get("/api/homelab/config")
    def get_homelab_config():
        """riko-ops's config with every secret shown as {set: bool}."""
        try:
            return homelab.admin_get_config()
        except _homelab.OpsError as e:
            return homelab_fail(e)

    @app.put("/api/homelab/config")
    async def put_homelab_config(request: Request):
        """Partial update forwarded to riko-ops (deep-merge there: an
        absent secret = unchanged, "" = clear), then refresh the
        env-default servers and reconnect the changed ones."""
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(422, "body must be a JSON object")
        try:
            config = homelab.admin_put_config(body)
        except _homelab.OpsError as e:
            return homelab_fail(e)
        status = homelab.refresh(homelab_resync)
        # riko-ops restarted every backend this write touched; refresh()
        # only syncs when the WANTED server set changed, so reconnect the
        # restarted ones explicitly — their tool lists (deny/extra_allow)
        # otherwise stay stale on the hub until the next (re)connect.
        for name in homelab.last_restarted:
            if name in homelab.active():
                try:
                    mcp_manager.restart(name)
                except Exception:
                    pass
        return {"config": config, "status": status}

    @app.get("/api/homelab/ssh-key")
    def get_homelab_ssh_key():
        """riko-ops's SSH public key + fingerprint (public key, so not a
        secret — the owner pastes it into authorized_keys)."""
        try:
            return homelab.ssh_key()
        except _homelab.OpsError as e:
            return homelab_fail(e)

    @app.post("/api/homelab/test/{name}")
    async def post_homelab_test(name: str, request: Request):
        """Forward a backend test (linux: optional {host: alias}). Longer
        timeout than the plain admin calls; refreshes the server list."""
        if name not in _homelab.BACKENDS:
            return err(422, f"unknown homelab backend '{name}'")
        body: dict | None = None
        raw = await request.body()
        if raw:
            try:
                body = json.loads(raw)
            except Exception:
                return err(400, "invalid JSON body")
            if not isinstance(body, dict):
                return err(422, "body must be a JSON object")
        try:
            out = homelab.test(name, body)
        except _homelab.OpsError as e:
            return homelab_fail(e)
        homelab.refresh(homelab_resync)
        return out

    # ── Tool forge proxy (docs/TOOL_FORGE.md TF2) ────────────────────────
    # /api/forge/* mirrors the forge admin API 1:1 (docs/API.md "Tool
    # forge"). All proxy discipline lives in hub/forge.py: bodies are never
    # logged, secrets never reach the hub DB, no upstream redirects are
    # followed, size + content-type caps, and ids are validated before any
    # request leaves the hub (a '../x' id never hits the wire). Not
    # configured → 503, unreachable → 502, forge's own 4xx pass through.
    def forge_save_permission(name: str, perm: str) -> None:
        """tools.permissions[mcp_forge__<name>] — the explicit map entry
        beats the forge server's default_permission 'ask' (owner may set
        ask/always/never per tool on the page)."""
        saved = dict(store.get_json("tools", {}))
        perms = dict(saved.get("permissions") or {})
        perms[name] = perm
        saved["permissions"] = perms
        store.set_json("tools", saved)

    def forge_get_permission(name: str) -> str:
        return str((tools_settings().get("permissions") or {}).get(name) or "")

    _forge.register_routes(
        app, forge, forge_poller, mcp_manager=mcp_manager,
        mcp_servers=mcp_servers, save_permission=forge_save_permission,
        get_permission=forge_get_permission)

    # ── client-tool channel (docs/ROUNDS.md R1-B) ──────────────────────
    @app.get("/api/clients")
    def get_clients():
        """Online clients and the tools they can run right now."""
        return {"clients": clients_hub.online_clients(),
                "heartbeat_s": _clients.HEARTBEAT_S,
                "offline_after_s": _clients.OFFLINE_AFTER_S}

    @app.post("/api/clients/{client_id}/register")
    async def post_client_register(client_id: str, request: Request):
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        try:
            out = clients_hub.register(client_id, str(body.get("name") or ""),
                                       str(body.get("kind") or ""),
                                       body.get("tools") or [],
                                       body=body.get("body"),
                                       prefs=body.get("prefs"))
        except ValueError as e:
            return err(422, str(e))
        # MA1: remember (or forget) the client's Music Assistant player name
        music_assistant.note_registration(
            client_id, body.get("music_player"), str(body.get("name") or ""),
            str(body.get("kind") or "").strip().lower())
        return out

    @app.post("/api/clients/{client_id}/heartbeat")
    def post_client_heartbeat(client_id: str):
        if not clients_hub.heartbeat(client_id):
            return err(404, "register first")
        return {"ok": True, "heartbeat_s": _clients.HEARTBEAT_S}

    @app.get("/api/clients/{client_id}/requests")
    async def get_client_requests(client_id: str, request: Request):
        """Long-poll for tool calls to run (clients poll every ~30 s cycle;
        `wait` is capped at 60 s). An empty list means 'nothing yet'."""
        try:
            wait = float(request.query_params.get("wait") or 25)
        except ValueError:
            return err(422, "wait must be a number")
        try:
            reqs = await run_in_threadpool(clients_hub.take_requests, client_id, wait)
        except KeyError:
            return err(404, "register first")
        return {"requests": reqs,
                "approval_timeout_s": _clients.APPROVAL_TIMEOUT_S}

    @app.post("/api/clients/{client_id}/results")
    async def post_client_result(client_id: str, request: Request):
        try:
            body = await request.json()
        except Exception:
            return err(400, "invalid JSON body")
        if not isinstance(body, dict):
            return err(400, "body must be a JSON object")
        out = clients_hub.submit_result(
            client_id, str(body.get("request_id") or ""),
            bool(body.get("ok")), body.get("result"), body.get("error"),
            body.get("approved"))
        if out is None:
            return err(404, "unknown request (already timed out?)")
        return {"ok": True, **out}

    @app.delete("/api/clients/{client_id}", status_code=204)
    def delete_client(client_id: str):
        clients_hub.forget(client_id)

    # ── Dashboard: Home Assistant proxy (docs/ANDROID.md Round W1) ─────
    # The Android kiosk only ever talks to the hub: RIKO_HA_URL (HA base
    # URL) + RIKO_HA_TOKEN (long-lived token, the mcp_defaults pair) stay
    # here and the token never enters a response, log line or exception
    # message. The pinned tile list (PUT /api/dashboard/config) is the
    # action allowlist — HA's REST API ignores HA's own Assist exposure
    # setting, so the hub must not act on unpinned entities (403). Error
    # bodies follow the homelab proxy shape ({error, detail}, same text).
    _ha_md = mcp_defaults or {}
    ha_dash = _dashboard.HaDashboard(
        str(_ha_md.get("ha_url") or os.getenv("RIKO_HA_URL", "")),
        str(_ha_md.get("ha_token") or os.getenv("RIKO_HA_TOKEN", "")))
    _DASH_ENTITY_RE = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")

    def dash_fail(e: _dashboard.HaError) -> JSONResponse:
        return JSONResponse({"error": e.message, "detail": e.message},
                            status_code=e.status)

    def dash_msg(message: str, status: int = 400) -> JSONResponse:
        return JSONResponse({"error": message, "detail": message},
                            status_code=status)

    def pinned_entries() -> list:
        """Stored tile entries: plain entity_id strings (the original shape,
        live rows keep working untouched) or {"entity_id", "name"} objects
        with an optional owner label (hub/dashboard.py normalize_pinned).
        Unusable rows are skipped, order kept."""
        ents = store.get_json("dashboard", {}).get("ha_entities")
        if not isinstance(ents, list):
            return []
        return [e for e in ents
                if _dashboard.ENTITY_RE.fullmatch(_dashboard.entry_id(e))]

    def pinned_entities() -> list:
        return [_dashboard.entry_id(e) for e in pinned_entries()]

    # ── Music Assistant status (docs/MUSIC_ASSISTANT.md MA1) — read-only,
    # behind the hub key like every /api route; a literal path with no
    # parameterised sibling under /api/music-assistant/.
    @app.get("/api/music-assistant/status")
    def get_music_assistant_status():
        """{configured, available, players:[{entity_id, name, state}]}."""
        return music_assistant.status()

    @app.get("/api/music-assistant/client-player")
    def get_ma_client_player(client_id: str = ""):
        """Round MA4 (docs/API.md "Music Assistant client player"): the
        state of the MA player a client REGISTERED (the PC's desktop
        companion) — {client_id, registered, player, known, available,
        entity_id, state, playing, title, artist, album}. Cached ~1.5 s
        hub-side; `known: false` = HA/MA could not say (the desktop then
        never ducks/dances). Read-only, behind the hub key."""
        cid = str(client_id or "").strip()
        mem = music_assistant.remembered().get(cid) if cid else None
        name = str((mem or {}).get("player") or "")
        if not name:
            return {"client_id": cid, "registered": False, "player": "",
                    "known": False, "available": False, "entity_id": "",
                    "state": "", "playing": False, "title": "",
                    "artist": "", "album": ""}
        snap = music_assistant.player_snapshot(name)
        return {"client_id": cid, "registered": True, **snap}

    # ── Music Assistant panel (docs/MUSIC_ASSISTANT.md round MA3): the
    # Show's favourite-playlists page + output picker. Literal paths
    # first; the image/art proxies apply the SAME allowlist as the data
    # routes (current playlist list / MA player list) — see
    # hub/music_assistant_panel.py for the token rules.
    ma_panel = _ma_panel.MaPanel(music_assistant, store=store)

    def ma_fail(e: "_ma_panel.PanelError") -> JSONResponse:
        return JSONResponse({"detail": e.line, "line": e.line},
                            status_code=e.status)

    async def ma_body(request: Request):
        try:
            body = await request.json()
        except Exception:
            return None
        return body if isinstance(body, dict) else None

    @app.get("/api/music-assistant/playlists")
    def get_ma_playlists(favorite: str = "1"):
        """{playlists: [{id, uri, name, has_image}]} (cached ~2 min);
        favorite=0 lists the whole MA playlist library."""
        fav = str(favorite).strip().lower() not in ("0", "false", "no")
        try:
            return ma_panel.playlists(fav)
        except _ma_panel.PanelError as e:
            return ma_fail(e)

    @app.get("/api/music-assistant/players")
    def get_ma_players(client_id: str = ""):
        """{players: [{entity_id, name, state, title, artist, album,
        has_art, shuffle, repeat, volume}], active}."""
        try:
            return ma_panel.players(client_id)
        except _ma_panel.PanelError as e:
            return ma_fail(e)

    @app.post("/api/music-assistant/play")
    async def post_ma_play(request: Request):
        body = await ma_body(request)
        if body is None:
            return err(400, "body must be a JSON object")
        try:
            return await run_in_threadpool(
                ma_panel.play, str(body.get("playlist_id") or ""),
                str(body.get("uri") or ""), body.get("shuffle"),
                str(body.get("client_id") or ""))
        except _ma_panel.PanelError as e:
            return ma_fail(e)

    @app.post("/api/music-assistant/transfer")
    async def post_ma_transfer(request: Request):
        body = await ma_body(request)
        if body is None:
            return err(400, "body must be a JSON object")
        try:
            return await run_in_threadpool(
                ma_panel.transfer, str(body.get("to_entity_id") or ""),
                str(body.get("from_entity_id") or ""),
                str(body.get("client_id") or ""))
        except _ma_panel.PanelError as e:
            return ma_fail(e)

    @app.post("/api/music-assistant/control")
    async def post_ma_control(request: Request):
        body = await ma_body(request)
        if body is None:
            return err(400, "body must be a JSON object")
        try:
            return await run_in_threadpool(
                ma_panel.control, str(body.get("entity_id") or ""),
                str(body.get("action") or ""), body.get("value"))
        except _ma_panel.PanelError as e:
            return ma_fail(e)

    @app.get("/api/music-assistant/playlists/{playlist_id}/image")
    def get_ma_playlist_image(playlist_id: str):
        """Cover of a playlist in the CURRENT cached list only (TIDAL CDN
        without a token, or a relative HA path with it)."""
        try:
            data, ctype = ma_panel.playlist_image(playlist_id)
        except _ma_panel.PanelError as e:
            return ma_fail(e)
        return Response(content=data, media_type=ctype,
                        headers={"Cache-Control": "private, max-age=600"})

    @app.get("/api/music-assistant/players/{entity_id}/art")
    def get_ma_player_art(entity_id: str):
        """Now-playing art of an MA player in the current list only."""
        try:
            data, ctype = ma_panel.player_art(entity_id)
        except _ma_panel.PanelError as e:
            return ma_fail(e)
        return Response(content=data, media_type=ctype,
                        headers={"Cache-Control": "private, max-age=60"})

    @app.get("/api/dashboard/ha/status")
    def get_dashboard_ha_status():
        """{configured, reachable}; reachable = HA GET /api/ answered
        within 3 s, cached 30 s. Never raises: an unreachable HA is a
        normal dashboard state."""
        return ha_dash.status()

    @app.get("/api/dashboard/ha/entities")
    def get_dashboard_ha_entities(domain: str = "", q: str = ""):
        """Tile picker list {entities: [{entity_id, name, domain, state}]}
        from one (cached) GET /api/states; only LISTABLE_DOMAINS, sorted
        by domain then name. `domain=` filters, `q=` matches id/name."""
        try:
            rows = ha_dash.states()
        except _dashboard.HaError as e:
            return dash_fail(e)
        needle = q.strip().lower()
        out = []
        for row in rows:
            eid = str(row.get("entity_id") or "")
            d = eid.split(".", 1)[0]
            if d not in _dashboard.LISTABLE_DOMAINS:
                continue
            if domain and d != domain:
                continue
            name = _dashboard.entity_name(row)
            if needle and needle not in f"{eid} {name}".lower():
                continue
            out.append({"entity_id": eid, "name": name, "domain": d,
                        "state": str(row.get("state", "unknown"))})
        out.sort(key=lambda e: (e["domain"], e["name"].lower(), e["entity_id"]))
        return {"entities": out}

    @app.get("/api/dashboard/config")
    def get_dashboard_config():
        return {"ha_entities": pinned_entries()}

    @app.put("/api/dashboard/config")
    async def put_dashboard_config(request: Request):
        """Store the pinned tile list (≤ MAX_PINNED, order kept, shared by
        every dashboard client). Entries are entity_id strings (original
        shape) or {"entity_id", "name"} with an optional ≤40-char label;
        the stored list keeps the shape it was given. Pure hub-side:
        works with no HA."""
        try:
            body = await request.json()
        except Exception:
            return dash_msg("invalid JSON body")
        if not isinstance(body, dict):
            return dash_msg("body must be a JSON object")
        try:
            clean = _dashboard.normalize_pinned(body.get("ha_entities"))
        except ValueError as e:
            return dash_msg(str(e))
        store.set_json("dashboard", {"ha_entities": clean})
        ha_dash.invalidate_states()                 # tiles react at once
        return {"ha_entities": clean}

    # ── Round DB1 (docs/DASHBOARD.md): the info strip — owner settings,
    # headlines from RSS/Atom feeds (fetch_page SSRF guard, 1 MB, 10 s,
    # no DTDs) and synced lyrics from lrclib (cached in the store). All
    # logic lives in hub/dashboard_strip.py; the services ride app.state so
    # tests can swap the HTTP getter/guard for fakes.
    def strip_config() -> dict:
        cfg = dict(_strip.STRIP_DEFAULTS)
        saved = store.get_json("dashboard_strip", {})
        if isinstance(saved, dict):
            cfg.update({k: v for k, v in saved.items()
                        if k in _strip.STRIP_DEFAULTS})
        return cfg

    strip_headlines = _strip.Headlines(
        strip_config,
        lambda: bool(tools_settings().get("allow_private_fetch")))
    strip_lyrics = _strip.Lyrics(
        store, lambda: bool(strip_config().get("lyrics", True)))
    app.state.strip_headlines = strip_headlines
    app.state.strip_lyrics = strip_lyrics

    @app.get("/api/dashboard/strip")
    def get_dashboard_strip():
        """The strip's stored settings {feeds, per_feed, refresh_minutes,
        lyrics} (defaults filled in)."""
        return strip_config()

    @app.put("/api/dashboard/strip")
    async def put_dashboard_strip(request: Request):
        try:
            body = await request.json()
        except Exception:
            return dash_msg("invalid JSON body")
        try:
            clean = _strip.normalize_config(body, strip_config())
        except _strip.StripError as e:
            return dash_msg(str(e))
        store.set_json("dashboard_strip", clean)
        strip_headlines.invalidate()
        return clean

    @app.get("/api/dashboard/headlines")
    def get_dashboard_headlines():
        """{items:[{source,title}], updated, configured, refresh_s}."""
        return strip_headlines.get()

    @app.get("/api/dashboard/lyrics")
    def get_dashboard_lyrics(title: str = "", artist: str = "",
                             album: str = "", duration: float = 0.0):
        """{found, instrumental, synced:[{t_ms,line}], source:"lrclib"}."""
        return strip_lyrics.get(title[:300], artist[:300], album[:300],
                                duration if 0 <= duration < 36000 else 0.0)

    @app.get("/api/dashboard/ha/states")
    def get_dashboard_ha_states():
        """Tile feed: the pinned entities only, in pinned order, from one
        GET /api/states cached 2 s. `attrs` is the per-domain whitelist;
        a pinned entity HA doesn't know → state "unavailable". A pinned
        entry carrying a label ({"entity_id","name"}) overrides `name` —
        the Android tile shows `name`, so the label needs no app change."""
        pinned = pinned_entries()
        try:
            rows = {str(r.get("entity_id") or ""): r for r in ha_dash.states()}
        except _dashboard.HaError as e:
            return dash_fail(e)
        out = []
        for entry in pinned:
            eid = _dashboard.entry_id(entry)
            label = _dashboard.entry_label(entry)
            row = rows.get(eid)
            if row is None:
                item = _dashboard.unavailable_item(eid)
            else:
                pic = (_dashboard.picture_path(eid)
                       if _dashboard.relative_picture(row.get("attributes"))
                       else None)
                item = _dashboard.entity_item(row, picture_path=pic)
            if label:
                item["name"] = label
            out.append(item)
        return {"entities": out}

    @app.post("/api/dashboard/ha/action")
    async def post_dashboard_ha_action(request: Request):
        """{entity_id, action, value?} → {ok, state}: run one whitelisted
        service on a PINNED entity (anything else 403), then re-read the
        entity once after the settle delay so the tile updates."""
        try:
            body = await request.json()
        except Exception:
            return dash_msg("invalid JSON body")
        if not isinstance(body, dict):
            return dash_msg("body must be a JSON object")
        eid, action, value = body.get("entity_id"), body.get("action"), body.get("value")
        if not isinstance(eid, str) or not _DASH_ENTITY_RE.fullmatch(eid):
            return dash_msg("entity_id must be an 'domain.name' string")
        if not isinstance(action, str):
            return dash_msg("action must be a string")
        if eid not in pinned_entities():
            return dash_msg("Entity is not pinned to the dashboard", 403)
        domain = eid.split(".", 1)[0]

        def _run():
            current_target = None
            if domain == "climate":     # ±5 check against the live target
                try:
                    row = ha_dash.state(eid)
                except _dashboard.HaError:
                    row = None
                t = ((row or {}).get("attributes") or {}).get("temperature")
                if isinstance(t, (int, float)) and not isinstance(t, bool):
                    current_target = t
            try:
                service, extra = _dashboard.build_action(domain, action, value,
                                                         current_target)
            except ValueError as e:
                return dash_msg(str(e))
            try:
                ha_dash.call_service(domain, service, {"entity_id": eid, **extra})
            except _dashboard.HaError as e:
                return dash_fail(e)
            ha_dash.invalidate_states()
            time.sleep(_dashboard.ACTION_SETTLE_S)
            try:
                row = ha_dash.state(eid)
            except _dashboard.HaError as e:
                return dash_fail(e)
            if row is None:
                item = _dashboard.unavailable_item(eid)
            else:
                pic = (_dashboard.picture_path(eid)
                       if _dashboard.relative_picture(row.get("attributes"))
                       else None)
                item = _dashboard.entity_item(row, picture_path=pic)
            return {"ok": True, "state": item}

        return await run_in_threadpool(_run)

    @app.get("/api/dashboard/ha/picture/{entity_id}")
    def get_dashboard_ha_picture(entity_id: str):
        """Proxied tile artwork: the client never sees HA's entity_picture
        URL because it carries HA's short-lived media token. Serves ONLY
        pinned entities of PICTURE_DOMAINS (other domains may carry an
        entity_picture — camera snapshots, person avatars — and must not
        be pulled through here); follows only a RELATIVE /api/ picture
        path, capped at MAX_PICTURE_BYTES and image/*."""
        if not _DASH_ENTITY_RE.fullmatch(entity_id):
            return dash_msg("entity_id must be an 'domain.name' string")
        if entity_id not in pinned_entities():
            return dash_msg("Entity is not pinned to the dashboard", 403)
        if entity_id.split(".", 1)[0] not in _dashboard.PICTURE_DOMAINS:
            return dash_msg("entity has no dashboard picture", 404)
        try:
            row = ha_dash.state(entity_id)
        except _dashboard.HaError as e:
            return dash_fail(e)
        if row is None:
            return dash_fail(_dashboard.HaNotFound())
        picture = _dashboard.relative_picture(row.get("attributes") or {})
        if picture is None:
            # no artwork, or an absolute external URL (never proxied —
            # fetching it could send the HA token to another host)
            return dash_msg("entity has no dashboard picture", 404)
        try:
            pic = ha_dash.fetch_picture(picture)
        except _dashboard.HaError as e:
            return dash_fail(e)
        if pic is None:
            return dash_fail(_dashboard.HaNotFound())
        data, ctype = pic
        return Response(content=data, media_type=ctype)

    @app.get("/")
    def index():
        return FileResponse(STATIC_DIR / "index.html", media_type="text/html")


    # ── standalone ──────────────────────────────────────────────────────
    app.state.store = store
    app.state.events = events          # tests: publish/read the same ring
    app.state.motion = motion          # tests: swap the motion service
    app.state.tidal_hub = tidal_hub    # tests: drive TIDAL directly (T1)
    app.state.music_assistant = music_assistant   # tests: MA1 (settle_s)
    app.state.ma_panel = ma_panel                 # tests: MA3 (cdn_origin)
    app.state.brain = brain
    app.state.mcp = mcp_manager
    app.state.forge = forge            # tests: poke the forge client directly
    app.state.forge_poller = forge_poller  # tests: poll_once() synchronously
    app.state.pack_gate = pack_gate  # tests: poke the sticky window directly
    app.state.persona_lock_for = persona_lock_for  # tests: hold it to force reason=busy
    app.state.prewarm = prewarm_persona    # tests + device-side wake hooks
    app.state.prewarm_state = prewarm_state  # tests: peek the debounce clock

    # MCP servers from a previous run connect in the background as soon as
    # the app exists (works in local mode too, where the parent app may not
    # forward lifespan events); clean shutdown closes the sessions.
    try:
        mcp_manager.sync(mcp_servers())
    except Exception as e:
        events.publish("mcp_error", error=f"startup sync failed: "
                                          f"{type(e).__name__}: {e}"[:300])

    # Homelab (docs/HOMELAB.md Part B): learn which riko-ops backends exist
    # on a daemon thread — an unreachable riko-ops must never delay hub
    # startup or chat (the 10 s timeout runs off the request path). The hub
    # and riko-ops restart together on eve, so this is not a one-shot: the
    # thread retries the boot refresh with backoff (15 s doubling, capped
    # at 10 min) until its FIRST success, then keeps refreshing every
    # ~10 min so backends enabled/disabled elsewhere are picked up.
    # homelab_defaults {"backoff_s","backoff_cap_s","periodic_s","sleep"}
    # lets tests speed the cadence up; app.state.homelab_stop is a
    # threading.Event the thread sleeps through — set it to stop cleanly.
    app.state.homelab_stop = None
    if homelab.configured:
        homelab_stop = threading.Event()
        hb = dict(homelab_defaults or {})

        def _homelab_boot() -> None:
            try:
                homelab.boot_refresh(
                    lambda: mcp_manager.sync(mcp_servers()), homelab_stop,
                    sleep=hb.get("sleep"),
                    backoff_s=hb.get("backoff_s",
                                     _homelab.BOOT_BACKOFF_S),
                    backoff_cap_s=hb.get("backoff_cap_s",
                                         _homelab.BOOT_BACKOFF_CAP_S),
                    periodic_s=hb.get("periodic_s",
                                      _homelab.PERIODIC_REFRESH_S))
            except Exception as e:
                try:
                    events.publish("mcp_error", error=f"homelab refresh: "
                                                      f"{type(e).__name__}: {e}"[:300])
                except Exception:
                    pass
        threading.Thread(target=_homelab_boot, name="homelab-refresh",
                         daemon=True).start()
        app.state.homelab_stop = homelab_stop

    # Tool forge (docs/TOOL_FORGE.md TF2): poll GET /status every 60 s (and
    # right after a hub-side deploy/retire via forge_poller.wake()); the
    # forge MCP server reconnects ONLY when tools_version changes, and
    # `forge_update` events fire only on a real state change. All failures
    # are swallowed — a dead forge never touches chat. app.state.forge_stop
    # is the tests' clean-shutdown handle; forge_poller_defaults {"interval_s"}
    # speeds the cadence up in tests.
    app.state.forge_stop = None
    if forge.configured:
        forge_stop = threading.Event()
        fp = dict(forge_poller_defaults or {})

        def _forge_poll() -> None:
            try:
                forge_poller.run_forever(
                    forge_stop, float(fp.get("interval_s",
                                              _forge.POLL_INTERVAL_S)))
            except Exception as e:
                try:
                    events.publish("mcp_error", error=f"forge poll: "
                                                      f"{type(e).__name__}: {e}"[:300])
                except Exception:
                    pass
        threading.Thread(target=_forge_poll, name="forge-poll",
                         daemon=True).start()
        app.state.forge_stop = forge_stop

    # ── timer scheduler (docs/TIMERS.md H) ──────────────────────────────
    # Daemon thread, claims due timers every poll_s and fires them as chat
    # turns under the persona lock (never-interrupt). start() first resets
    # firing->pending: a timer claimed right before a crash fires late.
    timer_poll_s = max(1.0, float(timers_defaults.get("poll_s", 1.0)))
    timer_retry_s = max(1.0, float(timers_defaults.get("retry_delay_s", 30.0)))
    timer_scheduler = TimerScheduler(store, events, fire_timer_turn,
                                     persona_lock_for,
                                     poll_s=timer_poll_s,
                                     retry_delay_s=timer_retry_s,
                                     # web chat timers wait for their chat
                                     lock_for_timer=timer_lock_for)
    app.state.timer_scheduler = timer_scheduler
    # The thread only runs for a real hub (main() passes poll_s explicitly) —
    # test apps built via create_app() drive scheduler.tick() directly, so
    # per-test daemon threads never pile up. A test that wants the live loop
    # passes timers_defaults={"poll_s": ...} or {"start": True}.
    if timers_defaults.get("start") or timers_defaults.get("poll_s") is not None:
        timer_scheduler.start()

    # ── memory worker (round M2, docs/CONVERSATION_MEMORY.md) ───────────
    # Same thread discipline as the timer scheduler: main() opts in with
    # memory_defaults={"worker_start": True}; test apps drive
    # memory_worker.tick() directly so no daemon thread outlives a test
    # (that exact pattern caused a flake once).
    if memory_defaults.get("worker_start") \
            or memory_defaults.get("tick_s") is not None:
        memory_worker.start()
    # WC3: unclaimed uploads older than 24 h go at startup (and on upload)
    try:
        sweep_attachments(force=True)
    except Exception:
        log.exception("[webchat] startup attachment sweep failed")

    # ── spotify now_playing poller (music phase 1) ──────────────────────
    # Daemon thread like the timer scheduler: FAST polls GET /me/player
    # ≤ every 5 s WHILE PLAYING, keeps the slow interest-gated idle watch
    # (spotify.idle_poll_s, default 30 s) while NOT playing so external
    # play/resume is noticed, takes one snapshot at start (correct state
    # after a restart), and publishes now_playing only on state changes.
    # main() passes start=True; tests pass poll_s (the thread runs but
    # stays interest-gated, so their manual poll_tick()/idle_tick() drives
    # the cadence without competing API calls).
    app.state.spotify = spotify_hub
    if spotify_defaults.get("start") or spotify_defaults.get("poll_s") is not None:
        spotify_hub.start()

    @app.on_event("shutdown")
    async def _mcp_shutdown():
        await run_in_threadpool(mcp_manager.shutdown)

    @app.on_event("shutdown")
    async def _homelab_shutdown():
        # stop the boot/periodic refresh thread (the real hub path; tests
        # set app.state.homelab_stop themselves in teardown)
        if app.state.homelab_stop is not None:
            app.state.homelab_stop.set()

    @app.on_event("shutdown")
    async def _timers_shutdown():
        timer_scheduler.stop()

    @app.on_event("shutdown")
    async def _memory_shutdown():
        memory_worker.stop()

    @app.on_event("shutdown")
    async def _spotify_shutdown():
        spotify_hub.stop()

    return app


def main():
    import uvicorn

    data_dir = os.getenv("RIKO_HUB_DATA") or str(Path.cwd() / "data")
    llm_defaults = {
        "base_url": os.getenv("RIKO_LLM_BASE_URL", ""),
        "api_key": os.getenv("RIKO_LLM_API_KEY", ""),
        "model": os.getenv("RIKO_LLM_MODEL", "auto"),
    }
    tts_defaults = {
        "base_url": os.getenv("RIKO_TTS_BASE_URL", ""),  # empty = TTS off
        "enabled": os.getenv("RIKO_TTS_ENABLED", "1").strip().lower()
                   in ("1", "true", "yes", "on"),
    }
    tools_defaults = {
        "searxng_url": os.getenv("RIKO_SEARXNG_URL", ""),  # empty = web_search off
        "allow_private_fetch": os.getenv("RIKO_ALLOW_PRIVATE_FETCH", "")
                               .strip().lower() in ("1", "true", "yes", "on"),
        # weather unit preset: auto|metric|uk|us (legacy imperial -> us)
        "units": _weather.normalize_preset(os.getenv("RIKO_UNITS", "")),
    }
    # Location (docs/API.md "Weather"): RIKO_LOCATION is a plain place name
    # ("Gloucester, UK" or a postcode-ish town) used until the owner picks a
    # place on the Settings page; geocoded lazily at first use (cached).
    location_defaults = {"place": os.getenv("RIKO_LOCATION", "")}
    # Music phase 1 (docs/SPOTIFY_NOTES.md): RIKO_SPOTIFY_ACCOUNTS_URL /
    # RIKO_SPOTIFY_API_URL override the Spotify hosts (tests point them at
    # the in-repo fake server); the client id itself is Settings-page-only.
    # start=True: the real hub runs the now_playing poller thread.
    spotify_defaults = {
        "accounts_url": os.getenv("RIKO_SPOTIFY_ACCOUNTS_URL", ""),
        "api_url": os.getenv("RIKO_SPOTIFY_API_URL", ""),
        "start": True,
    }
    # TIDAL (docs/ANDROID.md T1): RIKO_TIDAL_CLIENT_ID / RIKO_TIDAL_CLIENT_SECRET
    # are the app credentials from the TIDAL developer dashboard and live ONLY
    # in the hub's .env (never the database, never a GET). The *_URL overrides
    # point the three hosts at the in-repo fake server in tests.
    tidal_defaults = {
        "client_id": os.getenv("RIKO_TIDAL_CLIENT_ID", ""),
        "client_secret": os.getenv("RIKO_TIDAL_CLIENT_SECRET", ""),
        "auth_url": os.getenv("RIKO_TIDAL_AUTH_URL", ""),
        "api_url": os.getenv("RIKO_TIDAL_API_URL", ""),
        "login_url": os.getenv("RIKO_TIDAL_LOGIN_URL", ""),
    }
    # Home Assistant (docs/API.md "Home Assistant via MCP"): RIKO_HA_URL is
    # the HA base URL, RIKO_HA_TOKEN the long-lived access token; both set =
    # the built-in 'homeassistant' MCP server is offered. The token never
    # enters the database — the server config only carries ${RIKO_HA_TOKEN}.
    mcp_defaults = {
        "ha_url": os.getenv("RIKO_HA_URL", ""),
        "ha_token": os.getenv("RIKO_HA_TOKEN", ""),
        # Homelab (docs/HOMELAB.md Part B): RIKO_OPS_URL is the riko-ops
        # base URL (eve), RIKO_OPS_KEY its bearer key; both set = the
        # linux/proxmox/opnsense env-default MCP servers + the Homelab tab.
        # The key never enters the database — the server configs only
        # carry the ${RIKO_OPS_KEY} placeholder.
        "ops_url": os.getenv("RIKO_OPS_URL", ""),
        "ops_key": os.getenv("RIKO_OPS_KEY", ""),
        # Tool forge (docs/TOOL_FORGE.md TF2): RIKO_FORGE_URL is the
        # riko-forge base URL (eve), RIKO_FORGE_KEY its bearer key; both
        # set = the env-default `forge` MCP pack + the Forge tab. The key
        # never enters the database — the server config only carries the
        # ${RIKO_FORGE_KEY} placeholder.
        "forge_url": os.getenv("RIKO_FORGE_URL", ""),
        "forge_key": os.getenv("RIKO_FORGE_KEY", ""),
    }
    # text-to-motion (docs/SELF_ANIMATION.md Round M2): RIKO_MOTION_URL is
    # the riko-motion base URL (eve), RIKO_MOTION_KEY its bearer token; both
    # set = the generate_animation tool may be offered (health-gated).
    motion_defaults = {
        "url": os.getenv("RIKO_MOTION_URL", ""),
        "key": os.getenv("RIKO_MOTION_KEY", ""),
    }
    # web chat listener (docs/WEBCHAT.md "The second port"): default 8005,
    # '' or 0 = off. Same process, same app state; see hub/chat_listener.py.
    try:
        from .chat_listener import ChatListener, parse_chat_port, parse_public_port
    except ImportError:  # standalone: modules sit next to this file (Docker: /app)
        from chat_listener import (ChatListener, parse_chat_port,  # type: ignore[no-redef]
                                   parse_public_port)
    chat_port = parse_chat_port(os.getenv("RIKO_CHAT_PORT"))
    # the HOST-facing chat port GET /api/health reports (compose publishes
    # ${RIKO_CHAT_PORT}:8005, so inside docker the bind port is always 8005)
    chat_public_port = parse_public_port(os.getenv("RIKO_CHAT_PUBLIC_PORT"))
    app = create_app(data_dir, api_key=os.getenv("RIKO_HUB_KEY") or None,
                     motion_service=_motion.MotionService(
                         motion_defaults["url"], motion_defaults["key"]),
                     llm_defaults=llm_defaults, tts_defaults=tts_defaults,
                     tools_defaults=tools_defaults, mcp_defaults=mcp_defaults,
                     # real hub: the M2 memory worker thread runs (tests
                     # never get it unless they opt in, docs/CONVERSATION_MEMORY.md)
                     memory_defaults={"worker_start": True},
                     location_defaults=location_defaults,
                     timers_defaults={"poll_s": os.getenv("RIKO_TIMER_POLL_S", "1"),
                                      "allow_chaining": os.getenv(
                                          "RIKO_TIMER_ALLOW_CHAINING", "")
                                      .strip().lower() in ("1", "true", "yes", "on")},
                     spotify_defaults=spotify_defaults,
                     tidal_defaults=tidal_defaults,
                     chat_port=chat_port or None,
                     chat_public_port=chat_public_port or None)
    host = os.getenv("RIKO_HUB_HOST", "0.0.0.0")
    port = int(os.getenv("RIKO_HUB_PORT", "8002"))
    print(f"[hub] data={data_dir} llm={llm_defaults['base_url'] or '(not configured)'} "
          f"tts={tts_defaults['base_url'] or '(off)'} "
          f"searxng={tools_defaults['searxng_url'] or '(off)'} "
          f"homeassistant={'on' if mcp_defaults['ha_url'] and mcp_defaults['ha_token'] else '(off)'} "
          f"homelab={'on' if mcp_defaults['ops_url'] and mcp_defaults['ops_key'] else '(off)'} "
          f"forge={'on' if mcp_defaults['forge_url'] and mcp_defaults['forge_key'] else '(off)'} "
          f"motion={motion_defaults['url'] or '(not configured)'} "
          f"tidal={'on' if tidal_defaults['client_id'] and tidal_defaults['client_secret'] else '(off)'} "
          f"mcp={'on' if mcp_available() else 'unavailable: mcp package not installed'} "
          f"chat_port={chat_port or '(off)'}"
          + (f" (public {chat_public_port})" if chat_port and chat_public_port
             and chat_public_port != chat_port else ""))
    if not chat_port:
        uvicorn.run(app, host=host, port=port)
        return
    # two uvicorn.Servers in ONE asyncio loop: the main hub (lifespan on —
    # startup work runs once) and the chat listener (lifespan off; its /api
    # is forwarded in-process to the same app)
    import asyncio as _asyncio
    main_server = uvicorn.Server(uvicorn.Config(app, host=host, port=port))
    chat_server = uvicorn.Server(uvicorn.Config(
        ChatListener(app), host=host, port=chat_port, lifespan="off"))

    async def _serve_both():
        await _asyncio.gather(main_server.serve(), chat_server.serve())

    _asyncio.run(_serve_both())


if __name__ == "__main__":
    main()
