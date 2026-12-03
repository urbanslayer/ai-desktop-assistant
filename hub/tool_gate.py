"""MCP tool-pack gating (owner decision: "she should only get those tools
when my message is about them, but keep home assistant").

Measured live: every turn offered ~118 tool schemas (~18.6k tokens) because
every ready MCP server ships its whole pack every turn — 31 proxmox + 40
opnsense + 21 homeassistant schemas ride along even for "turn on the lamp".
This module decides, per chat turn, which MCP packs are OFFERED:

* a pack with `gating: always` (homeassistant, and every unknown/new server
  — the pre-gating behaviour) is always offered;
* a pack with `gating: relevant` (the default for the proxmox/opnsense/linux
  homelab packs) is offered only when the turn is about it: a keyword/intent
  match against the newest user message + the last 2 user messages, using a
  per-pack trigger vocab plus the pack's own tool-name tokens and the hub's
  known homelab host aliases. Deterministic and cheap — no extra LLM call;
* `gating: never` drops the pack entirely (independent of permission, which
  is about approvals, not offering).

Stickiness: once a pack matched, it stays offered for the next
`STICKY_TURNS` turns or `STICKY_TTL_S` seconds (whichever ends first), so a
follow-up like "and restart it" keeps the pack it is obviously about.

`record=True` marks a REAL turn: it advances the per-persona turn counter,
records a fresh relevance hit, and consumes the sticky window. Prewarm and
prompt-breakdown call with `record=False`: they read the sticky state a real
turn would see but persist nothing, so the prewarm payload stays the
ungated base set on a cold conversation (docs/API.md "Chat prewarm").
"""
from __future__ import annotations

import dataclasses
import re
import threading
import time

GATING_VALUES = ("always", "relevant", "never")
STICKY_TURNS = 4          # extra turns a matched pack stays offered for
STICKY_TTL_S = 600.0      # ...or 10 minutes, whichever ends first

# servers whose packs default to `relevant` (the homelab/server-admin packs
# this gating was built for). Everything else — homeassistant and any
# unknown/new server — keeps today's behaviour: `always`.
RELEVANT_DEFAULT_SERVERS = frozenset({"proxmox", "opnsense", "linux"})

# per-pack trigger vocab. Lowercase single words match message tokens;
# phrases (with a space) match the whitespace-collapsed message text.
PACK_TRIGGERS: dict[str, frozenset] = {
    "proxmox": frozenset({
        "proxmox", "pve", "pvetool", "qemu", "kvm", "lxc", "ct", "vm", "vmid",
        "node", "nodes", "backup", "backups", "vzdump", "snapshot",
        "snapshots", "storage", "datastore", "cluster", "restore", "iso",
        "cloudinit", "hypervisor",
    } | {  # multi-word
        "virtual machine", "virtual machines", "cloud init", "proxmox node",
        "backup job", "backup jobs", "disk image", "disk images",
    }),
    "opnsense": frozenset({
        "opnsense", "firewall", "firewalls", "router", "routers", "gateway",
        "gateways", "dhcp", "dns", "vlan", "vlans", "interface",
        "interfaces", "wan", "lan", "nat", "wireguard", "openvpn", "vpn",
        "pfblocker", "unbound", "squid", "carp", "internet", "upstream",
    } | {  # multi-word
        "port forward", "port forwards", "port forwarding", "port map",
        "port maps", "port mapping", "traffic shaper", "firewall rule",
        "firewall rules", "dhcp lease", "dhcp leases", "dns resolver",
        "virtual ip",
    }),
    "linux": frozenset({
        "linux", "homelab", "ssh", "systemd", "systemctl", "journal",
        "journalctl", "nginx", "cron", "crontab", "ansible", "nas", "nfs",
        "server", "servers", "disk", "disks", "mount", "raid", "zfs",
        "cpu", "memory", "uptime",
    }),
}

