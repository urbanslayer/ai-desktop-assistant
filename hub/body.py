"""Body actions: the embodiment contract (docs/BODY.md).

When an embodied client (the desktop avatar) is online it registers a
`body.actions` list; the **body set** is the union over the online clients.
A persona with `embodied` true then gets a short prompt block naming those
actions; the model may pepper its reply with `[wave]`, `[action:think]` or
roleplay asterisks like `*waves*`. This module turns such a reply into
clean text + a structured `actions` list (docs/API.md *Body actions*).

Rules (docs/BODY.md §3, applied AFTER emotion-tag stripping):

* `[name]` / `[action:name]` whose normalised name is in the body set →
  stripped, recorded as an action with an `at` fraction (the character
  offset where it appeared, divided by the cleaned reply's length).
* `*waves*`-style asterisks map through a small verb table and go too.
  A clause-start stage direction whose FIRST word maps to a playable
  gesture (`*fidgets, tucking a braid behind her ear*` -> `fidget`,
  `*glances up through her bangs*` -> `look_around`) is the role-play form
  of that gesture too: stripped and recorded (docs/VOICE.md "Stage
  directions").
  A clause-start asterisk span naming a custom move (`*does the simple
  hop*` for `simple_hop`) is the role-play form of that move: stripped and
  recorded as the custom action too (docs/SELF_ANIMATION.md role-play
  guard), so the stage direction is never spoken.
* An action request for a name NOT in the body set (explicit `[action:x]`
  or a known gesture name like `fidget`) is also stripped and reported in
  `ignored_actions` — the spoken text stays clean. So is an asterisk verb
  whose action cannot play.
* Any other bracket tag (a mid-text emotion tag, a markdown link,
  `[note to self]`, …) is left untouched.
* At most MAX_ACTIONS per reply (extras dropped); consecutive duplicates
  merge. `appearance` (persona text ≤ 1000 chars) rides the prompt even
  with no body so she can describe herself in text-only chats.
"""
import logging
import re

log = logging.getLogger("riko.hub.body")

# The desktop's built-in gesture vocabulary (docs/BODY.md §1). Names outside
# the current body set that match this table are *action requests* (stripped
# and logged as ignored), unlike an arbitrary bracket tag, which stays put.
GESTURE_VOCAB = ["wave", "think", "nod", "shake_head", "look_around",
                 "stretch", "fidget", "hair_touch", "laugh", "pout",
                 "listen"]

# Roleplay asterisk verbs -> canonical action (docs/BODY.md §3). Base, -s and
# -ing forms all map; keys are compared against normalised inner text.
ACTION_VERBS = {
    "wave": "wave", "waves": "wave", "waving": "wave",
    "nod": "nod", "nods": "nod", "nodding": "nod",
    "shake head": "shake_head", "shakes head": "shake_head",
    "shaking head": "shake_head", "shook head": "shake_head",
    "look around": "look_around", "looks around": "look_around",
    "looking around": "look_around",
    "stretch": "stretch", "stretches": "stretch", "stretching": "stretch",
    "laugh": "laugh", "laughs": "laugh", "laughing": "laugh",
    "pout": "pout", "pouts": "pout", "pouting": "pout",
    "touch hair": "hair_touch", "touches hair": "hair_touch",
    "touching hair": "hair_touch", "think": "think", "thinks": "think",
    "thinking": "think",
    # stage-direction aliases (docs/VOICE.md "Stage directions"): narration
    # verbs that name a built-in gesture. The first-word rule (parse_actions)
    # also maps `*glances up through her bangs*` -> look_around at clause
    # start, so a roleplay direction ACTS as well as staying out of speech.
    "fidget": "fidget", "fidgets": "fidget", "fidgeting": "fidget",
    "listen": "listen", "listens": "listen", "listening": "listen",
    "look": "look_around", "looks": "look_around", "looking": "look_around",
    "glance": "look_around", "glances": "look_around",
    "glancing": "look_around", "peek": "look_around", "peeks": "look_around",
    "peeking": "look_around",
}

MAX_ACTIONS = 3
MAX_APPEARANCE_CHARS = 1000

