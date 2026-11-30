"""Home Assistant meta-tools (round HA1): ~5 compact hub tools the LLM sees
in place of the MCP server's 21 raw schemas.

Measured live: HA's `/api/mcp` server ships 21 tools (16.0k openai schema
chars ≈ 5.7k real LLM tokens) on EVERY turn — the bulk of a "what time is
it" prompt. These meta-tools (~4.0k chars ≈ ~1k est tokens) dispatch onto
the SAME MCP
connection (MCPManager.call), so Home Assistant's own allow-list stays the
permission model: a call the Assist exposure forbids fails in HA with the
same error text, which is handed back to the model (shortened, never
rewritten). The hub NEVER talks to HA's REST API from here — if the MCP
connection is down the tools say so, no bypass.

Server config `expose: meta` (the default for 'homeassistant';
`expose: raw` brings the raw pack back) turns this on; hub/server.py wires
build_meta_specs() into build_turn_specs next to the raw mcp_specs.

Every raw tool of the live 21-tool list maps to exactly one action:
  homeassistant__GetLiveContext          ha_state (also ha_control.toggle)
  intent__HassTurnOn                     ha_control on / toggle
  intent__HassTurnOff                    ha_control off / toggle
  light__HassLightSet                    ha_control set_light
  climate__HassClimateSetTemperature     ha_control set_temperature
  intent__HassSetPosition                ha_control set_position
  intent__HassStopMoving                 ha_control stop
  intent__HassCancelAllTimers            ha_control cancel_timers
  assist_satellite__HassBroadcast        ha_control broadcast
  llm__GetDateTime                       ha_admin date_time
  system_health__get_system_info         ha_admin system_info
  config__get_config_entries             ha_admin config_entries
  config__reload_config_entry            ha_admin reload_config_entry
  config__search_integrations            ha_admin search_integrations
  search__search                         ha_admin search (also ha_history)
  homeassistant__search_actions          ha_admin search_actions
  homeassistant__call_action             ha_admin call_action
  homeassistant__render_template         ha_admin render_template
  history__get_history                   ha_history
  system_log__get_entries                ha_logs core
  hassio__get_logs                       ha_logs supervisor
Media intents (media_player__HassMediaPause/Unpause/Next/Previous/Stop,
HassSetVolume) are not exposed by this HA; when an HA DOES expose them the
matching ha_control actions appear automatically (they join the enum only
while the raw tools exist), so the table below carries them too.
"""
import json

try:
    from .tools.registry import ToolSpec
    from . import mcpmanager as _mgr
except (ImportError, SystemError):  # standalone: hub/ is on sys.path
    from tools.registry import ToolSpec  # type: ignore[no-redef]
    import mcpmanager as _mgr  # type: ignore[no-redef]

HA_SERVER = "homeassistant"
META_TOOL_NAMES = ("ha_state", "ha_control", "ha_history", "ha_logs",
                   "ha_admin")
# payload caps: HA's live context is ~24k chars on the owner's install
STATE_MAX_CHARS = 6000
RESULT_MAX_CHARS = 6000
ERROR_MAX_CHARS = 400

GLC = "homeassistant__GetLiveContext"

# action -> raw backend tool (control)
_CONTROL_TOOLS = {
    "on": "intent__HassTurnOn",
    "off": "intent__HassTurnOff",
    "set_light": "light__HassLightSet",
    "set_temperature": "climate__HassClimateSetTemperature",
    "set_position": "intent__HassSetPosition",
    "stop": "intent__HassStopMoving",
    "cancel_timers": "intent__HassCancelAllTimers",
    "broadcast": "assist_satellite__HassBroadcast",
    # media: enum-conditional, only while HA exposes them
    "pause": "media_player__HassMediaPause",
    "resume": "media_player__HassMediaUnpause",
    "next": "media_player__HassMediaNext",
    "previous": "media_player__HassMediaPrevious",
    "stop_media": "media_player__HassMediaStop",
    "set_volume": "media_player__HassSetVolume",
}
_CONTROL_BASE = ("on", "off", "toggle", "set_light", "set_temperature",
                 "set_position", "stop", "cancel_timers", "broadcast")
_MEDIA_ACTIONS = ("pause", "resume", "next", "previous", "stop_media",
                  "set_volume")