# tokens too generic to identify a pack on their own when they arrive via a
# pack's tool NAMES (getFirewallRules contributes "rule", not "get"). This is
# common-English/CLI vocabulary: "what time is it" must NOT pull in the
# proxmox pack just because it carries a get_node_time tool (live incident,
# round LAT2: reason keyword:time + 4 turns of stickiness -> 78 tools).
# Only PACK_TRIGGERS / server names / host aliases (the explicit vocab) may
# carry a generic word into a pack's triggers.
_TOOL_TOKEN_STOP = frozenset({
    "get", "set", "list", "show", "view", "call", "run", "read", "write",
    "add", "new", "create", "del", "delete", "remove", "update", "edit",
    "fetch", "info", "details", "detail", "status", "all", "tool", "tools",
    "mcp", "server", "name", "names", "id", "ids", "the", "for", "and",
    "with", "from", "this", "that", "one", "two", "raw", "full", "simple",
    "start", "stop", "restart", "enable", "disable", "apply", "save",
    # LAT2: generic nouns/verbs seen harvested off real MCP tool names
    "time", "date", "day", "days", "week", "hour", "check", "value",
    "state", "config", "logs", "log", "user", "users", "data", "file",
    "files", "job", "jobs", "task", "tasks", "target", "targets",
    "entry", "entries", "item", "items", "type", "types", "group",
    "groups", "page", "pages", "guest", "guests", "device", "devices",
    "current", "next", "last", "first", "network", "port", "ports",
    "poll", "find", "search", "test", "available", "settings",
})
# a tool-name token must be at least this distinctive to count at all
# (short tokens like 'time', 'node', 'jobs' are generic English; the words
# that genuinely identify a pack — proxmox terms, haproxy, vzdump — are
# longer and live in the explicit vocab or are distinctive enough here)
_MIN_TOOL_TOKEN_LEN = 5


def default_gating(server: str) -> str:
    """Gating for a server with no explicit `gating` setting."""
    return ("relevant" if str(server or "").strip().lower()
            in RELEVANT_DEFAULT_SERVERS else "always")


def effective_gating(cfg: dict) -> str:
    """The saved `gating` value when it is one of GATING_VALUES, else the
    per-server default (a blank or invalid stored value means default)."""
    g = str((cfg or {}).get("gating") or "").strip().lower()
    return (g if g in GATING_VALUES
            else default_gating(str((cfg or {}).get("name") or "")))


def tokenize(text: str) -> set[str]:
    """Lowercase word tokens; a trailing digit run is also stripped so
    'vm101' / 'ct8000' hit the 'vm' / 'ct' triggers."""
    toks = set(re.findall(r"[a-z0-9]+", str(text or "").lower()))
    out = set(toks)
    for t in toks:
        stem = re.sub(r"\d+$", "", t)
        if stem:
            out.add(stem)
    return out


def _phrase_hit(text: str, phrase: str) -> bool:
    flat = re.sub(r"\s+", " ", str(text or "").lower())
    return f" {phrase} " in f" {flat} "


def match_pack(texts: list[str], tokens: frozenset | set,
               phrases: frozenset | set) -> str:
    """Deterministic relevance match for one pack over the given texts.
    Returns the first hit ('keyword:<tok>' / 'phrase:<p>') in sorted order,
    or '' when nothing matches."""
    all_tokens: set[str] = set()
    flat_texts = []
    for t in texts or []:
        all_tokens |= tokenize(t)
        flat_texts.append(str(t or ""))
    hits = sorted(all_tokens & set(tokens))
    if hits:
        return f"keyword:{hits[0]}"
    for p in sorted(phrases):
        if any(_phrase_hit(t, p) for t in flat_texts):
            return f"phrase:{p}"
    return ""


def pack_vocab(server: str, tool_names: list[str] | None,
               extra_vocab: list[str] | None) -> tuple[frozenset, frozenset, frozenset]:
    """(tokens, phrases, strong_tokens) that identify a message as being
    about `server`'s pack: the per-pack vocab (when known), the pack's own
    distinctively-named tools, and the hub's homelab host aliases (a message
    naming a known machine is plausibly about its admin pack — over-offering
    one pack is cheap, missing the one the owner means is not).

    `strong_tokens` is the EXPLICIT half (pack vocab + server name + host
    aliases). Tool-name tokens are harvested on top of it (LAT2: only
    distinctive ones — length >= _MIN_TOOL_TOKEN_LEN and off the generic-
    English stoplist) and may offer a pack for the turn, but only a strong
    hit starts the sticky window — a token harvested off a tool name is too
    weak to keep 31 schemas alive for 4 more turns."""
    base = PACK_TRIGGERS.get(str(server or "").lower(), frozenset())
    tokens: set[str] = set(base) | {str(server or "").lower()}
    phrases: set[str] = {p for p in base if " " in p}
    tokens -= phrases
    strong: set[str] = set(tokens)
    for name in tool_names or []:
        for tok in re.split(r"[^a-z0-9]+", str(name).lower()):
            if len(tok) >= _MIN_TOOL_TOKEN_LEN and tok not in _TOOL_TOKEN_STOP \
                    and not tok.isdigit():
                tokens.add(tok)
    for alias in extra_vocab or []:
        alias = str(alias or "").strip().lower()
        if alias:
            tokens.add(alias)
            strong.add(alias)
    return frozenset(tokens), frozenset(phrases), frozenset(strong)