# The prompt block (docs/BODY.md §2), ~115 tokens with a full action list.
PROMPT_TEMPLATE = (
    "You have a 3D body: you stand on the user's desktop and they can see "
    "you. Your body moves ONLY through action tags: write tags like [wave], "
    "[think], [nod] anywhere in your reply; prose like *waves* moves "
    "nothing. Available actions: {names}. When the user asks you to do one, "
    "you MUST include its tag or you stay frozen, e.g. \"wave at me\" -> "
    "\"[wave] Hey senpai!\" (you may say a few words about it). Otherwise "
    "use them sparingly and naturally, like a person gesturing while "
    "talking; usually zero or one per reply. Never search the web for a GIF "
    "or picture of a gesture to 'show' one: the tag IS the gesture. "
    "Stage directions go in *asterisks*, never spoken; put what you want "
    "heard in plain words."
)


def normalize_action_name(raw) -> str:
    """`Shake-Head` / `shake head` / `shake_head` -> `shake_head` ('' when empty)."""
    return re.sub(r"[\s\-]+", "_", str(raw or "").strip().lower()).strip("_")


def body_prompt(actions: list[str],
                custom_actions: list[str] | None = None,
                draft_actions: list[str] | None = None) -> str:
    """The embodiment prompt block naming the current body set (plus the
    persona's custom animations, docs/SELF_ANIMATION.md).

    KEPT moves are listed as her repertoire; DRAFT moves (created but not
    kept yet) go in a separate line that forbids spontaneous use — a draft
    is playable on request only, so the draft/keep consent flow survives
    (docs/SELF_ANIMATION.md)."""
    out = PROMPT_TEMPLATE.format(names=", ".join(actions))
    names = [n for n in (custom_actions or []) if n]
    if names:
        out += ("\nYour custom moves (animations you made): "
                + ", ".join(names)
                + " — play one with the tag [act:<name>], exactly that "
                "spelling. Built-in moves keep their normal [tag].")
    drafts = [n for n in (draft_actions or []) if n]
    if drafts:
        out += ("\nDrafts you made, not kept yet: " + ", ".join(drafts)
                + " — they are NOT part of your repertoire; play one with "
                "[act:<name>] only when the owner asks for it by name.")
    return out


# ── asked-for requests (docs/BODY.md §3 fallback) ────────────────────────────
#
# Whether the model emits action tags is stochastic (worse at high
# temperature), so "wave at me!" can answer in prose with actions []. The hub
# therefore keeps a *conservative* request matcher over the same verb table:
# when the USER explicitly asks her body for an action of the current body
# set and the reply didn't carry the tag, the server adds it anyway
# (apply_asked) and hints the model (request_hint). The matcher only fires on
# imperative/request forms addressed to her — never on mentions like "I waved
# at my friend", "what do you think?", "wave function" or "don't wave".
_ASK = r"(?:(?:can|could|will|would|shall)\s+you\s+|please\s+|pls\s+)?"
_BOUND = r"(?:^|[.!?:;,]\s+|\n)"          # start of utterance / new clause
_TRAIL = r"(?![\w-])"                     # no suffix: waved, waves, nodding

# Bare verb must END the sentence (`wave!`, `can you wave?`) or take an
# explicit complement — a following word ("wave function") is not a request.
_END = r"(?=[.!?:,;]|\s*$)"

