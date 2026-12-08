"""propose_tool — the tool-forge proposal tool (docs/TOOL_FORGE.md TF2).

Costs ZERO always-on bytes: the spec is never in the tools array. The hub
turn builder keeps it in the turn's OFFERABLE set, and the find_tools
no-match hook (hub/tools/registry.py) offers it through the toolloop's
append-only `_offer_tools` hook — so a turn only pays for it after find_tools
already said "no tool does that". Not offered on timer-fired turns or turns
whose source is not a person (chain guard, like `timer`).

The executor ranks the need against EVERY tool visible to this turn (hub
groups, MCP packs, forge pack, this client's tools — the same meta the
turn builder passed) with the find_tools ranker semantics; a strong match
(>= the CB1 semantic floor + 0.1) sends no proposal at all and returns
{proposed: false, use_instead: [signatures]} offering those tools instead.
Otherwise it POSTs one proposal (persona + all current tool names) and
returns ONE plain line. It never waits for a build: approval, review and
deploy are the owner's, on the hub page's Forge tab.
"""
from __future__ import annotations

try:  # dual import (house script-mode style): `tools` may be the top-level
    from .registry import ToolSpec      # package (hub.server) or a bare path
except ImportError:                     # (server.py run as a script, where
    from registry import ToolSpec       # hub/ — not hub/tools — is on sys.path)
try:
    from .. import tool_gate as _tg     # same two worlds (registry.py does
except (ImportError, SystemError):      # this inside its functions)
    import tool_gate as _tg  # type: ignore[no-redef]

PROPOSE_TOOL_NAME = "propose_tool"
STRONG_MATCH_FLOOR = _tg.SEM_GATE_FLOOR + 0.1   # 0.70 (docs/TOOL_FORGE.md)
PROPOSE_SENT_MSG = ("Proposal sent. Forge is checking whether it can be "
                    "built; the owner will see options on the hub page's "
                    "Forge tab.")

DESCRIPTION = (
    "Propose a NEW tool to the owner (only after find_tools found nothing). "
    "The owner approves, reviews and deploys it; you keep working meanwhile.")

PROPOSE_SCHEMA = {
    "type": "object",
    "properties": {
        "need": {"type": "string",
                 "description": "one sentence: what you could not do"},
        "examples": {"type": "array", "items": {"type": "string"},
                     "description": "up to 3 things the owner would say"},
    },
    "required": ["need"],
}


def _strong_ranked(need: str, meta: dict) -> list[tuple[str, float]]:
    """(name, cosine) for tools whose DESCRIPTION embeds >= STRONG_MATCH_FLOOR
    against the need — semantic only (a lexical near-miss is not 'strong').
    No embedder ready -> no strong match -> the proposal goes through."""
    holder = getattr(_tg, "_embed_holder", None)
    if holder is None or not meta:
        return []
    try:
        qv = holder.embed_one(str(need)[:400])
        if not qv:
            return []
        names = sorted(meta)
        vecs = [holder.embed_one(
            str((meta[n] or {}).get("description") or "")[:400])
            for n in names]
        if not all(vecs):
            return []
        try:
            from ..embed import cosine_matrix
        except (ImportError, SystemError):
            from embed import cosine_matrix  # type: ignore[no-redef]
        sims = cosine_matrix(qv, vecs)
    except Exception:
        return []
    scored = [(n, float(s)) for n, s in zip(names, sims)]
    scored = [(n, s) for n, s in scored if s >= STRONG_MATCH_FLOOR]
    scored.sort(key=lambda ns: (-ns[1], ns[0]))
    return scored[:3]


def build_propose_spec(forge, persona_id: str, meta_ref: dict) -> ToolSpec:
    """The per-turn propose_tool spec. `meta_ref` is the turn builder's
    name -> {description, parameters} map (filled once the turn's tools are
    known); `forge` is the hub ForgeClient (configured — the caller checks)."""

    def run(args: dict, ctx: dict) -> dict:
        args = args or {}
        ctx = ctx or {}
        need = str(args.get("need") or "").strip()[:500]
        if not need:
            return {"proposed": False, "message": "need is required"}
        examples = [str(e).strip()[:300]
                    for e in (args.get("examples") or []) if str(e).strip()][:5]
        meta = meta_ref or {}
        strong = _strong_ranked(need, meta)
        if strong:
            out = {"proposed": False,
                   "use_instead": [_tg.signature(n, meta.get(n) or {})
                                   for n, _s in strong]}
            offerable = ctx.get("offerable_specs") or {}
            offer = [n for n, _s in strong if n in offerable]
            if offer:
                out["_offer_tools"] = offer
            return out
        res = forge.submit_proposal(need, examples, str(persona_id or ""),
                                    sorted(meta))
        if res.get("ok"):
            return {"proposed": True, "message": PROPOSE_SENT_MSG,
                    "proposal_id": res.get("id") or ""}
        return {"proposed": False,
                "message": str(res.get("error") or "forge unreachable")[:200]}

    return ToolSpec(
        name=PROPOSE_TOOL_NAME, display=PROPOSE_TOOL_NAME,
        description=DESCRIPTION, parameters=PROPOSE_SCHEMA,
        source="hub", risk="act", run=run, needs_ctx=True,
        permission_default="always",   # the proposal changes nothing; the
        # owner approves on the page (docs/TOOL_FORGE.md owner decision)
        label=lambda args: f"proposing a new tool for “{str((args or {}).get('need', ''))[:60]}”",
    )