@dataclasses.dataclass
class PackEntry:
    """One gated tool group as seen by the gate: its key (an MCP server
    name or `hub:<group>`), effective gating, trigger vocab and the
    model-facing tool names it carries. `strong_tokens` (explicit vocab,
    not harvested off tool names) is what may start the sticky window."""
    server: str
    gating: str
    tokens: frozenset
    phrases: frozenset
    names: tuple[str, ...] = ()      # model-facing tool names of this pack
    strong_tokens: frozenset = frozenset()
    anchor: str = ""                 # CB1: prose for the semantic gate ('' = lexical only)


@dataclasses.dataclass
class GateResult:
    offered: dict[str, str] = dataclasses.field(default_factory=dict)
    gated_out: dict[str, str] = dataclasses.field(default_factory=dict)
    gated_names: frozenset = frozenset()   # model-facing names gated out

    @property
    def report(self) -> list[dict]:
        rows = []
        for pack, reason in self.offered.items():
            rows.append({"server": pack, "offered": True, "reason": reason})
        for pack, reason in self.gated_out.items():
            rows.append({"server": pack, "offered": False, "reason": reason})
        return rows


class PackGate:
    """Per-persona sticky bookkeeping + the per-turn decision. Thread-safe
    (prewarm threads and chat turns run concurrently)."""

    def __init__(self, sticky_turns: int = STICKY_TURNS,
                 sticky_ttl_s: float = STICKY_TTL_S,
                 time_fn=time.monotonic):
        self.sticky_turns = int(sticky_turns)
        self.sticky_ttl_s = float(sticky_ttl_s)
        self._time = time_fn
        self._lock = threading.Lock()
        self._state: dict[str, dict] = {}   # pid -> {turns, hits: pack->(turn, ts)}
        self._avec_cache: dict[int, list[float]] = {}  # CB1 anchor vectors

    def _query_vectors(self, texts: list[str]) -> list:
        """CB-int perf fix: embed each turn text ONCE per decide() — the
        caller computes these before the entry sweep and passes them to
        every _sem_score, so M anchors cost M embeds total, not N*M while
        the gate lock is held. CALLER MUST HOLD self._lock (decide does)."""
        holder = _embed_holder
        if holder is None:
            return []
        vecs = []
        for t in texts:
            qvec = holder.embed_one(str(t)[:400])
            if qvec:
                vecs.append(qvec)
        return vecs

    def _sem_score(self, qvecs: list, anchor: str) -> float:
        """Max cosine(query, anchor) over the turn's PRECOMPUTED query
        vectors (0.0 when the embedder is not ready). Anchor vectors are
        cached per anchor text. CALLER MUST HOLD self._lock (decide does) —
        this method takes it not, so it must never lock itself
        (non-reentrant lock)."""
        holder = _embed_holder
        if holder is None or not anchor or not qvecs:
            return 0.0
        key = hash(anchor)
        avec = self._avec_cache.get(key)
        if avec is None:
            avec = holder.embed_one(anchor[:900])
            if avec is None:
                return 0.0
            self._avec_cache[key] = avec
        try:  # dual import (house script-mode style)
            from .embed import cosine_matrix  # local import: numpy
        except (ImportError, SystemError):
            from embed import cosine_matrix  # type: ignore[no-redef]
        best = 0.0
        for qvec in qvecs:
            best = max(best, max(cosine_matrix(qvec, [avec])))
        return best

    def forget(self, pid: str) -> None:
        with self._lock:
            self._state.pop(pid, None)

    def _book(self, pid: str) -> dict:
        return self._state.setdefault(pid, {"turns": 0, "hits": {}})

    def note_found(self, pid: str, packs: list[str]) -> None:
        """CB1: a find_tools match counts as a keyword hit for stickiness
        (docs/CONTEXT_BUDGET.md CB1-3) — the pack stays offered through the
        normal sticky window after the discovery turn."""
        if not packs:
            return
        now = self._time()
        with self._lock:
            book = self._book(pid)
            for p in packs:
                book["hits"][p] = (book["turns"], now)

    def decide(self, pid: str, entries: list[PackEntry],
               texts: list[str] | None = None, *,
               record: bool = True) -> GateResult:
        """Which packs this turn offers. `texts` = newest user message first
        + the last 2 user messages (empty = no relevance evidence: the
        ungated base set, what the prewarm sends). `record` persists the
        turn (counter + relevance hits); prewarm/breakdown pass False."""
        texts = [str(t or "") for t in (texts or []) if str(t or "")]
        now = self._time()
        res = GateResult()
        with self._lock:
            # CB-int perf fix: embed every turn text EXACTLY ONCE per
            # decide() (the old code re-embedded all N texts inside every
            # anchor's scoring pass: N*M embeds under the gate lock).
            qvecs = (self._query_vectors(texts)
                     if texts and _embed_holder is not None else [])
            book = self._book(pid)
            if record:
                book["turns"] += 1
            turn = book["turns"]
            hits: dict = book["hits"]
            sem_cands: list[tuple[float, str]] = []   # CB1 semantic scoring
            for e in entries:
                if not e.names:
                    continue        # no ready tools: nothing to offer anyway
                if e.gating == "always":
                    res.offered[e.server] = "gating: always"
                    continue
                if e.gating == "never":
                    res.gated_out[e.server] = "gating: never"
                    continue
                hit = match_pack(texts, e.tokens, e.phrases)
                if hit:
                    # stickiness only from a REAL keyword hit (LAT2): the
                    # token must come from the explicit vocab, not from a
                    # word harvested off a tool name (reason `toolname:`)
                    tok = hit.split(":", 1)[1]
                    strong = (hit.startswith("phrase:")
                              or tok in e.strong_tokens
                              or not e.strong_tokens)
                    if strong and record:
                        hits[e.server] = (turn, now)
                    res.offered[e.server] = hit if strong else \
                        "toolname:" + tok
                    if strong:
                        continue
                    # a harvested-only hit offers for THIS turn only and
                    # does not read the sticky window (nothing sticky yet)
                    if not hits.get(e.server):
                        continue
                sticky = hits.get(e.server)
                if sticky is not None:
                    age_turns = turn - sticky[0]
                    age_s = now - sticky[1]
                    if 0 <= age_turns <= self.sticky_turns \
                            and age_s <= self.sticky_ttl_s:
                        res.offered[e.server] = (
                            f"sticky: matched {age_turns} turn(s) ago "
                            f"({self.sticky_turns - age_turns} left)")
                        continue
                    if age_turns > self.sticky_turns or age_s > self.sticky_ttl_s:
                        del hits[e.server]
                # CB1: the semantic floor — the message is phrased around the
                # anchor but clearly about this pack. This turn only, no
                # stickiness (a weaker signal than explicit vocab; prewarm
                # sends no texts, so it never sees semantic offers). Scored
                # here, decided after the sweep: only a STRICT unique winner
                # over the floor opens (a flat/degenerate embedder scores
                # every anchor equally and then opens nothing at all).
                if qvecs and e.anchor:
                    sem_cands.append((self._sem_score(qvecs, e.anchor),
                                      e.server))
                res.gated_out[e.server] = (
                    "gating: relevant — no homelab keyword in the last "
                    "3 user messages and not sticky")
        best = None
        for score, srv in sem_cands:
            if score >= SEM_GATE_FLOOR and (best is None or score > best[0]):
                best = (score, srv)
        if best is not None and not any(
                s == best[0] and sv != best[1] for s, sv in sem_cands):
            res.offered[best[1]] = f"semantic: {best[0]:.2f}"
            res.gated_out.pop(best[1], None)
        res.gated_names = frozenset(
            n for e in entries if e.server in res.gated_out for n in e.names)
        return res