_ADMIN_TOOLS = {
    "date_time": "llm__GetDateTime",
    "system_info": "system_health__get_system_info",
    "config_entries": "config__get_config_entries",
    "reload_config_entry": "config__reload_config_entry",
    "search_integrations": "config__search_integrations",
    "search": "search__search",
    "search_actions": "homeassistant__search_actions",
    "call_action": "homeassistant__call_action",
    "render_template": "homeassistant__render_template",
}
_ADMIN_BASE = tuple(_ADMIN_TOOLS)
_HISTORY_TOOL = "history__get_history"
_LOG_TOOLS = {"core": "system_log__get_entries",
              "supervisor": "hassio__get_logs"}


def meta_supported(server: str) -> bool:
    """`expose: meta` is implemented for the Home Assistant pack only."""
    return str(server or "").strip().lower() in _mgr.META_DEFAULT_SERVERS


def _short_err(e: Exception) -> RuntimeError:
    """HA's own error text, verbatim but short (the tool loop wraps it)."""
    msg = str(e).strip() or type(e).__name__
    return RuntimeError(msg[:ERROR_MAX_CHARS])


def _unwrap_text(payload) -> str:
    """manager.call payload -> plain text, HA-JSON-wrapped results opened."""
    text = ""
    if isinstance(payload, dict):
        text = str(payload.get("text") or "")
        if not text:
            text = json.dumps(payload.get("structured") or payload,
                              ensure_ascii=False)
    else:
        text = str(payload or "")
    try:
        got = json.loads(text)
    except (ValueError, TypeError):
        return text
    if isinstance(got, dict):
        for key in ("result", "text", "output"):
            if isinstance(got.get(key), str):
                return got[key]
    return text


def _cap(text: str, cap: int) -> dict:
    clipped = text if len(text) <= cap else (
        text[:cap] + f"\n…[truncated at {cap} chars — narrow the name/domain]")
    return {"text": clipped}


def _clean(**kw) -> dict:
    return {k: v for k, v in kw.items() if v not in (None, "")}


# ── ha_state ────────────────────────────────────────────────────────────────

def _run_state(call, args: dict) -> dict:
    payload = call(GLC, _clean(name=args.get("name"),
                               area=args.get("area"),
                               domain=args.get("domain")))
    return _cap(_unwrap_text(payload), STATE_MAX_CHARS)


# ── ha_control ──────────────────────────────────────────────────────────────

_OFFISH = ("off", "closed", "idle", "unavailable", "unknown", "paused",
           "standby", "not home", "locked", "docked", "drying")


def _context_blocks(call, args: dict) -> list[str]:
    payload = call(GLC, _clean(name=args.get("name"), area=args.get("area"),
                               domain=args.get("domain"),
                               device_class=args.get("device_class")))
    text = _unwrap_text(payload)
    blocks, cur = [], None
    for line in text.split("\n"):
        if line.startswith("- "):
            cur = [line]
            blocks.append(cur)
        elif cur is not None:
            cur.append(line)
    # local filter: real HA honours the GetLiveContext filters, but the
    # toggle decision must only see the targeted blocks either way
    needles = [str(args.get(k) or "").strip().lower()
               for k in ("name", "area", "domain", "device_class")]
    needles = [n for n in needles if n]
    if needles:
        hit = [b for b in blocks
               if all(n in "\n".join(b).lower() for n in needles)]
        blocks = hit or blocks  # never leave the caller empty-handed
    return ["\n".join(b) for b in blocks]


def _block_state(block: str) -> str:
    for line in block.split("\n"):
        if line.strip().startswith("state:"):
            return line.split(":", 1)[1].strip().strip("'\"").lower()
    return ""


def _toggle_target(call, args: dict) -> str:
    """Pick on vs off from the live context (HA's MCP has no toggle tool)."""
    blocks = _context_blocks(call, args)
    if not blocks:
        raise _short_err(RuntimeError(
            "no exposed device matched that name/area for toggle — "
            "use action on or off"))
    states = {_block_state(b) for b in blocks}
    states.discard("")
    if not states:
        raise _short_err(RuntimeError("could not read a state to toggle — "
                                      "use action on or off"))
    return "off" if any(s not in _OFFISH for s in states) else "on"


