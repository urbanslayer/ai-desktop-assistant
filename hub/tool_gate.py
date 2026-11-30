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

    def forget(self, pid: str) -> None:
        with self._lock:
            self._state.pop(pid, None)

    def _book(self, pid: str) -> dict:
        return self._state.setdefault(pid, {"turns": 0, "hits": {}})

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
            book = self._book(pid)
            if record:
                book["turns"] += 1
            turn = book["turns"]
            hits: dict = book["hits"]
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
                res.gated_out[e.server] = (
                    "gating: relevant — no homelab keyword in the last "
                    "3 user messages and not sticky")
        res.gated_names = frozenset(
            n for e in entries if e.server in res.gated_out for n in e.names)
        return res


def pack_entries(servers: list[dict], specs: list,
                 tool_names_by_server: dict[str, list[str]] | None = None,
                 extra_vocab: list[str] | None = None) -> list[PackEntry]:
    """Group MCP ToolSpecs (which carry `.server`) into PackEntry rows, one
    per configured MCP server, in the configured-server order (stable: the
    same inputs always produce the same prefix — docs/API.md 'Prompt cache
    layout'). Servers with no ready specs are skipped."""
    by_server: dict[str, list[str]] = {}
    for s in specs:
        srv = str(getattr(s, "server", "") or "")
        if srv:
            by_server.setdefault(srv, []).append(s.name)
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
        entries.append(PackEntry(server=server,
                                 gating=effective_gating(cfg),
                                 tokens=tokens, phrases=phrases,
                                 names=tuple(by_server[server]),
                                 strong_tokens=strong))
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
    "timer", "list_timers", "cancel_timer",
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
    "web": ("web_search", "fetch_page"),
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
    for group in HUB_GROUP_ORDER:
        names = [n for n in group_names.get(group) or [] if n]
        if not names:
            continue
        tokens, phrases = HUB_GROUP_TRIGGERS[group]
        entries.append(PackEntry(server=f"hub:{group}", gating="relevant",
                                 tokens=tokens, phrases=phrases,
                                 names=tuple(names),
                                 strong_tokens=tokens))
    return entries