# CB1 (docs/CONTEXT_BUDGET.md): the Home Assistant META pack splits. The
# body's eyes/hands (ha_state, ha_control) stay always-on; the rarely-used
# admin trio rides the same relevance gate as a homelab pack, as a virtual
# pack appended at the END when a turn is about it (logs, integrations,
# templates, add-ons, restarts). Explicit admin nouns only — never words
# harvested off tool names ('status' stays generic). find_tools reaches it
# and a match makes it sticky like any keyword hit.
HA_ADMIN_PACK = "hub:ha_admin"
HA_ADMIN_TOOLS = ("ha_history", "ha_logs", "ha_admin")
# CB-int review: EXPLICIT admin vocabulary only. Everyday words the old
# list carried ('history', 'error', 'config', 'health', 'log', 'when did',
# 'last time', 'startup', 'backend', 'warning') match casual chat
# ("what's the history of tea", "I got an error in my game") and pulled the
# trio in with four turns of stickiness — dropped. Multi-word forms carry
# the meaning instead ('entity history', 'error log(s)', 'system health',
# 'ha logs'), so the admin turns stay open.
_HA_ADMIN_TRIGGERS = frozenset({
    "logs", "integration", "integrations", "supervisor", "addon", "add-on",
    "template", "jinja", "reboot", "rebooting", "config_entries", "admin",
    "yaml",
}) | {  # multi-word
    "error log", "error logs", "system health", "home assistant logs",
    "check the logs", "read the logs",
    "restart home assistant", "ha logs", "entity history",
}