def _map_control(args: dict, call) -> tuple[str, dict]:
    action = str(args.get("action") or "").strip().lower()
    tgt = _clean(name=args.get("name"), area=args.get("area"),
                 floor=args.get("floor"), domain=args.get("domain"),
                 device_class=args.get("device_class"))
    if action == "toggle":
        action = _toggle_target(call, args)
    if action in ("on", "off"):
        return _CONTROL_TOOLS[action], tgt
    if action == "set_light":
        set_args = _clean(brightness=args.get("brightness"),
                          color=args.get("color"),
                          temperature=args.get("color_temperature"))
        if not set_args:
            raise _short_err(RuntimeError(
                "set_light needs brightness, color or color_temperature"))
        return _CONTROL_TOOLS[action], {**tgt, **set_args}
    if action == "set_temperature":
        if args.get("temperature") is None:
            raise _short_err(RuntimeError("set_temperature needs temperature"))
        return _CONTROL_TOOLS[action], {
            **tgt, "temperature": args["temperature"]}
    if action == "set_position":
        if args.get("position") is None:
            raise _short_err(RuntimeError("set_position needs position"))
        return _CONTROL_TOOLS[action], {**tgt, "position": args["position"]}
    if action in ("stop", "cancel_timers"):
        return _CONTROL_TOOLS[action], (
            tgt if action == "stop" else _clean(area=args.get("area")))
    if action == "broadcast":
        message = str(args.get("message") or "").strip()
        if not message:
            raise _short_err(RuntimeError("broadcast needs message"))
        return _CONTROL_TOOLS[action], {"message": message}
    if action in ("pause", "resume", "next", "previous", "stop_media"):
        return _CONTROL_TOOLS[action], tgt
    if action == "set_volume":
        if args.get("volume") is None:
            raise _short_err(RuntimeError("set_volume needs volume"))
        return _CONTROL_TOOLS[action], {
            **tgt, "volume_level": args["volume"]}
    raise _short_err(RuntimeError(f"unknown ha_control action '{action}'"))


def _label_control(args: dict):
    action = str(args.get("action") or "")
    raw = _CONTROL_TOOLS.get(action, "intent__HassTurnOn"
                             if action == "toggle" else "")
    return _mgr.progress_label(HA_SERVER, raw, args) if raw \
        else f"home assistant: {action}"


# ── ha_history / ha_logs ────────────────────────────────────────────────────

def _resolve_entity_ids(call, name: str) -> list[str]:
    """search__search turns a friendly name into registry ids."""
    payload = call("search__search", _clean(query=name, type="entities"))
    text = _unwrap_text(payload)
    ids: list[str] = []

    def walk(node):
        if len(ids) >= 5:
            return
        if isinstance(node, str):
            if "." in node and len(ids) < 5:
                ids.append(node)
        elif isinstance(node, dict):
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)
    try:
        walk(json.loads(text))
    except (ValueError, TypeError):
        for word in text.replace(",", " ").split():
            if "." in word:
                ids.append(word.strip("\"'[]"))
            if len(ids) >= 5:
                break
    return [i for i in ids if i]


def _run_history(call, args: dict) -> dict:
    raw_ids = args.get("entity_ids")
    ids = ([s.strip() for s in str(raw_ids).split(",") if s.strip()]
           if isinstance(raw_ids, str) else list(raw_ids or []))
    if not ids and args.get("name"):
        ids = _resolve_entity_ids(call, str(args["name"]))
    if not ids:
        raise _short_err(RuntimeError(
            "no entity id for that name — give entity_ids "
            "(comma-separated) or a device name from ha_state"))
    payload = call(_HISTORY_TOOL, _clean(
        entity_ids=ids, start_time=args.get("start_time"),
        end_time=args.get("end_time"), period=args.get("period")))
    return _cap(_unwrap_text(payload), RESULT_MAX_CHARS)


def _run_logs(call, args: dict) -> dict:
    source = str(args.get("action") or "core").strip().lower()
    if source not in _LOG_TOOLS:
        raise _short_err(RuntimeError(
            f"unknown ha_logs action '{source}' (core or supervisor)"))
    payload = call(_LOG_TOOLS[source], _clean(
        level=args.get("level"), logger=args.get("logger"),
        contains=args.get("contains"), limit=args.get("limit")))
    return _cap(_unwrap_text(payload), RESULT_MAX_CHARS)


# ── ha_admin ────────────────────────────────────────────────────────────────