_REQUEST_PATTERNS: dict[str, list[str]] = {
    "wave": [
        _BOUND + _ASK + r"wave" + _TRAIL + r"(?:\s+(?:at|to|toward|towards)\s+me"
        r"|\s+(?:hello|hi|bye|goodbye|back|twice|now|for\s+me|your\s+hand)"
        r"|" + _END + r")",
        r"\bgive\s+(?:me|us)\s+a\s+wave\b", r"\bdo\s+(?:a|another)\s+wave\b",
    ],
    "nod": [
        _BOUND + _ASK + r"nod" + _TRAIL + r"(?:\s+(?:for\s+me|yes|twice|now"
        r"|your\s+head)|" + _END + r")",
    ],
    "shake_head": [
        _BOUND + _ASK + r"shake\s+(?:your|ur)\s+head" + _TRAIL,
    ],
    # `think` only in an explicit pose/demo request — never "what do you
    # think?" / "I think so".
    "think": [
        _BOUND + r"show\s+(?:me\s+)?(?:how\s+you|your)\s+think(?:ing)?\b",
        _BOUND + _ASK + r"strike\s+a\s+thinking\s+pose" + _TRAIL,
        r"\bthinking\s+pose\b",
    ],
    "stretch": [
        _BOUND + _ASK + r"stretch" + _TRAIL + r"(?!\s+marks)"
        + r"(?:\s+(?:for\s+me|a\s+bit|now)|" + _END + r")",
        r"\bdo\s+a\s+stretch\b",
    ],
    "look_around": [
        _BOUND + _ASK + r"look\s+around" + _TRAIL,
        r"\b(?:take\s+a\s+look|have\s+a\s+look)\s+around\b",
    ],
    "laugh": [
        _BOUND + _ASK + r"laugh" + _TRAIL + r"(?:\s+(?:for\s+me|a\s+bit|now)"
        + r"|" + _END + r")",
    ],
    "pout": [
        _BOUND + _ASK + r"pout" + _TRAIL + r"(?:\s+(?:for\s+me|a\s+bit|now)"
        + r"|" + _END + r")",
    ],
    "hair_touch": [
        _BOUND + _ASK + r"touch\s+(?:your|ur)\s+hair" + _TRAIL,
        _BOUND + _ASK + r"fix\s+(?:your|ur)\s+hair" + _TRAIL,
    ],
    "fidget": [
        _BOUND + _ASK + r"fidget" + _TRAIL + r"(?:\s+(?:for\s+me|a\s+bit|now)"
        + r"|" + _END + r")",
    ],
}

_REQUEST_RES: dict[str, re.Pattern] = {
    name: re.compile("|".join(pats), re.IGNORECASE)
    for name, pats in _REQUEST_PATTERNS.items()
}


def detect_action_request(text: str, body_actions: list[str] | None = None) -> str | None:
    """Canonical action the user explicitly asked her body to do, else None.

    Conservative: only imperative/request forms addressed to her count (see
    _REQUEST_PATTERNS). When `body_actions` is given the request must be in
    that body set (a request for a gesture nobody can play is not a request).
    With several requests, the first verb in GESTURE_VOCAB order wins.
    """
    raw = str(text or "")
    allowed = ({normalize_action_name(a) for a in body_actions}
               if body_actions is not None else None)
    for name in GESTURE_VOCAB:
        pat = _REQUEST_RES.get(name)
        if pat is None or (allowed is not None and name not in allowed):
            continue
        if pat.search(raw):
            return name
    return None


def request_hint(action: str) -> str:
    """One-line prompt nudge appended when the user just asked for `action`."""
    return (f"The user just asked you to {action}: include [{action}] in "
            "your reply.")


# ── asked-for requests for CUSTOM moves (docs/SELF_ANIMATION.md) ────────────
#
# Same conservative grammar as the built-ins above, but keyed on the
# animation NAME instead of a fixed verb table: 'can you try a little hop
# for me' -> `simple_hop`, 'do your victory leap' -> `victory_leap`. A name
# matches when the words appear as a phrase, or its head word (the last
# token — the action noun: hop, leap, curtsy) appears in a request form;
# other tokens alone ('can you try something simple') are too weak to fire.
# Verb forms of the head word (hops/hopping/hopped) count; a mention in the
# past tense at a clause start ('I hopped on a train') does not, because the
# clause must open with a request marker.
_C_FILLER = (r"(?:(?:a|an|the|your|ur|that|this|one|another|more|little|"
             r"small|tiny|quick|cute|new|just|really|bit|kind|of)\s+){0,4}")
_C_VERB = (r"(?:do|does|perform|try|repeat|play|demo|demonstrate"
           r"|show\s+(?:me|us)|give\s+(?:me|us))\s+")
_C_TAIL = r"(?:[,.]?\s+(?:for\s+(?:me|us)|please|pls|now|again)\b)+"


def _head_formRegex(word: str) -> str:
    """`hop` -> `hop(?:s|ed|ing|ped|ping)?` (simple verb forms, nothing wild)."""
    return re.escape(word) + r"(?:s|ed|ing|ped|ping)?"