def pack_entries(servers: list[dict], specs: list,
                 tool_names_by_server: dict[str, list[str]] | None = None,
                 extra_vocab: list[str] | None = None) -> list[PackEntry]:
    """Group MCP ToolSpecs (which carry `.server`) into PackEntry rows, one
    per configured MCP server, in the configured-server order (stable: the
    same inputs always produce the same prefix — docs/API.md 'Prompt cache
    layout'). Servers with no ready specs are skipped."""
    by_server: dict[str, list[str]] = {}
    by_server_specs: dict[str, list] = {}
    for s in specs:
        srv = str(getattr(s, "server", "") or "")
        if srv:
            by_server.setdefault(srv, []).append(s.name)
            by_server_specs.setdefault(srv, []).append(s)
            # CB1 discovery index: gated-out pack tools stay findable; the
            # meta carries exactly what offerable_spec/openai_tools need.
            _pack_index[s.name] = {
                "description": str(getattr(s, "description", "") or ""),
                "parameters": getattr(s, "parameters", None)
                or {"type": "object", "properties": {}},
                "pack": srv, "source": "mcp"}
    names = tool_names_by_server or {}
    entries: list[PackEntry] = []
    seen: set[str] = set()
    for cfg in servers or []:
        server = str((cfg or {}).get("name") or "")
        if not server or server in seen or server not in by_server:
            continue
        seen.add(server)
        tokens, phrases, strong = pack_vocab(server, names.get(server),
                                             extra_vocab)
        srv_names = tuple(by_server[server])
        # CB1: split the HA meta pack — the admin trio rides the gate as
        # its own virtual pack right after the always-on core duo.
        admin = tuple(n for n in srv_names if n in HA_ADMIN_TOOLS)
        if server.lower() == "homeassistant" and admin:
            srv_names = tuple(n for n in srv_names if n not in admin)
        entries.append(PackEntry(server=server,
                                 gating=effective_gating(cfg),
                                 tokens=tokens, phrases=phrases,
                                 names=srv_names,
                                 strong_tokens=strong,
                                 anchor=_anchor_for_specs(
                                     [s for s in by_server_specs[server]
                                      if s.name in srv_names])))
        if admin:
            admin_specs = [s for s in by_server_specs[server]
                           if s.name in admin]
            for s in admin_specs:
                _pack_index[s.name]["pack"] = HA_ADMIN_PACK
            phrases = {p for p in _HA_ADMIN_TRIGGERS if " " in p}
            entries.append(PackEntry(
                server=HA_ADMIN_PACK, gating="relevant",
                tokens=frozenset(_HA_ADMIN_TRIGGERS - phrases), phrases=phrases,
                names=admin, strong_tokens=_HA_ADMIN_TRIGGERS,
                anchor=_anchor_for_specs(admin_specs)))
    return entries


# ── hub built-in tool groups (round LAT2) ─────────────────────────────────
# Measured live: the ALWAYS hub set alone is ~4.2k tokens of schemas; the
# niche groups (music/reading/animation/web) add thousands more on EVERY
# turn, even "what time is it". Same rule as the MCP packs: a persona gets
# the core every turn (clock, weather, memory, timers — the tools every
# turn may need), and a niche group only when the message (or the sticky
# window) is about it. Client tools are NEVER gated — say/emote/expression,
# desktop_*, read_aloud and the music handoffs are the persona's own body and
# are offered every turn (pre-acts and fired timers carry no trigger vocab);
# `hub_group_for`'s client-side fragments exist for breakdown attribution
# only. Unknown hub tools stay core, never silently gated out.

# offered every turn, in this exact order (deterministic prefix for the
# prompt cache, docs/API.md "Prompt cache layout")
HUB_CORE_TOOLS = (
    "get_time", "weather", "remember", "recall", "forget_fact",
    "timer", "list_timers", "cancel_timer", "find_tools",
)