def _map_admin(args: dict) -> tuple[str, dict]:
    action = str(args.get("action") or "").strip().lower()
    if action == "date_time":
        return _ADMIN_TOOLS[action], {}
    if action == "system_info":
        return _ADMIN_TOOLS[action], {}
    if action == "config_entries":
        return _ADMIN_TOOLS[action], _clean(domain=args.get("domain"),
                                            status=args.get("status"))
    if action == "reload_config_entry":
        if not args.get("entry_id"):
            raise _short_err(RuntimeError("reload_config_entry needs entry_id"))
        return _ADMIN_TOOLS[action], {"entry_id": str(args["entry_id"])}
    if action in ("search_integrations", "search", "search_actions"):
        if not args.get("query"):
            raise _short_err(RuntimeError(f"{action} needs query"))
        extra = ({"type": args.get("type")} if action != "search_actions"
                 else {})
        return _ADMIN_TOOLS[action], _clean(query=str(args["query"]), **extra)
    if action == "call_action":
        if not args.get("target_action"):
            raise _short_err(RuntimeError(
                "call_action needs target_action (an action id from "
                "search_actions)"))
        out: dict = {"action": str(args["target_action"])}
        for key in ("target", "data"):
            v = args.get(key)
            if isinstance(v, str):
                try:
                    v = json.loads(v)
                except ValueError:
                    v = None
            if v:
                out[key] = v
        return _ADMIN_TOOLS[action], out
    if action == "render_template":
        if not args.get("template"):
            raise _short_err(RuntimeError("render_template needs template"))
        out = {"template": str(args["template"])}
        if isinstance(args.get("variables"), dict):
            out["variables"] = args["variables"]
        return _ADMIN_TOOLS[action], out
    raise _short_err(RuntimeError(f"unknown ha_admin action '{action}'"))


# ── spec assembly ───────────────────────────────────────────────────────────

_TARGET_PROPS = {
    "name": {"type": "string", "description": "device name"},
    "area": {"type": "string", "description": "room/area (targets the whole area)"},
    "domain": {"type": "string", "description": "domain: light, switch, cover, fan, climate, media_player…"},
    "device_class": {"type": "string"},
    "floor": {"type": "string"},
}

_STATE_SCHEMA = {
    "type": "object",
    "properties": {
        **{k: _TARGET_PROPS[k] for k in ("name", "area", "domain")},
    },
}

_CONTROL_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string"},  # enum filled per server at build time
        **{k: _TARGET_PROPS[k] for k in ("name", "area", "domain",
                                         "device_class", "floor")},
        "brightness": {"type": "integer", "description": "0-100 (set_light)"},
        "color": {"type": "string", "description": "named color or hex"},
        "color_temperature": {"type": "integer", "description": "mireds, 153-500 (set_light)"},
        "temperature": {"type": "number", "description": "target temperature"},
        "position": {"type": "integer", "description": "0-100, 0 closed (set_position)"},
        "volume": {"type": "integer", "description": "0-100 (set_volume)"},
        "message": {"type": "string", "description": "announcement text"},
    },
    "required": ["action"],
}

_HISTORY_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "device name (resolved to entity ids)"},
        "entity_ids": {"type": "string", "description": "comma-separated entity ids"},
        "start_time": {"type": "string", "description": "ISO datetime"},
        "end_time": {"type": "string", "description": "ISO datetime"},
        "period": {"type": "number", "description": "look-back window"},
    },
}

_LOGS_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["core", "supervisor"]},
        "level": {"type": "string", "enum": ["ERROR", "WARNING", "INFO"]},
        "logger": {"type": "string", "description": "dotted logger name"},
        "contains": {"type": "string", "description": "substring filter"},
        "limit": {"type": "integer"},
    },
}

_ADMIN_SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string"},  # enum filled per server at build time
        "query": {"type": "string", "description": "search text"},
        "type": {"type": "string", "description": "search type: entities, devices, areas"},
        "domain": {"type": "string", "description": "integration domain"},
        "status": {"type": "string"},
        "entry_id": {"type": "string"},
        "target_action": {"type": "string", "description": "action id to run (call_action)"},
        "target": {"type": "string", "description": "JSON: target entity/device/area (call_action)"},
        "data": {"type": "string", "description": "JSON: action data (call_action)"},
        "template": {"type": "string", "description": "Jinja2 template (render_template)"},
    },
    "required": ["action"],
}

_DESCRIPTIONS = {
    "ha_state": ("Home Assistant live state: voice-exposed devices with "
                 "their states (on/off, brightness, temperature, sensors, "
                 "open/closed) and areas. The ONE source for what exists — "
                 "never guess names."),
    "ha_control": ("Control Home Assistant devices (voice-exposed ones only). "
                   "Target by name or area. broadcast announces a message on "
                   "the smart speakers."),
    "ha_history": ("Past states of Home Assistant devices. Give a device "
                   "name or entity ids."),
    "ha_logs": ("Home Assistant error/warning logs (core integration log or "
                "supervisor/add-on log)."),
    "ha_admin": ("Home Assistant admin: date/time, system health, "
                 "integrations, entity/action search, running an action, "
                 "rendering a template."),
}