def _custom_request_regex(name: str) -> re.Pattern | None:
    toks = [t for t in normalize_action_name(name).split("_") if t]
    if not toks or any(not re.fullmatch(r"[a-z0-9]+", t) for t in toks):
        return None
    head = _head_formRegex(toks[-1])
    phrase = r"\s+".join(map(re.escape, toks)) if len(toks) > 1 else head
    p = f"(?:{phrase}|{head})(?![\\w-])"
    pre = _BOUND + _C_FILLER + rf"(?:{_C_VERB}{_C_FILLER})?"
    pats = [
        # 'can you (do|try|show me) a little <move>'
        _BOUND + r"(?:(?:can|could|will|would|shall)\s+you\s+|please\s+|pls\s+)"
        + _C_FILLER + rf"(?:{_C_VERB}{_C_FILLER})?" + p,
        # imperative: 'do a <move>', 'show me your <move>', 'try <move>'
        _BOUND + _C_VERB + _C_FILLER + p,
        # request at the tail: 'a little <move> for me, please', '<move> again'
        pre + p + _C_TAIL,
    ]
    return re.compile("|".join(pats), re.IGNORECASE)


def detect_custom_request(text: str,
                          custom_names: list[str] | None) -> str | None:
    """Custom animation name the user explicitly asked her to play, else None.

    `custom_names` must be in PLAYBACK PRIORITY order (kept first, then
    drafts, newest first — the order `Store.list_animations` returns): the
    first name in that order whose conservative request pattern matches
    wins, so a kept move beats a same-headed draft.
    """
    raw = str(text or "")
    for name in custom_names or []:
        pat = _custom_request_regex(name)
        if pat is not None and pat.search(raw):
            return normalize_action_name(name)
    return None


def custom_request_hint(name: str) -> str:
    """One-line prompt nudge when the user just asked for custom move `name`."""
    return (f"The user just asked you to play your custom move {name}: "
            f"include [act:{name}] in your reply.")


def apply_asked(user_text: str, actions: list[dict],
                body_actions: list[str],
                custom_actions: list[str] | None = None) -> list[dict]:
    """The asked-for fallback (docs/BODY.md §3, docs/SELF_ANIMATION.md).

    `user_text` is the final user message, `actions` the parsed reply list.
    If the user explicitly asked for an action of the body set, or for one
    of the persona's custom moves (`custom_actions`, playback-priority
    order — KEPT and DRAFT names both count, a draft is playable on
    request):
    * the model's own matching tag gets `asked: true` (clients force-play it,
      bypassing cooldowns — docs/BODY.md §5);
    * a reply that lacks it gains `{"name": ..., "at": 0.0, "asked": true}`
      at the front (start of the reply), within the MAX_ACTIONS cap; the
      custom-move entry also carries {"type": "gesture", "custom": true}.
    The flag is additive: other action objects keep their shape, and turns
    with no recognized request are returned untouched. A built-in request
    wins when both a built-in and a custom move match.
    """
    name = detect_action_request(user_text, body_actions)
    custom = False
    if not name:
        name = detect_custom_request(user_text, custom_actions)
        custom = bool(name)
    if not name:
        return actions
    for a in actions:
        if a.get("name") == name:
            a["asked"] = True
            return actions
    if len(actions) >= MAX_ACTIONS:
        return actions
    entry = {"name": name, "at": 0.0, "asked": True}
    if custom:
        entry["type"] = "gesture"
        entry["custom"] = True
    return [entry] + actions


def appearance_prompt(appearance: str) -> str:
    return "Your appearance: " + str(appearance or "").strip()


# Bracket tags: `[wave]`, `[action:wave]`, `[shake head]`. `[a](b)` (a
# markdown link) is detected at match time and skipped. Asterisk spans:
# one or two stars, a short phrase, no newlines inside. The 80-char cap
# covers a full stage direction like `*does the simple hop — little crouch,
# spring off the ground, soft landing*` (the live 2026-11 owner report).
_BRACKET = re.compile(r"\[\s*([^\[\]\n]{1,40}?)\s*\]")
_ASTERISK = re.compile(r"\*{1,2}([^*\n]{1,80}?)\*{1,2}")

# Words stripped from the start of an asterisk span before matching a custom
# move name: narration verbs and their articles/adjectives ('does the
# little...'). Only used for the head-word rule, never for the full phrase.
_STAR_LEADIN = {"do", "does", "doing", "performed", "performs", "executes",
                "plays", "playing", "shows", "showing", "demos", "a", "an",
                "the", "her", "his", "its", "my", "our", "their", "little",
                "small", "tiny", "quick", "cute", "new", "signature", "own",
                "very", "just"}