# group key -> (client-facing order, model-facing names of the hub tools in
# it). `hub_group_for` extends this to client tools by name fragment.
HUB_TOOL_GROUPS: dict[str, tuple[str, ...]] = {
    "music": ("spotify_play", "spotify_control", "spotify_now_playing",
              "spotify_devices", "spotify_transfer", "spotify_like_current",
              "spotify_playlists", "tidal_search", "tidal_play"),
    "reading": ("reading_list",),
    "animation": ("create_animation", "generate_animation", "keep_animation",
                  "delete_animation", "list_animations", "adapt_animation"),
    "web": ("web_search", "fetch_page", "research"),
}
HUB_GROUP_ORDER = tuple(HUB_TOOL_GROUPS)

# group trigger vocab: what a message must contain for the group to be
# offered (over-offering one small group is cheap)
HUB_GROUP_TRIGGERS: dict[str, tuple[frozenset, frozenset]] = {
    "music": (frozenset({
        "play", "playing", "song", "songs", "music", "spotify", "tidal",
        "playlist", "playlists", "album", "albums", "artist", "artists",
        "track", "tracks", "pause", "resume", "skip", "volume", "radio",
        "listen", "band", "singer", "tune", "tunes", "loop", "soundtrack",
        # round MA1d: 'shuffle my anime playlist on the Show'
        "shuffle", "shuffled", "shuffling", "unshuffle", "repeat",
    }), frozenset({
        "put on", "turn up", "turn down", "some music", "next song",
        "keep playing", "my playlist", "my playlists", "more music",
        "anything else playing",
    })),
    "reading": (frozenset({
        "read", "reads", "reading", "book", "books", "chapter", "chapters",
        "novel", "novels", "story", "stories", "fiction", "bookmark",
        "bookmarks", "audiobook", "narrator",
    }), frozenset({
        "read to me", "read me", "keep reading", "where did we stop",
        "what am i reading", "continue reading", "resume reading",
    })),
    "animation": (frozenset({
        "dance", "dances", "dancing", "wave", "waves", "waving",
        "animation", "animations", "gesture", "gestures", "spin", "spins",
        "spinning", "spun", "twirl", "twirls", "twirling", "pirouette",
        "waltz", "turnaround", "cartwheel", "cartwheels", "somersault",
        "bow", "bows", "curtsy", "pose", "poses", "choreography", "move",
        "moves",
    }), frozenset({
        "strike a pose", "invent a move", "make up a dance", "new dance",
        "turn around",
    })),
    "web": (frozenset({
        "search", "searches", "google", "googleed", "web", "website",
        "websites", "internet", "news", "lookup", "research", "price",
        "prices", "wiki", "article", "articles", "blog", "github",
    }), frozenset({
        "look up", "look up the", "find out", "on the web", "search for",
        "google for", "latest news", "what happened",
    })),
}

# name fragments that route a CLIENT tool into a hub group (model-facing
# names look like `<kind>__<name>`, e.g. `show__tidal_play_local`)
_HUB_GROUP_FRAGMENTS = {
    "music": ("spotify", "tidal", "music", "playback"),
    "reading": ("read_aloud", "reading",),
    "animation": ("animation",),
    "web": (),
}


def hub_group_for(name: str) -> str:
    """The hub tool group a tool name belongs to ('' = always-offered
    core). Hub tool names match exactly; client tools match by name
    fragment FOR ATTRIBUTION ONLY (GET /api/prompt/breakdown's by_pack) —
    gating never classifies client tools, they are offered every turn.
    Anything unknown stays core (never silently gated out)."""
    name = str(name or "")
    if name in HUB_TOOL_GROUPS.get("web", ()):
        return "web"
    for group, names in HUB_TOOL_GROUPS.items():
        if name in names:
            return group
    low = name.lower()
    for group, frags in _HUB_GROUP_FRAGMENTS.items():
        if any(frag in low for frag in frags):
            return group
    return ""


def hub_group_entries(group_names: dict[str, list[str]]) -> list[PackEntry]:
    """PackEntry rows for the hub tool groups that currently have tools
    (gating: relevant — same semantics as the homelab packs, incl. the
    sticky window). `group_names` maps group key -> model-facing names.
    Every trigger is explicit vocab, so any hit may start stickiness."""
    entries: list[PackEntry] = []
    meta = _group_tool_meta()
    for group in HUB_GROUP_ORDER:
        names = [n for n in group_names.get(group) or [] if n]
        if not names:
            continue
        tokens, phrases = HUB_GROUP_TRIGGERS[group]
        for n in names:
            m = meta.get(n)
            if m:
                _pack_index[n] = {"description": m[0], "parameters": m[1],
                                  "pack": f"hub:{group}", "source": "hub"}
        entries.append(PackEntry(server=f"hub:{group}", gating="relevant",
                                 tokens=tokens, phrases=phrases,
                                 names=tuple(names),
                                 strong_tokens=tokens,
                                 anchor=HUB_GROUP_ANCHORS.get(group, "")))
    return entries