def _uniform_permission(cfg: dict, raw_tools: list[str]) -> str:
    """If EVERY raw tool behind a meta-tool carries the same explicit
    per-server permission, the meta-tool inherits it (so `never` hides and
    `ask` gates). Mixed overrides fall through to the server default."""
    perms = cfg.get("tool_permissions") or {}
    vals = {str(perms[_mgr.model_tool_name(HA_SERVER, t)])
            for t in raw_tools if _mgr.model_tool_name(HA_SERVER, t) in perms}
    vals.discard("")
    return vals.pop() if len(vals) == 1 else ""


def build_meta_specs(manager, servers_cfg: list[dict]) -> list[ToolSpec]:
    """The ha_* ToolSpecs for every enabled, expose=meta Home Assistant
    server. Offered even while the backend is down (the run() then reports
    the connection state instead of crashing). Action enums include
    media_player intents only while the READY server actually exposes those
    raw tools; a server that is still connecting gets the stable base set
    so the prompt-cache tools array does not flap."""
    specs: list[ToolSpec] = []
    for cfg in servers_cfg or []:
        name = str((cfg or {}).get("name") or "")
        if not name or not cfg.get("enabled") or not meta_supported(name):
            continue
        if _mgr.effective_expose(cfg) != "meta":
            continue
        server = name
        timeout = float(cfg.get("timeout") or _mgr.DEFAULT_CALL_TIMEOUT_S)
        ready = manager.tool_names_by_server().get(server)
        have = set(ready) if ready is not None else None

        def call(tool: str, arguments: dict, s=server, to=timeout):
            try:
                return manager.call(s, tool, arguments, to)
            except Exception as e:  # noqa: BLE001 — verbatim-but-short
                raise _short_err(e) from None

        media = have is not None and _CONTROL_TOOLS["pause"] in have
        control_actions = list(_CONTROL_BASE)
        if media:
            control_actions += [a for a in _MEDIA_ACTIONS
                                if _CONTROL_TOOLS[a] in (have or set())]
        admin_actions = [a for a in _ADMIN_BASE
                         if have is None or _ADMIN_TOOLS[a] in have]

        def add(tool_name: str, schema: dict, risk: str, run, label,
                raw_tools: list[str]):
            params = json.loads(json.dumps(schema))  # deep copy per build
            enum = params["properties"].get("action")
            if isinstance(enum, dict) and "enum" not in enum:
                enum["enum"] = (control_actions if tool_name == "ha_control"
                                else admin_actions)
            specs.append(ToolSpec(
                name=tool_name, display=tool_name,
                description=_DESCRIPTIONS[tool_name],
                parameters=params, source="mcp", risk=risk, run=run,
                label=label,
                permission_override=_uniform_permission(cfg, raw_tools),
                permission_default=str(cfg.get("default_permission") or ""),
                server=server))

        add("ha_state", _STATE_SCHEMA, "read",
            lambda a: _run_state(call, a),
            lambda a: ("checking the house"),
            [GLC])
        add("ha_control", _CONTROL_SCHEMA, "act",
            lambda a: _cap(_unwrap_text(
                (lambda m: call(m[0], m[1]))(_map_control(a, call))),
                RESULT_MAX_CHARS),
            _label_control, list(_CONTROL_TOOLS.values()))
        if have is None or _HISTORY_TOOL in have:
            add("ha_history", _HISTORY_SCHEMA, "read",
                lambda a: _run_history(call, a),
                lambda a: "checking Home Assistant history",
                [_HISTORY_TOOL, "search__search"])
        log_tools = [t for t in _LOG_TOOLS.values()
                     if have is None or t in have]
        if log_tools:
            add("ha_logs", _LOGS_SCHEMA, "read",
                lambda a: _run_logs(call, a),
                lambda a: "reading Home Assistant logs", log_tools)
        if admin_actions:
            add("ha_admin", _ADMIN_SCHEMA, "act",
                lambda a: _cap(_unwrap_text(
                    (lambda m: call(m[0], m[1]))(_map_admin(a))),
                    RESULT_MAX_CHARS),
                lambda a: f"home assistant: {a.get('action', '')}",
                [_ADMIN_TOOLS[x] for x in admin_actions])
    return specs