_CLAUSE_START = re.compile(r"(?:^|[.!?:;,\n])\s*$")


def _custom_star_hit(inner: str, custom_ordered: list[str]) -> str | None:
    """Custom move named inside an asterisk stage direction, else None.

    Conservative (docs/SELF_ANIMATION.md): the full name phrase may appear
    anywhere in the span, but a bare head word ('hops') only counts as the
    FIRST word of the span after narration lead-ins are stripped — so
    `*does the simple hop*` and `*hops*` match `simple_hop`, while
    `*the cat sat on my hop pillow*` does not. Clause-start is enforced by
    the caller. `custom_ordered` is playback-priority order (kept first,
    newest first) with full-phrase matching checked before the bare head
    word, so `victory_leap` claims `*does the victory leap*`.
    """
    words = [w for w in re.split(r"[\s_\-\u2014\u2013.!?]+",
                                 str(inner or "").strip().lower()) if w]
    if not words:
        return None
    stripped = words
    while stripped and stripped[0] in _STAR_LEADIN:
        stripped = stripped[1:]
    for name in custom_ordered:
        toks = [t for t in normalize_action_name(name).split("_") if t]
        if not toks:
            continue
        if len(toks) > 1:
            hit = any(words[i:i + len(toks)] == toks
                      for i in range(len(words) - len(toks) + 1))
            if hit:
                return name
        head = _head_formRegex(toks[-1])
        if stripped and re.fullmatch(head, stripped[0]):
            return name
    return None


def _classify_bracket(inner: str, body_set: set[str],
                      custom_set: frozenset[str] = frozenset(),
                      ) -> tuple[str, bool, bool] | None:
    """(canonical_name, playable, custom) for a bracket tag body, None to keep.

    playable=True means the name is in the body set (or, for custom moves,
    among the persona's KEPT animations for the current model): strip +
    record. An explicit `[action:x]`/`[act:x]` or a bare tag naming a KNOWN
    gesture that the online clients cannot do is a request that cannot play:
    strip + ignore. Any other word (`[sad]`, `[note]`) is not an action
    request and stays in the text — that is how a mid-text emotion tag
    survives.
    """
    text = inner.strip()
    m = re.match(r"^act\s*[:\-]\s*(.+)$", text, re.IGNORECASE)
    if m:  # explicit `[act:name]`: always a custom-animation request
        name = normalize_action_name(m.group(1))
        if not name:
            return None
        return name, name in custom_set, True
    m = re.match(r"^action\s*[:\-]\s*(.+)$", text, re.IGNORECASE)
    if m:  # explicit `[action:name]`: always an action request
        name = normalize_action_name(m.group(1))
        if not name:
            return None
        canon = ACTION_VERBS.get(" ".join(name.split("_")), name)
        if canon in body_set:
            return canon, True, False
        if canon in custom_set:
            return canon, True, True
        return canon, False, False
    name = normalize_action_name(text)
    if not name:
        return None
    if name in body_set:
        return name, True, False
    if name in custom_set:
        return name, True, True
    if name in GESTURE_VOCAB:
        return name, False, False
    return None