# ── CB1: semantic gate floor + the find_tools discovery index ─────────────
# The lexical vocab keeps the deterministic first pass (docs/API.md "Tool-pack
# gating"); a message phrased around it ("can you do a backflip", "shuffle my
# favorites") used to pay a wrong "no" and lose the group for the turn. When
# an embedder is loaded (hub/embed.py holder — same bge-small-en-v1.5 the
# memory round runs), a gated-out entry whose ANCHOR text is semantically
# about the message is offered for that turn only (no stickiness, like a
# tool-name hit; only explicit vocab starts the sticky window).
#
# SEM_GATE_FLOOR is calibrated on the real BAAI/bge-small-en-v1.5 (CPU, raw
# cosine, this file's anchors; pairs in docs/CONTEXT_BUDGET.md "CB1 notes"):
#   semantic-only relevant pairs:          0.621 .. 0.742
#   irrelevant pairs (incl. cross-anchor): 0.306 .. 0.587 max
#   regression phrases stay closed:        time 0.553 / weather 0.540 /
#                                          timer 0.501 / lamp 0.495 (max)
# 0.60 (the same floor round M2's recall uses) separates them; the one
# accepted over-offer is "what am i reading" also opening the small web
# group (0.710) — over-offering one small group is cheap.
SEM_GATE_FLOOR = 0.60

# per-group anchor prose (hand-written: never trigger words harvested off
# tool names — see _TOOL_TOKEN_STOP above); MCP packs anchor on their own
# tool descriptions, joined in pack_entries().
HUB_GROUP_ANCHORS = {
    "music": "Play music on Spotify or TIDAL: start a song, artist, album "
             "or playlist, pause, resume or skip, shuffle or repeat, "
             "change the volume, move "
             "playback to another speaker, list playlists, like the current "
             "track.",
    "reading": "Read-aloud books on the desktop narrator: which book the "
               "owner is reading, its chapter and progress, where they "
               "stopped, continue or stop reading aloud.",
    "animation": "Invent or generate a new full-body move or dance for the "
                 "3D avatar: spin, twirl, wave, bow, curtsy, pose; preview "
                 "it, keep or delete it.",
    "web": "Search the web and read web pages: look up news, prices, "
           "facts, open a link and read its text; research an open "
           "question over several searches and report a summary.",
}

# discovery index for find_tools (docs/CONTEXT_BUDGET.md CB1): gated-out hub
# group and MCP pack tools -> {"description", "parameters", "pack",
# "source"}. Refreshed every turn by pack_entries()/hub_group_entries();
# CLIENT tools are never indexed (find_tools searches hub groups + packs
# only — another device's camera is not something this turn can start).
_pack_index: dict[str, dict] = {}

# the memory round's embedder holder (hub/embed.py); None = embeddings off
# and the gate keeps its deterministic vocab behaviour alone.
_embed_holder = None


def set_embedder(holder) -> None:
    """Bind the hub app's EmbedderHolder for semantic gating + find_tools
    ranking (tests inject a fake; None disables both)."""
    global _embed_holder
    _embed_holder = holder


# the hub app's PackGate (bound in create_app) so the find_tools executor
# can record a discovery hit as a sticky keyword hit (CB1-3).
_gate = None


def set_gate(gate) -> None:
    global _gate
    _gate = gate


def record_found(pid: str, names: list[str]) -> None:
    """Map found tool names to their packs and record the sticky hit."""
    if _gate is None or not str(pid or ""):
        return
    packs: list[str] = []
    for n in names:
        p = (_pack_index.get(str(n)) or {}).get("pack")
        if p and p not in packs:
            packs.append(str(p))
    _gate.note_found(pid, packs)


def search_index() -> dict[str, dict]:
    """Snapshot of the discovery index (name -> meta)."""
    return dict(_pack_index)


