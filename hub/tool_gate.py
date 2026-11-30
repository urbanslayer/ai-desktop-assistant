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
# pack's tool NAMES (getFirewallRules contributes "rule", not "get")
_TOOL_TOKEN_STOP = frozenset({
    "get", "set", "list", "show", "view", "call", "run", "read", "write",
    "add", "new", "create", "del", "delete", "remove", "update", "edit",
    "fetch", "info", "details", "detail", "status", "all", "tool", "tools",
    "mcp", "server", "name", "names", "id", "ids", "the", "for", "and",
    "with", "from", "this", "that", "one", "two", "raw", "full", "simple",
    "start", "stop", "restart", "enable", "disable", "apply", "save",
})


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
               extra_vocab: list[str] | None) -> tuple[frozenset, frozenset]:
    """(tokens, phrases) that identify a message as being about `server`'s
    pack: the per-pack vocab (when known), the pack's own distinctively-named
    tools, and the hub's homelab host aliases (a message naming a known
    machine is plausibly about its admin pack — over-offering one pack is
    cheap, missing the one the owner means is not)."""
    base = PACK_TRIGGERS.get(str(server or "").lower(), frozenset())
    tokens: set[str] = set(base) | {str(server or "").lower()}
    phrases: set[str] = {p for p in base if " " in p}
    tokens -= phrases
    for name in tool_names or []:
        for tok in re.split(r"[^a-z0-9]+", str(name).lower()):
            if len(tok) >= 4 and tok not in _TOOL_TOKEN_STOP \
                    and not tok.isdigit():
                tokens.add(tok)
    for alias in extra_vocab or []:
        alias = str(alias or "").strip().lower()
        if alias:
            tokens.add(alias)
    return frozenset(tokens), frozenset(phrases)


@dataclasses.dataclass
class PackEntry:
    """One MCP pack as seen by the gate: its server name, effective gating,
    trigger vocab and the model-facing tool names it carries."""
    server: str
    gating: str
    tokens: frozenset
    phrases: frozenset
    names: tuple[str, ...] = ()      # model-facing tool names of this pack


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
                if hit and record:
                    hits[e.server] = (turn, now)
                if hit:
                    res.offered[e.server] = hit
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
        tokens, phrases = pack_vocab(server, names.get(server), extra_vocab)
        entries.append(PackEntry(server=server,
                                 gating=effective_gating(cfg),
                                 tokens=tokens, phrases=phrases,
                                 names=tuple(by_server[server])))
    return entries