def parse_actions(text: str, body_actions: list[str],
                  custom_actions: list[str] | set[str] | None = None,
                  ) -> tuple[str, list[dict], list[str]]:
    """Split action tags out of an emotion-stripped reply.

    Returns (clean_text, actions, ignored). Each action is
    {"name": str, "at": float} with `at` the 0..1 fraction of the CLEANED
    reply's length where the tag sat; custom animation actions additionally
    carry {"type": "gesture", "custom": true} (docs/SELF_ANIMATION.md).
    `custom_actions` are the persona's PLAYABLE animation names for the
    model the client is wearing, in playback-priority order (kept first,
    then drafts, newest first): kept moves are her repertoire, drafts are
    resolvable so an asked-for draft can play, but the prompt only offers
    kept ones spontaneously. Unknown bracket tags that are not action
    requests stay untouched; action requests for names outside the body set
    are stripped into `ignored`.
    """
    body_set = {normalize_action_name(a) for a in body_actions or []}
    custom_ordered: list[str] = []
    for c in (custom_actions or []):
        n = normalize_action_name(c)
        if n and n not in custom_ordered:
            custom_ordered.append(n)
    custom_set = frozenset(custom_ordered)
    raw = text or ""
    kept: list[str] = []   # kept chars, in order
    ignored: list[str] = []

    # (start, end, name|None, custom) — name None == strip + ignore
    pieces: list[tuple[int, int, str | None, bool]] = []
    for m in _BRACKET.finditer(raw):
        if raw[m.end():m.end() + 1] == "(":      # markdown link — hands off
            continue
        verdict = _classify_bracket(m.group(1), body_set, custom_set)
        if verdict is None:
            continue
        name, playable, custom = verdict
        if playable:
            pieces.append((m.start(), m.end(), name, custom))
        else:
            ignored.append(name)
            pieces.append((m.start(), m.end(), None, False))

    def verb_hit(inner: str) -> tuple[str, bool] | None:
        key = " ".join(str(inner or "").strip().lower().split()).rstrip(" .!")
        canon = ACTION_VERBS.get(key)
        if canon is None:
            return None
        return canon, canon in body_set

    bracket_spans = {(s, e) for s, e, _, _ in pieces}
    for m in _ASTERISK.finditer(raw):
        if any(s < m.end() and m.start() < e for s, e in bracket_spans):
            continue                              # overlaps a bracket tag
        hit = verb_hit(m.group(1))
        if hit is None:
            clause = _CLAUSE_START.search(raw[:m.start()])
            # role-play guard for custom moves (docs/SELF_ANIMATION.md):
            # `*does the simple hop*` / `*hops*` at a clause start IS the
            # gesture when that move exists — record it and strip the stage
            # direction, so speech never reads it aloud. Clause-start-only:
            # mid-sentence asterisks stay prose.
            if custom_ordered and clause:
                cname = _custom_star_hit(m.group(1), custom_ordered)
                if cname:
                    pieces.append((m.start(), m.end(), cname, True))
            elif clause:
                # a stage direction whose FIRST word names a built-in gesture
                # (`*fidgets, tucking a braid behind her ear*` -> fidget,
                # `*glances up through her bangs*` -> look_around): record
                # the gesture and strip the direction, so she acts it and
                # TTS never reads it (docs/VOICE.md "Stage directions").
                # Clause start only, playable body-set names only.
                words = [w for w in re.split(
                    r"[\s_\-\u2014\u2013.,!?]+", m.group(1).strip().lower())
                    if w]
                canon = ACTION_VERBS.get(words[0]) if words else None
                if canon and canon in body_set:
                    pieces.append((m.start(), m.end(), canon, False))
            continue                              # *smiles* stays verbatim
        canon, playable = hit
        if playable:
            pieces.append((m.start(), m.end(), canon, False))
        else:
            ignored.append(canon)
            pieces.append((m.start(), m.end(), None, False))

    pieces.sort(key=lambda p: p[0])
    spans: list[tuple[int, str, bool]] = []
    pos = 0
    for start, end, name, custom in pieces:
        kept.append(raw[pos:start])
        if name is not None:
            spans.append((sum(len(k) for k in kept), name, custom))
        pos = end
    kept.append(raw[pos:])
    clean = _tidy("".join(kept))

    actions: list[dict] = []
    for offset, name, custom in spans:
        at = round(offset / len(clean), 3) if clean else 0.0
        at = min(1.0, max(0.0, at))
        if actions and actions[-1]["name"] == name:
            continue                              # adjacent duplicate: merged
        entry = {"name": name, "at": at}
        if custom:
            entry["type"] = "gesture"
            entry["custom"] = True
        actions.append(entry)
    return clean, actions[:MAX_ACTIONS], ignored


_FENCE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)


def _tidy(text: str) -> str:
    """Clean text left behind by removed tags: no doubled spaces, no space
    before punctuation, no blank-line runs, trimmed. Fenced code blocks
    stay verbatim and line-leading indentation (nested markdown lists) is
    kept — only runs of spaces INSIDE a line collapse (docs/WEBCHAT.md:
    the web chat renders replies as markdown with code blocks)."""
    out, pos = [], 0
    for m in _FENCE.finditer(text):
        out.append(_tidy_prose(text[pos:m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_tidy_prose(text[pos:]))
    return "".join(out).strip()


def _tidy_prose(text: str) -> str:
    text = re.sub(r"(?<=\S)[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    text = re.sub(r"(?<=\S) +([,.;:!?])", r"\1", text)
    return text