def _group_tool_meta() -> dict[str, tuple[str, dict]]:
    """name -> (description, parameters) for the gated hub-group tools,
    read off the tool modules themselves (the same strings the specs carry,
    so a find_tools-added spec is byte-identical to a normally-offered one).
    Lazy import: registry imports this module at top level."""
    try:
        from .tools import (animation_tools, reading_tools, spotify_tools,
                            tidal_tools, web, registry)
    except (ImportError, SystemError):  # standalone: hub/ is on sys.path
        from tools import (animation_tools, reading_tools, spotify_tools,
                           tidal_tools, web, registry)  # type: ignore
    try:
        from . import subloop
    except (ImportError, SystemError):  # standalone: hub/ is on sys.path
        import subloop  # type: ignore[no-redef]
    _rs = subloop.research_spec("", False)
    meta: dict[str, tuple[str, dict]] = {
        "web_search": (registry.HUB_TOOL_DESCRIPTIONS["web_search"],
                       registry.WEB_SEARCH_BUDGET_SCHEMA),
        "fetch_page": (registry.HUB_TOOL_DESCRIPTIONS["fetch_page"],
                       web.FETCH_PAGE_SCHEMA),
        # CB2 research(task): read the strings off the spec factory itself,
        # so the find_tools shim is byte-identical to a normally-offered
        # spec (availability depends on searxng there; meta does not).
        "research": (_rs.description, _rs.parameters),
        "reading_list": (reading_tools.DESCRIPTION,
                         reading_tools.PARAMETERS),
    }
    for name, _risk, params, _label in spotify_tools.SPECS:
        meta[name] = (spotify_tools.DESCRIPTIONS[name], params)
    for name, _risk, params, _label in tidal_tools.SPECS:
        meta[name] = (tidal_tools.DESCRIPTIONS[name], params)
    meta.update(animation_tools.animation_meta())
    return meta


def _anchor_for_specs(specs: list) -> str:
    """MCP pack anchor text: the pack's own tool descriptions (server-owned
    prose, not harvested tool names), capped to keep one embed cheap."""
    parts = [str(getattr(s, "description", "") or "")[:200] for s in specs]
    return " ".join(p for p in parts if p)[:900]


def signature(name: str, meta: dict) -> str:
    """One compact TypeScript-style signature line for find_tools:
    `spotify_play(query: string, kind?: "track"|"album") — short intent`."""
    params = (meta or {}).get("parameters") or {}
    props = params.get("properties") or {}
    required = list(params.get("required") or [])
    order = [k for k in required if k in props] + \
            [k for k in props if k not in required]
    parts = []
    for k in order[:6]:
        p = props[k] or {}
        if p.get("enum"):
            t = "|".join('"%s"' % v for v in p["enum"][:6])
        else:
            t = str(p.get("type") or "any")
        parts.append(f"{k}{'?' if k not in required else ''}: {t}")
    desc = str((meta or {}).get("description") or "").strip()
    first = desc.split(". ")[0].split("\n")[0]
    if len(first) > 64:
        first = first[:61].rstrip() + "..."
    return f"{name}({', '.join(parts)}) — {first}" if first \
        else f"{name}({', '.join(parts)})"


def rank_for_query(query: str, names: list[str]) -> list[str]:
    """Rank discovery candidates for a find_tools query: semantic cosine
    (query vs each tool's own description) when the embedder is ready,
    lexical token overlap otherwise; a hybrid max() keeps both working."""
    if not names:
        return []
    qtok = tokenize(query)
    def lex(n: str) -> int:
        meta = _pack_index.get(n) or {}
        return len(qtok & (tokenize(n.replace("_", " "))
                           | tokenize(str(meta.get("description") or ""))))
    vecs = None
    holder = _embed_holder
    if holder is not None:
        qv = holder.embed_one(str(query)[:400])
        if qv:
            vecs = {n: holder.embed_one(
                str((_pack_index.get(n) or {}).get("description") or "")[:400])
                for n in names}
            if any(v is None for v in vecs.values()):
                vecs = None
            else:
                try:  # dual import (house script-mode style)
                    from .embed import cosine_matrix  # local: needs numpy
                except (ImportError, SystemError):
                    from embed import cosine_matrix  # type: ignore[no-redef]
                sims = cosine_matrix(qv, [vecs[n] for n in names])
                return [n for _, n in sorted(zip([-s for s in sims], names))]
    scored = sorted(names, key=lambda n: (-lex(n), n))
    return [n for n in scored if lex(n) > 0] or sorted(names)


def offerable_spec(name: str):
    """A minimal spec stand-in (name/description/parameters/available) for
    the toolloop's find_tools hook: openai_tools() reads exactly these
    fields, and description/parameters come from the live module constants,
    so the emitted JSON matches what a normally-offered spec would produce."""
    meta = _pack_index.get(name)
    if not meta:
        return None
    import types
    return types.SimpleNamespace(
        name=name, display=name,
        description=meta.get("description") or "",
        parameters=meta.get("parameters") or {"type": "object",
                                              "properties": {}},
        source=meta.get("source") or "hub", risk="read",
        available=True)
