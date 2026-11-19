"""Hub-side intent matchers: the weather/workspace pre-acts + the guards.

Four deterministic matchers the chat turn consults so answers are grounded
and promises are kept, even when the model (owner temperature 1.0) talks
about acting instead of acting (docs/API.md "Weather pre-fetch", "Workspace
pre-act", "Promised-action guard", "Claimed-action guard"):

* ``detect_weather_request`` — is this USER message a question about the
  weather? Conservative like ``timers.detect_timer_request``: only direct
  questions/requests about current or future conditions match; talking
  ABOUT the weather generally, idioms ("under the weather", "weather the
  storm"), past weather, questions about the weather *tool*, and
  timer/reminder asks never match. A match carries what the weather tool
  needs: an explicit place if the message names one, `days`
  (1=today..7=week) and `hourly` (tonight/later). The hub then fetches the
  data itself and injects it — one LLM round-trip, no tool-call coin flip.

* ``promises_action`` — does the FINAL reply announce an action it did not
  take ("let me check", "I'll look that up", "one moment", …)? Only checked
  when the turn made zero tool calls while tools were offered; the server
  then re-runs the model ONCE with a nudge and keeps the real answer.

* ``detect_workspace_switch_request`` — is this USER message an IMPERATIVE
  ask to switch workspace/desktop N (or <name>), optionally "on the <screen>
  screen"? Carries what ``desktop__switch_workspace`` needs: the workspace
  target and the monitor phrase. The bare "switch to 4" (no workspace/
  desktop word) counts only when the previous assistant turn in this persona
  chat called ``switch_workspace``. The hub then performs the switch itself
  through the client-tool channel BEFORE the model and injects the result
  (like the weather pre-fetch).

* ``detect_action_request`` + ``claims_completed_action`` — the claimed-
  action twin: the user IMPERATIVELY asked for a tool-backed action (switch
  workspace, open an app, focus a window, toggle a device, set a timer) and
  the reply CLAIMS it is done ("Done — you're on workspace 4 now") with no
  tool call in the turn. Same single re-run, different nudge; the false
  reply is discarded. ``detect_action_request_kind`` returns WHICH action
  kind matched, so the server can check whether a matching tool was offered
  before firing the refusal twin.

* ``refuses_tool_backed_action`` — does the final reply REFUSE a request
  the hub could serve with an offered tool ("I can't…", "no way to…",
  "press Super+4", "you'll have to press…")? Same one re-run, refusal nudge:
  she has a tool for this and must call it instead of refusing.

* ``detect_repeat_request`` — "try that again", "once more", "retry"… The
  server re-runs the LAST workspace pre-act with the SAME args (stored as
  ``args`` in the assistant turn's ``tools_used`` entry) when the previous
  assistant turn switched a workspace.

* ``detect_music_request`` — IMPERATIVE play asks ("play X", "could you
  play X by Y please", "put on X", "can you put some X on", "play my X
  playlist", "play it here") act as the ``music`` action kind: a
  zero-tool-call reply claiming the music is playing is a fabricated
  completion and gets the guard re-run. Mentions ("I played X yesterday")
  and questions ("what's playing?") never match.

* ``detect_retry_followup`` — the retry-after-failure follow-up: the
  previous assistant turn's ``tools_used`` has a FAILED call (its trace
  entry carries ``error``) and the owner resolves the blocker and asks
  again ("I've started the player, do it here please", "it's on now, try
  again", "go ahead", "on the desktop please"). The server replays that
  call with the stored args itself and injects the real result before the
  model writes her reply — but ONLY for the retry-replay allow-list of safe
  spotify playback tools at permission `always` whose failure was not an
  approval/permission refusal (hub/server.py RETRY_REPLAY_SAFE_TOOLS,
  docs/API.md "Replay gate"); for anything else this matcher only arms
  the claimed-action guard. Carries an optional device hint:
  ``"default"`` (here/desktop = the fixed desktop player) or a device-name
  word ("on the House") the server matches against known devices.

* ``detect_workspace_complaint`` — the owner says the switch did not show
  ("it isn't", "nothing happened", "still on"…). When the previous
  assistant turn switched a workspace the hub pre-acts a READ
  (``desktop_monitors`` / ``desktop_focused``) and injects the real state
  (``workspace_state_block``) instead of re-switching behind his back.

* ``claims_tool_evidence`` — a zero-tool-call reply citing tool evidence it
  never got ("my tools insist…", "Hyprland confirms"…). Same one-retry
  machinery with the tool-talk nudge, shared cap.

Workspace targets understand what Whisper actually hears: number words
(one..twenty), ordinals (first..twentieth), the homophones "won/to/too/
for/ate" directly after the workspace/desktop keyword, leading fillers and
vocatives ("And switch…", "Furina, switch…") and trailing "please/now/for
me". ``normalize_workspace_text`` applies the same normalisation the
claimed-action guard matches on.

All matchers are pure functions over strings (no network, no state) so
the test tables drive them directly.
"""
from __future__ import annotations

import datetime
import json
import re

# ── weather question matcher ────────────────────────────────────────────────

_MAX_DAYS = 7

# A weather positive only counts inside a question/request context: a '?'
# or one of these discourse words. "I hate this weather" stays talk.
_GATE = re.compile(
    r"(?:[?？]|\b(?:what|how|will|shall|might|could|check|tell|show|look|find"
    r"|give|know|want|see|is|does|do|should|can|any)\b)", re.IGNORECASE)

_WX_NOUN = r"(?:weather|forecast)"
_RAIN_V = (r"(?:rain|raining|rainfall|showers?|snow|snowing|sleet|hail"
           r"|freeze|freezing|pour|pouring|storm|thunder)")
_CLOTHES = (r"(?:coat|umbrella|jacket|raincoat|anorak|boots|gloves|scarf"
            r"|hat|hoodie|sunscreen|sunglasses|thermals?)")
_COND = r"(?:cold|hot|warm|cool|chilly|freezing|nippy|balmy)"
_SKY = (r"(?:sunny|cloudy|overcast|clear|stormy|windy|foggy|grey|gray"
        r"|breezy|humid|pouring|bright)")
# words that turn a temperature-word question into a weather question
_PLACE_CTX = r"\b(?:outside|out\s+there|out\s+doors|today|tonight|tomorrow|now)\b"

# Never a weather question: idioms, past, the tool itself, timers.
_NEGATIVES = [re.compile(p, re.IGNORECASE) for p in [
    r"\bunder\s+the\s+weather\b", r"\bweather\s+the\s+storm\b",
    r"\bweather(?:proof|proofing|ized|ised)\b",
    # past tense / past anchors: forecasts answer now and forward.
    r"\b(?:was|were)\b[^?!.]{0,60}\b(?:" + _WX_NOUN + r"|temperature"
    r"|raining|snowing|rained|sunny|cold|hot|" + _RAIN_V + r")\b",
    r"\b(?:yesterday|ago)\b|\blast\s+(?:night|week|weekend|month)\b"
    r"|\bhow\s+was\b",
    # questions about the weather tool/app, not about the sky
    r"\bweather\s+(?:tool|app|apps|api|website|site|service|mcp)\b",
    r"\b(?:tool|tools|function|functions)\b[^?!.]{0,40}\b" + _WX_NOUN + r"\b",
    r"\b" + _WX_NOUN + r"[^?!.]{0,40}\b(?:tool|tools|function)\b",
    # timer/other-tool requests that merely mention weather words
    r"\b(?:timer|timers|remind|reminds|reminding|reminder|reminders"
    r"|alarm|alarms)s?\b",
]]

# (pattern, extra_required_pattern | None): the message must match both.
_POSITIVES = [(re.compile(p, re.IGNORECASE),
               re.compile(x, re.IGNORECASE) if x else None)
              for p, x in [
    # "what's the weather", "how's the forecast (for tomorrow)"
    (rf"\b(?:what|how)(?:'s|\u2019s|\s+is|\u2019\s+is)\s+(?:the\s+)?{_WX_NOUN}\b",
     None),
    (rf"\b{_WX_NOUN}\s+(?:forecast\s+)?(?:report|outlook)\b", None),
    # future rain/snow: "will it rain", "it's going to pour", "do you think
    # it will snow", "is it going to freeze", "chance of rain"
    (rf"\b(?:will|shall|might|could)\s+(?:it|there)\b[^?!.]{{0,25}}{_RAIN_V}\b",
     None),
    (rf"\b(?:it|there)(?:'s|\u2019s|\s+is|\s+will|\s+might|\s+could|\s+shall)"
     rf"\b[^?!.]{{0,25}}{_RAIN_V}\b", None),
    (rf"\bis\s+it\s+(?:going\s+to|gonna)\s+{_RAIN_V}\b", None),
    (rf"\bis\s+it\s+(?:raining|snowing|pouring|hailing|sleet(?:ing)?"
     rf"|drizzling|storming)\b", None),
    (r"\bchance\s+of\s+(?:rain|rainfall|snow|showers|precipitation|thunder)\b",
     None),
    # coat/umbrella questions
    (rf"\b(?:do|should|could|will|shall|might)\s+i\s+(?:really\s+|actually\s+)?"
     rf"(?:need|bring|take|wear|pack|carry|grab)\b[^?!.]{{0,25}}{_CLOTHES}\b",
     None),
    (rf"\bi\s+need\s+an?\s+(?:umbrella|coat|raincoat|jacket|boots)\b", None),
    # "how hot is it", "how cold will it be"
    (rf"\bhow\s+(?:hot|cold|warm|cool|chilly|freezing)\s+"
     rf"(?:is|'s|\u2019s|will|does|might|would)\s+(?:it|outside|today|tomorrow"
     rf"|the\s+(?:weather|temperature))\b", None),
    # temperature needs a present/outside context word ("of the oven" is not
    # a weather question)
    (r"\btemperature\b", rf"{_PLACE_CTX}|\bin\s+\w"),
    # bare weather/forecast questions without a set phrase: "weather in
    # Tokyo tomorrow?" — ends with '?' or carries an explicit ask verb, so
    # statements and small talk ("what's your favorite weather") stay out
    (rf"\b{_WX_NOUN}\b", r"\?\s*$|\b(?:check|tell|show|look|find"
     r"|give|know|want|wonder)\b"),
    # "what's the weekend forecast" — what's + <anchor> + forecast
    (r"\b(?:what|how)(?:'s|\u2019s|\s+is)\s+(?:the\s+)?[\w'’\s]{0,12}?"
     r"\bforecast\b", None),
    # subjectless asks: "need an umbrella?"
    (rf"\bneed\s+an?\s+(?:umbrella|coat|raincoat|jacket|boots)\b", None),
    # "what's it like outside", "how's it looking out there"
    (r"\bwhat(?:'s|\u2019s|\s+is|s)?\s+it\s+like\s+(?:outside|out\s+there"
     r"|out\s+doors)\b", None),
    (r"\bhow(?:'s|\u2019s|\s+is)\s+it\s+(?:looking\s+)?(?:outside|out\s+there)\b",
     None),
    # "is it raining/sunny/windy" — sky words stand alone; temperature words
    # need an outside/today context ("is it cold in here?" is not weather)
    (rf"\bis\s+it\s+{_SKY}\b", None),
    (rf"\bis\s+it\s+{_COND}\b", _PLACE_CTX),
    # imperatives: "check the weather", "tell me the forecast", "see what
    # the weather is like"
    (rf"\b(?:check|check\s+on|look\s+up|find\s+out|tell\s+me|show\s+me"
     rf"|get\s+me|give\s+me|know|see\s+what)\b[^?!.]{{0,25}}(?:the\s+|out\s+)?"
     rf"{_WX_NOUN}\b", None),
    (r"\b(?:check|see|look)\b[^?!.]{0,15}\bif\b[^?!.]{0,25}"
     rf"(?:raining|rains|rain|snowing|snow|{_COND}|{_SKY}|umbrella|freezing)\b",
     None),
]]

# "weather in <place>": capture the trailing place name, allowing a time
# anchor after it ("in Paris tomorrow?"). Ends of message only — an
# in-clause mid-sentence ("in general", "in the game") is not a place.
_PLACE_RE = re.compile(
    r"\b(?:in|for)\s+(?:the\s+)?"
    r"(?P<place>[a-z][a-z0-9,'’ .-]{1,38}?)"
    r"[\s,]*(?:(?:this|next|the)\s+)?(?P<anchor>weekend|week|morning"
    r"|afternoon|evening|tonight|today|tomorrow|right\s+now|now|please"
    r"|pls|thanks|thx)?"
    r"[\s,]*(?:morning|afternoon|evening)?[\s,]*[?!.]?\s*$", re.IGNORECASE)
_PLACE_NOT = {
    "general", "here", "there", "home", "town", "work", "school", "games",
    "game", "minecraft", "fiction", "movies", "films", "life", "general",
    "detail", "exchange", "short", "advance", "theory", "spite", "line",
    "brief", "place", "person", "my", "your", "the", "area", "country",
}

_TIME_RE = re.compile(r"\b(?:(?P<days>\d+)\s+day)s?\b", re.IGNORECASE)


def _weekend_days(today: datetime.date) -> int:
    """Days from today (inclusive, 1-based) covering Sat+Sun: Mon -> 7,
    Fri -> 2, Sat -> 2, Sun -> 1."""
    return min(_MAX_DAYS, ((5 - today.weekday()) % 7) + 2)


def _scope(text: str, today: datetime.date) -> tuple[int, bool]:
    """(days, hourly) the question asks about. Combining anchors take the
    max days; tonight/later/right now also ask for the hourly summary."""
    t = text.lower()
    days = 1
    if re.search(r"this\s+week(?!end)|the\s+week(?!end)|whole\s+week"
                 r"|week\s+ahead|coming\s+week|next\s+week(?!end)|this\s+month",
                 t):
        days = _MAX_DAYS
    if re.search(r"weekend|saturday|sunday", t):
        days = max(days, _weekend_days(today))
    if re.search(r"few\s+days|couple\s+(?:of\s+)?days|several\s+days"
                 r"|next\s+few|coming\s+days|rest\s+of\s+the\s+week", t):
        days = max(days, 3)
    if re.search(r"day\s+after\s+tomorrow", t):
        days = max(days, 3)
    elif re.search(r"\btomorrow\b|daybreak|next\s+day", t):
        days = max(days, 2)
    m = _TIME_RE.search(t)
    if m and re.search(r"weather|forecast|rain|snow|temperature|outside", t):
        days = max(days, min(_MAX_DAYS, int(m.group("days") or 1)))
    hourly = bool(re.search(r"\btonight\b|later\s+today|\blater\b"
                            r"|this\s+(?:afternoon|evening)"
                            r"|next\s+few\s+hours|coming\s+hours"
                            r"|rest\s+of\s+the\s+(?:day|evening)"
                            r"|right\s+now|currently|at\s+the\s+moment", t))
    return min(_MAX_DAYS, days), hourly


def _extract_place(text: str) -> str | None:
    m = _PLACE_RE.search(text)
    if not m:
        return None
    place = re.sub(r"\s+", " ", (m.group("place") or "")).strip(" ,.'\"")
    if not place or place.lower() in _PLACE_NOT:
        return None
    if re.fullmatch(r"(?:today|tonight|tomorrow|week|weekend|now|morning"
                    r"|afternoon|evening|saturday|sunday|please|thanks|pls"
                    r"|this|the|a|right|outside|out)", place, re.IGNORECASE):
        return None
    # a place never contains time/discourse words ("for tomorrow and this
    # week" would otherwise geocode as a town named that)
    if re.search(r"\b(?:today|tonight|tomorrow|week|weekend|morning"
                 r"|afternoon|evening|now|days?|this|next|and|the|please"
                 r"|thanks)\b", place, re.IGNORECASE):
        return None
    return place


def detect_weather_request(text: str,
                           today: datetime.date | None = None) -> dict | None:
    """The weather fetch the USER message asks for, or None.

    Returns {"place": str|None, "days": 1-7, "hourly": bool}: `place` only
    when the message names one ("weather in Paris?" -> "Paris"; the tool
    geocodes it), days = how many to include (today=1, tomorrow=2, week /
    weekend up to 7), hourly = add the next-12-hours summary (tonight /
    later / right now). Conservative: idioms, past weather, general talk
    about weather, questions about the weather tool, and timer asks never
    match.
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    for neg in _NEGATIVES:
        if neg.search(raw):
            return None
    if not _GATE.search(raw):
        return None
    for pat, extra in _POSITIVES:
        if pat.search(raw) and (extra is None or extra.search(raw)):
            days, hourly = _scope(raw, today or datetime.date.today())
            return {"place": _extract_place(raw), "days": days,
                    "hourly": hourly}
    return None


def weather_data_block(payload: dict) -> str:
    """The system-prompt block carrying the pre-fetched live data."""
    place = payload.get("place") or {}
    name = str(place.get("name") or "").strip() or "their area"
    bits = ", ".join(b for b in (str(place.get("admin1") or "").strip(),
                                 str(place.get("country") or "").strip())
                     if b)
    where = f"{name} ({bits})" if bits else name
    return ("Live weather data (fetched just now for " + where + "): "
            + json.dumps(payload, ensure_ascii=False, default=str)
            + ". Answer from this; do not call the weather tool again "
              "unless they ask about another place.")


def prefetch_hint(can_call_tool: bool) -> str:
    """Fallback line when the pre-fetch could not run: send her to the
    tool (or to asking for a place) instead of her memory."""
    if can_call_tool:
        return ("The user asked about the weather and the hub could not "
                "fetch live data this time: call the weather tool NOW "
                "(pass place=... only when they named a place; ask which "
                "place if none is known), then answer from its result — "
                "never invent weather from memory.")
    return ("The user asked about the weather but no live data could be "
            "fetched (no location saved): ask them which place they mean; "
            "never invent weather from memory.")


# ── promised-action guard ───────────────────────────────────────────────────
#
# The model sometimes ENDS a turn with an announcement ("Let me check the
# weather for you, senpai.") and no tool call — the user waits for news
# that never comes. The server checks the FINAL reply of a zero-tool-call
# turn against this conservative list; on a hit it re-runs the model once
# with a nudge (server.py), so the announcement never survives as an answer.

_PROMISE_RES = [re.compile(p, re.IGNORECASE) for p in [
    r"\blet\s+(?:me|us)\s+(?:just\s+|quickly\s+|go\s+)?(?:check|look|search"
    r"|find|verify|confirm)\b",
    # contractions keep their apostrophe mandatory: "ill" is not "i'll"
    r"\bi(?:'|\u2019)l[lI]\s+(?:just\s+|quickly\s+|go\s+)?(?:check|look|search"
    r"|find|verify|see\s+to)\b",
    r"\bi(?:'|\u2019)l[lI]\s+(?:just\s+|quickly\s+)?(?:look\s+up|look\s+into"
    r"|find\s+out|check\s+on|check\s+out)\b",
    r"\bi\s+(?:will|am\s+going\s+to)\s+"
    r"(?:just\s+|quickly\s+|go\s+)?(?:check|look|search|find|verify)\b",
    r"\bi(?:'|\u2019)?m\s+going\s+to\s+"
    r"(?:just\s+|quickly\s+|go\s+)?(?:check|look|search|find|verify)\b",
    r"\bi(?:'|\u2019)?m\s+checking\b",
    r"\bchecking\b(?:\s+on)?\s+(?:it|that|this|now|for\s+(?:you|it|that|the))\b",
    r"\b(?:one|just\s+a|just)\s+(?:quick\s+)?moment\b",
    r"\bgive\s+me\s+a\s+sec(?:ond)?\b",
    r"\b(?:hold|hang)\s+on\b",
    # promised timers (the timer fallback covers creating it; the nudge
    # usually just makes her call the tool like she said)
    r"\bi(?:'|\u2019)l[lI]\s+(?:set|start|put)\b[^.!?\n]{0,24}"
    r"\b(?:timer|reminder|alarm)\b",
    r"\bi(?:'|\u2019)l[lI]\s+pull\b[^.!?\n]{0,24}\bup\b",
    r"\b(?:fetching|searching|looking)\s+(?:it\s+up|that\s+up|now"
    r"|for\s+(?:it|that|the|you))\b",
    # music promises: "I'll play that for you", "I'll put it on" with zero
    # tool calls (the music action kind pairs with the claim twins)
    r"\bi(?:'|\u2019)l[lI]\s+(?:just\s+|right\s+|now\s+)?"
    r"(?:play|drop|put|queue|cue|spin|blast)\b[^.!?\n]{0,30}"
    r"\b(?:it|that|this|those|some|my|music|songs?|tracks?|albums?"
    r"|playlists?|tunes?|on)\b",
    r"\bi(?:'|\u2019)?m\s+(?:just\s+)?(?:queuing|cueing|putting|dropping"
    r"|spinning)\s+(?:up\s+)?(?:it|that|this|some|my|the|a)\b",
    # subject-less music promises ('Queuing it up on the speakers.')
    r"^(?:queuing|cueing|putting|dropping|spinning|firing)\b[^.!?\n]{0,30}"
    r"\b(?:it|that|this|some|my|the|up)\b",
    # reading promises (docs/READ_ALOUD.md): "I'll read it to you",
    # "I'll start reading chapter three" with zero tool calls
    r"\bi(?:'|\u2019)l[lI]\s+(?:just\s+|right\s+|now\s+)?read\b",
    r"\bi(?:'|\u2019)l[lI]\s+(?:start|begin|carry\s+on|continue|resume)\b"
    r"[^.!?\n]{0,24}\b(?:read|reading|with\s+(?:the|my)\s+book)\b",
]]

PROMISE_NUDGE = ("You said you would check but didn't call a tool. Call "
                 "the appropriate tool now, then answer.")


INVENT_NUDGE = ("The owner asked you to invent a move or dance. Call "
                "create_animation now with real keyframes (start and end at "
                "rest pose), then tell them what you made and ask whether "
                "to keep it.")

MOTION_INVENT_NUDGE = ("The owner asked you to invent a move or dance. Call "
                       "generate_animation now (real generated motion; "
                       "preferred while offered), then tell them what you "
                       "made and ask whether to keep it.")


# ── generate-a-move detector (docs/SELF_ANIMATION.md Round M2) ──────────────
#
# animations.detect_invent_request catches invent/make up/cook up/come up
# with/dream up/improvise. This closes the ROUND M2 gap: the plain
# generated-motion verbs — 'generate/generate me a dance', 'create a new
# move'. Deliberately narrow: bare 'make a move' reads as everyday language
# ('make a move out of here'), so plain verbs only count when an explicit
# move noun follows within a few words AND the sentence is imperative-ish or
# names us; the strong verbs (generate/invent/dream up/come up with/
# cook up/make up/think up/improvise) keep the wide net of the base matcher.
# The tools are still the decider; a false positive costs one extra turn
# hint, and the model still has to call a tool or repeat the claim.
_MOTION_GENERATE_VERBS = r"generate|generat(?:e|ing)|produce|build"
_GENERATE_RES = [re.compile(p, re.IGNORECASE) for p in [
    rf"\b(?:{_MOTION_GENERATE_VERBS})\b[^.!?\n]{{0,16}}\b"
    r"(?:move|moves|dance|dances|animation|animations|gesture|gestures|"
    r"idle|idles)\b",
]]

_MOVE_CLAIM_RES = [re.compile(p, re.IGNORECASE) for p in [
    # first-person claims of inventing/generating a move without the tool
    r"\bi(?:'|’)?(?:’|'|i)?\s*(?:have|had|just)?\s*(?:just\s+|now\s+)?"
    r"(?:invent(?:ed)|generat(?:ed)|creat(?:ed)|produc(?:ed)|made|"
    r"dream(?:ed)?\s+up|come\s+up\s+with|cook(?:ed)?\s+up|"
    r"improvis(?:ed))\b[^.!?\n]{0,28}\b"
    r"(?:move|moves|dance|dances|animation|animations|gesture|gestures|"
    r"idle|idles)\b",
    r"\b(?:here|that)\s+(?:is|s|’s|'s)\b[^.!?\n]{0,20}\b"
    r"(?:new|fresh|brand)\b[^.!?\n]{0,16}\b"
    r"(?:move|dance|animation|gesture)\b",
]]


def detect_generate_request(text: str) -> bool:
    """True when the owner asks for GENERATED motion ('generate me a
    dance', 'produce a new move'). Narrow by design; see the comment
    above."""
    s = str(text or "").strip()
    if len(s) > 200:
        return False
    return any(p.search(s) for p in _GENERATE_RES)


def claims_generated_move(reply: str) -> bool:
    """True when a reply claims to have created/invented a move or dance
    (used with the invent detector to re-offer the tool nudge)."""
    text = str(reply or "")
    return any(p.search(text) for p in _MOVE_CLAIM_RES)


def promises_action(reply: str) -> bool:
    """True when a final reply announces an action it did not take yet
    ('Let me check…', 'One moment', 'I'll look that up'…). Checked by the
    server only on turns that made no tool call while tools were offered."""
    text = str(reply or "")
    return any(p.search(text) for p in _PROMISE_RES)


# ── full-body / turning move requests (docs/SELF_ANIMATION.md Round M3) ─────
#
# Live bug (owner report 2026-11-19, tools log #170): "can you do a spin
# for me?" → she offered to choreograph one, the owner said "yes please!",
# and she hand-wrote the keyframe doc 'little_spin' — spine/head ±14–18° Y
# plus a hips_y lift — then narrated a "full hip-driven twirl". Keyframes
# have NO root yaw (hips Y clamps to ±60°, hips_y only lifts), so she
# physically cannot fake a turn; only generate_animation really turns.
# While the motion service is healthy the hub pre-selects it deterministically
# (a system hint carries the owner's words; the model still calls the tool
# itself) and create_animation redirects a turn-authored doc anyway.
#
# Conservative like the music/workspace matchers: mentions never fire —
# 'I saw a spin class', 'spin the wheel on the website', 'what does spin
# mean', 'she spun around yesterday' — and 'spin' as music ('spin me a
# track') stays the music matcher's job (its object anchor wins; ours never
# matches a transitive spin+track). A missed match costs one ordinary LLM
# turn that may still pick the tool; a false alarm costs one prompt hint.

_TURN_MOVE_NOUNS = (r"spin(?:s)?|twirl(?:s)?|pirouette(?:s)?|"
                    r"cartwheel(?:s)?|somersault(?:s)?|backflip(?:s)?|"
                    r"front\s+flip[s]?|moonwalk(?:s)?|dance(?:s)?|jig(?:s)?|"
                    r"waltz(?:es)?|tango(?:s)?|jump[-\s]turn(?:s)?|360")
_TURN_MOVE_VERBS = (r"spin|twirl|pirouette|cartwheel|somersault|moonwalk|"
                    r"dance|waltz|tango|turn|walk")
_TURN_MOVE_VERBS_INTRANS = (r"spins?|twirls?|pirouettes?|cartwheels?|"
                            r"moonwalks?|dances?|waltzes?|tangos?")

# every request case anchors at the sentence start, after the softeners and
# modals an owner actually types ('so can you please…', 'now just…',
# 'I want you to…') — this prefix IS the context gate for the cases.
_TURN_POLITE = (
    r"^(?:(?:so|then|now|please|pls|just|quickly|hey|ok|okay)[,.!\s]+)*"
    r"(?:(?:can|could|will|would|shall)\s+you\s+(?:please\s+|just\s+|also\s+)?"
    r"|i\s+(?:really\s+|kinda\s+)?(?:want|wish|need|hope|would\s+love)\s+"
    r"(?:you\s+)?(?:to\s+)?|(?:you\s+)?(?:please\s+|just\s+)?)?")

_TURN_MOVE_CASES = [re.compile(p, re.IGNORECASE) for p in [
    # 'do a spin', 'do a little spin for me', 'show me your dance',
    # 'give us a waltz', 'break into a twirl', 'can you do a cartwheel'
    _TURN_POLITE +
    rf"(?:do|perform|show(?:s)?(?:\s+me)?|give[s]?\s+(?:me|us)|"
    rf"break\s+into|attempt)\b[^.!?\n]{{0,24}}\b(?:{_TURN_MOVE_NOUNS})\b",
    # intransitive imperative: 'spin (around)!', 'dance for me', 'twirl!',
    # 'can you spin for me?'
    _TURN_POLITE +
    rf"(?:{_TURN_MOVE_VERBS_INTRANS})\b"
    r"(?!\s+(?:the|a|an|this|that|these|those|your|my|his|her|its)\b)"
    r"(?:\s+(?:around|about|once|for|with|please|me\b|us\b|a\s+bit|"
    r"a\s+little|now\b)|\s*[,.!?…\s]*$)",
    # 'turn (all the way) around', 'turn in a (full) circle'
    _TURN_POLITE +
    r"turn(?:s|ing)?\b[^.!?\n]{0,16}"
    r"\b(?:all\s+the\s+way\s+)?(?:around|in\s+a\s+(?:full\s+)?circle)\b",
    # 'walk over here', 'walk around', 'walk back'
    _TURN_POLITE +
    r"walk(?:s|ing)?\b[^.!?\n]{0,12}"
    r"\b(?:over\s+here|over\b|here\b|around|back|to\s+me)\b",
]]

# questions, mentions and past/perceptive talk about spins — never requests
# (track/song/…: 'spin me a track' belongs to the music matcher)
_TURN_MOVE_NEGATIVES = re.compile(
    r"\b(?:what|which|when|why|wh(?:o|om|ere)|whether|how|does|did|mean|"
    r"means|meant|meaning|called|class(?:es)?|wheel|roulette|washing|"
    r"dryer|doctor|laundry|category|saw|seen|watched|tried|doing|done|"
    r"going|liked|loves?|hates?|remind(?:s)?|forget(?:s)?|"
    r"track|tracks|song|songs|tunes?|music|record|vinyl|album|playlist)\b",
    re.IGNORECASE)


def detect_full_body_move_request(text: str) -> str | None:
    """'turn' for a turning request (spin/twirl/turn around/...), 'travel'
    for a whole-body travel request (walk over here), None for anything
    else. See the block comment above for the safety posture."""
    s = str(text or "").strip()
    if not s or len(s) > 200:
        return None
    if _TURN_MOVE_NEGATIVES.search(s):
        return None
    if _TURN_MOVE_CASES[2].search(s) or _TURN_MOVE_CASES[0].search(s) \
            or _TURN_MOVE_CASES[1].search(s):
        return "turn"
    if _TURN_MOVE_CASES[3].search(s):
        return "travel"
    return None


# The real flow is TWO turns: 'can you do a spin for me?' → she offers to
# choreograph one (history #785) → 'yes please!' (#786). The confirmation
# alone is not a request, so the server carries the pending move across it:
# previous USER message matched detect_full_body_move_request, no animation
# tool ran since, and THIS message is a short yes.
_MOVE_CONFIRM_RES = [re.compile(p, re.IGNORECASE) for p in [
    r"^\s*(?:yes|yep|yeah|yup|ya|sure|ok|okay|kk|alright|right|please)\b"
    r"(?:\s+(?:please|do\s+it|do\s+one|go\s+ahead|go\s+for\s+it|"
    r"let'?s\s+(?:see|do\s+it)|much\s+appreciated))?\s*[,.!?…\s]*$",
    r"^\s*(?:do\s+it|go\s+ahead(?:\s+and\s+do\s+it)?|go\s+for\s+it|"
    r"let'?s\s+see|let'?s\s+do\s+it|please\s+do|i'?d\s+love\s+(?:that|it"
    r"|you\s+to)|that\s+would\s+be\s+(?:great|nice|fun|cool|amazing|"
    r"perfect)|that\s+sounds?\s+(?:good|great|nice|fun|perfect)|"
    r"sounds?\s+(?:good|great|nice|fun|perfect)|good|great|perfect|"
    r"amazing|wonderful|lovely)\s*[,.!?…\s]*$",
]]


def detect_move_confirm(text: str) -> bool:
    """A short bare confirmation ('yes please!', 'go ahead', 'sounds
    great') — only meaningful to the server together with a pending move
    request (see the comment above)."""
    s = str(text or "").strip()
    return bool(s) and len(s) <= 40 and any(p.match(s) for p in
                                            _MOVE_CONFIRM_RES)


# Reply-side twin: 'does the little spin — full hip-driven twirl', 'I just
# spun around', 'a full hip-driven twirl' — a claim that the body turned.
# Negated claims ('I can't spin', 'I didn't actually turn') never fire; a
# stage direction counts even next to a denial (acting IS the claim).
_TURN_CLAIM_STAR = re.compile(
    r"\*\s*(?:she\s+)?(?:does|doing|do|spins?|spinning|twirls?|twirling|"
    r"pirouettes?|waltz(?:es)?|dances|turns?|rotat(?:es|ing))\b[^*]*"
    r"\b(?:spin|twirl|pirouette|turn(?:ing)?|circle|waltz|dance|"
    r"rotation|360|around|once|twice)\b[^*]*\*", re.IGNORECASE)
_TURN_CLAIM_REPLY_RES = [re.compile(p, re.IGNORECASE) for p in [
    r"\bi\s+(?:just\s+|now\s+|really\s+|actually\s+|kinda\s+|half\s+)?"
    r"(?:did|do|performed|gave|showed|finished|managed)\b[^.!?\n]{0,24}"
    r"\b(?:spin|twirl|pirouette|cartwheel|waltz|dance|full\s+turn|"
    r"whole[-\s]body\s+turn|360)\b",
    r"\bi\s+(?:just\s+|now\s+|right\s+)?(?:spun|twirled|pirouetted|"
    r"waltzed|danced|rotated)\b[^.!?\n]{0,24}"
    r"\b(?:around|once|twice|circle|full|360)\b",
    r"\b(?:full|whole[-\s]body|complete|proper|real|hip[-\s]driven)\s+"
    r"(?:body\s+|hip[-\s]driven\s+)?(?:spin|twirl|turn|rotation|"
    r"pirouette)\b",
    r"\bshe\s+(?:spins?|spun|twirls?|pirouettes?|dances)\b[^.!?\n]{0,24}"
    r"\b(?:around|once|twice|circle|full|360)\b",
]]
_TURN_CLAIM_NEG = re.compile(
    r"\b(?:can(?:'?t|\u2019t|not)|cannot|don'?t|don\u2019t|didn'?t|"
    r"never|unable|couldn'?t|won'?t|won\u2019t|no|not)\b[^.!?\n]{0,24}"
    r"\b(?:spin|spinning|twirl|pirouette|turn(?:ing)?|rotation|dance|"
    r"cartwheel)\b", re.IGNORECASE)


def claims_turn_move(reply: str) -> bool:
    """True when the reply narrates the body turning (stage direction or
    prose), with nothing yet checked against what actually played."""
    text = str(reply or "")
    if _TURN_CLAIM_STAR.search(text):
        return True
    if _TURN_CLAIM_NEG.search(text):
        return False
    return any(p.search(text) for p in _TURN_CLAIM_REPLY_RES)


def turn_move_hint(ask_text: str) -> str:
    """System hint pre-selecting generate_animation for a matched move
    request: the hub does NOT call tools on the model's behalf — the hint
    only removes the guessing (and names the keyframe trap explicitly)."""
    return ("(system) The owner asked you to DO a full-body move: \""
            + str(ask_text or "").strip()[:160] + "\". Call "
            "generate_animation NOW with name= (snake_case) and "
            "description = their words — generated motion is the only "
            "thing that turns or travels the whole body; hand-writing "
            "keyframes for a turn is the old mistake (they cannot spin). "
            "After the tool result tell them what you did and ask whether "
            "to keep it.")


TURN_MOVE_NUDGE = ("The owner asked you to perform a full-body move "
                   "(spin/twirl/dance/walk over…). Call generate_animation "
                   "now — the only tool that can turn or travel the whole "
                   "body; keyframes cannot. Then say what you did and ask "
                   "whether to keep it.")

TURN_CLAIM_NUDGE = ("Your reply narrates a spin/turn, but nothing that can "
                    "turn the whole body ran this turn (keyframes have no "
                    "root yaw). Call generate_animation now with the "
                    "owner's words as the description so a REAL full turn "
                    "plays, then describe what actually played. If the "
                    "motion service fails, say honestly that you cannot "
                    "spin right now — do not claim the turn happened.")

TURN_CLAIM_NUDGE_NO_MOTION = ("Your reply narrates a spin/turn but no "
                              "turning animation played this turn. Keyframes "
                              "cannot rotate the whole body — do not claim "
                              "a turn: say honestly what you can do "
                              "instead.")


# ── claimed-action guard ────────────────────────────────────────────────────
#
# The promised-action guard above catches FUTURE-tense announcements. This
# one catches the past-tense lie: the owner says "Try to switch to 4." and
# the reply answers "Done — you're on workspace 4 now" with NO tool call in
# the turn (the tools log shows none). Two conservative matchers pair up:
#
# * ``detect_action_request`` — is the USER message an imperative action
#   request of the tool-backed kinds (switch workspace/desktop N, open /
#   launch <app>, focus / bring up <window>, turn on/off <device>, set a
#   timer / remind me)? Questions ABOUT such an action ("what workspace am
#   I on?", "did you open Firefox?") and past-tense mentions never match.
#
# * ``claims_completed_action`` — does the final reply CLAIM the action
#   happened ("done", "switched to workspace", "opened", "it's up",
#   "turned on", "timer set", …)?
#
# When BOTH match on a zero-tool-call turn (tools were offered), the server
# re-runs the model once with CLAIM_NUDGE; the false reply is discarded
# (never stored, never spoken). Shares the one-retry-per-turn cap with the
# promised-action guard.

# Request context: the ask must lead the message (bare imperative, with the
# softeners an owner actually types) or carry an explicit modal/polite ask.
_GATE_VERBS = (r"(?:switch|change|move|go|jump|shift|flick|open|launch"
               r"|start|fire|focus|raise|unminimize|bring|turn|toggle|put"
               r"|set|make|create|remind|add)")
_GATE_A = re.compile(
    r"^\s*(?:(?:so|then|now|please|pls|just|quickly|try\s+to"
    r"|go\s+ahead\s+and|could\s+you\s+please|could\s+you|can\s+you\s+please"
    r"|can\s+you|would\s+you|will\s+you)\s+)?" + _GATE_VERBS + r"\b",
    re.IGNORECASE)
_GATE_B = re.compile(
    r"\b(?:can|could|will|would)\s+you\s+(?:please\s+|just\s+|also\s+|simply\s+)?"
    + _GATE_VERBS + r"\b", re.IGNORECASE)
_GATE_C = re.compile(
    r"\bi\s+(?:want|need|would\s+like|ask)\s+you\s+to\s+(?:please\s+|just\s+)?"
    + _GATE_VERBS + r"\b", re.IGNORECASE)

# Never an action request: a question ABOUT the action (interrogatives,
# aspect auxiliaries, plain "to be") anywhere in the message, or a past
# mention of it. Conservative direction: misses cost nothing, false alarms
# cost a wasted retry.
_REQUEST_NEGATIVES = re.compile(
    r"\b(?:what|which|when|why|who|where|how|whose|whether"
    r"|did|does|do|have|has|had|been|was|were|am|is|are"
    r"|yesterday|earlier|already|myself|forgot|used\s+to)\b",
    re.IGNORECASE)

# The tool-backed action kinds (docs/DESKTOP_SENSE.md, docs/TIMERS.md).
# Each (kind, verb-context, object) entry: both patterns must match the
# message. The kind feeds the refusal guard's "was a matching tool offered"
# check (server._refusal_tool_offered).
_ACTION_CASES = [
    ("workspace",
     r"\b(?:switch(?:es)?|chang\w*|move\w*|go|jump\w*|shift\w*|flick\w*)\b"
     r"[^.!?\n]{0,20}\b(?:to|onto|over)\b",
     r"\b(?:workspace|desktop|virtual\s+desktop|ws)\s*#?\d{1,2}\b"),
    # bare "switch to 4" / "go to 3" — the number IS the workspace
    ("workspace",
     r"\b(?:switch(?:es)?|move\w*|go|jump\w*|flick\w*|chang\w*)\b",
     r"\b(?:to|onto)\s+(?:number\s+|#|workspace\s+|desktop\s+)?\d{1,2}\b"),
    # named workspace/desktop without a number: "switch to the other desktop"
    ("workspace",
     r"\b(?:switch(?:es)?|move\w*|go|jump\w*|chang\w*)\b"
     r"[^.!?\n]{0,16}\b(?:to|onto)\b",
     r"\b(?:workspace|desktop|virtual\s+desktop|ws)\b"),
    # open / launch <app>
    ("open",
     r"\b(?:open|opens|launch\w*|fire\s+up)\b(?:\s+up)?\s+(?:the\s+|my\s+|a\s+"
     r"|an\s+|some\s+)?[a-z]\S*", None),
    # focus / raise / bring up <window>
    ("focus", r"\b(?:focus|raise|unminimize)\b\s+(?:on\s+)?\S", None),
    ("focus", r"\bbring\s+(?:up|back|forward)\b", None),
    # "switch to the terminal / the previous window / Firefox"
    ("window",
     r"\b(?:switch|move)\s+(?:over\s+|back\s+)?(?:to|onto)\s+(?:the\s+|my\s+)?"
     r"(?:previous|last|next|other|first|second|third|window|tab)\b", None),
    ("window",
     r"\b(?:switch|move)\s+(?:over\s+|back\s+)?(?:to|onto)\s+(?:the\s+|my\s+)?"
     r"(?:firefox|chromium|chrome|browser|terminal|files|thunar|spotify"
     r"|steam|discord|godot|blender|code|vscode|obs|krita)\b", None),
    # turn / switch / toggle a device on or off
    ("device",
     r"\b(?:turn|switch|flip|toggle|put|leave)\b[^.!?\n]{0,20}\b(?:on|off)\b",
     None),
    ("device", r"\btoggle\b\s+\S", None),
    # timers / reminders
    ("timer",
     r"\b(?:set|make|create|start|put|add|give)\b[^.!?\n]{0,20}"
     r"\b(?:timer|reminder|alarm)s?\b", None),
    ("timer", r"\bremind\s+me\b", None),
]
_ACTION_CASES = [(kind, re.compile(a, re.IGNORECASE),
                  re.compile(b, re.IGNORECASE) if b else None)
                 for kind, a, b in _ACTION_CASES]


def detect_action_request_kind(text: str, vocative_names=()) -> str | None:
    """Which tool-backed action kind the message imperatively asks for
    ('music' | 'workspace' | 'open' | 'focus' | 'window' | 'device' |
    'timer'), or None. Same contract as ``detect_action_request``, plus the
    identity the refusal guard needs to check whether a matching tool was
    offered. The text goes through ``normalize_workspace_text`` first, so
    the guard sees exactly what the workspace pre-act sees ('And switch to
    workspace one.' -> 'switch to workspace 1')."""
    raw = str(text or "").strip()
    if not raw or _REQUEST_NEGATIVES.search(raw):
        return None
    norm = normalize_workspace_text(raw, vocative_names)
    if not norm or _REQUEST_NEGATIVES.search(norm):
        return None
    if _music_request(raw, norm):
        return "music"
    if _reading_action_request(raw, norm):
        return "reading"
    gated = any(g.search(s) for g in (_GATE_A, _GATE_B, _GATE_C)
                for s in (raw, norm))
    if not gated:
        return None
    for kind, verb, obj in _ACTION_CASES:
        if verb.search(norm) and (obj is None or obj.search(norm)):
            return kind
    return None


def detect_action_request(text: str, vocative_names=()) -> bool:
    """True when the USER message imperatively asks for a tool-backed action
    (switch workspace/desktop N, open/launch an app, focus/bring up a
    window, turn a device on/off, set a timer / remind me). Questions about
    such an action and past-tense mentions never match."""
    return detect_action_request_kind(text, vocative_names) is not None


_CLAIM_RES = [re.compile(p, re.IGNORECASE) for p in [
    r"\bdone\b",
    r"\ball\s+set\b",
    r"\bthere\s+you\s+go\b",
    # "I've switched / I just opened / I turned it on"
    r"\bi(?:'|\u2019)?(?:ve|\b(?:have|had|just))?\s+(?:just\s+|now\s+)?"
    r"(?:switched|changed|opened|launched|started|focused|moved|turned"
    r"|toggled|brought|set|created|closed)\b",
    # "switched/moved to workspace 4", "switched over"
    r"\b(?:switched|moved)\b[^.!?\n]{0,24}\b(?:to|over|workspace|desktop)\b",
    # "you're on workspace 4 (now)", "you are now on desktop 2"
    r"\byou(?:'re|\u2019re|\s+are)\b[^.!?\n]{0,16}\b(?:workspace|desktop)\b",
    r"\b(?:now|back)\s+on\b[^.!?\n]{0,16}\b(?:workspace|desktop)\b",
    # "opened Firefox for you", "launched it", "fired it up"
    r"\b(?:opened|launched)\b",
    r"\bfired\b[^.!?\n]{0,12}\bup\b",
    # "it's up", "it is running", "that's open", "the TV is off"
    r"\bit(?:'s|\u2019s|\s+is)\s+(?:now\s+|all\s+)?(?:up|open|running|on"
    r"|off|ready)\b",
    # "turned on the lights", "switched the fan off"
    r"\b(?:turned|switched|flipped|put)\b[^.!?\n]{0,16}\b(?:on|off)\b",
    # "brought it up", "brought the terminal up"
    r"\bbrought\b[^.!?\n]{0,16}\bup\b",
    # "timer set", "reminder is running", "alarm created"
    r"\b(?:timer|reminder|alarm)\b[^.!?\n]{0,24}"
    r"\b(?:set|running|started|created|going)\b",
    r"\b(?:lights?|heater|kettle|fan|tv|speaker|lamp|air\s*con|ac)\b"
    r"[^.!?\n]{0,16}\b(?:on|off)\b",
]]

CLAIM_NUDGE = ("You claimed to do it but called no tool. Call the right "
               "tool now; never claim an action you didn't perform.")


def claims_completed_action(reply: str) -> bool:
    """True when a final reply CLAIMS an action already happened ('Done —
    you're on workspace 4 now', 'Opened it', 'Timer set'…). Checked by the
    server only when ``detect_action_request`` matched the user message and
    the turn made no tool call while tools were offered."""
    text = str(reply or "")
    return any(p.search(text) for p in _CLAIM_RES)


# ── music request matcher ──────────────────────────────────────────────────
#
# The live bug (2026-11-18): 'Could you play You Oughta Know by Alanis
# Morissette please?' -> spotify_play failed (player offline), the owner
# started it and said 'I've started the player, do it here please.' — zero
# tool calls, yet she answered '"You Oughta Know" ... is now playing on
# Riko'. Nothing played. Music is not a known action kind and 'is now
# playing' claimed nothing the claim detector knew, so the guard chain saw
# a clean turn. This matcher makes imperative play asks the 'music' action
# kind (pairing with the music lines added to _MUSIC_CLAIM_RES below); a
# zero-tool reply that claims the music is playing gets the one guard
# re-run. Misses cost nothing, so the matcher stays conservative: past
# mentions ('I played X yesterday'), questions ('what's playing?', 'did you
# play it?') and non-music 'play/put on' uses ('play chess', 'put the
# heating on', 'put on your shoes') never match.
_MUSIC_VERBS = (r"(?:play|put|drop|queue|cue|spin|blast|fire|start|line\s+up)")
_MUSIC_GATE = re.compile(
    rf"^\s*(?:(?:so|then|now|please|pls|just|quickly|try\s+to"
    rf"|go\s+ahead\s+and|could\s+you\s+please|could\s+you|can\s+you\s+please"
    rf"|can\s+you|would\s+you|will\s+you)\s+)?{_MUSIC_VERBS}\b",
    re.IGNORECASE)
_MUSIC_GATE_B = re.compile(
    rf"\b(?:can|could|will|would)\s+you\s+(?:please\s+|just\s+|also\s+"
    rf"|simply\s+)?{_MUSIC_VERBS}\b", re.IGNORECASE)
_MUSIC_GATE_C = re.compile(
    rf"\bi\s+(?:want|need|would\s+like|ask)\s+you\s+to\s+(?:please\s+|just\s+)?"
    rf"{_MUSIC_VERBS}\b", re.IGNORECASE)

# verb + object shapes (checked on the normalised text)
_MUSIC_CASES = [re.compile(p, re.IGNORECASE) for p in [
    r"\bplay\b\s+\S",
    r"\bputs?\b[^.!?\n]{0,24}?\bon\b",
    r"\bdrops?\b[^.!?\n]{0,16}\bon\b",
    r"\bqueues?(?:\s+up)?\b\s*\S",
    r"\bcues?(?:\s+up)?\b\s+\S",
    r"\bfire\b[^.!?\n]{0,8}\bup\b",
    r"\b(?:spin|blast)\b\s+(?:me\s+|some\s+)?\S",
    r"\bstart\b[^.!?\n]{0,16}\b(?:playing|music)\b",
]]

# a music anchor proves the object is music: named music words, 'play X by
# Y', pronoun objects ('play it'), or a speaker/device context
_MUSIC_ANCHOR = re.compile(
    r"\b(?:music|songs?|tracks?|albums?|playlists?|tunes?|records?|vinyl"
    r"|cassette|mixtapes?|artists?|bands?|singers?|dj|spotify|radio"
    r"|earworms?|bangers?)\b"
    r"|\b(?:liked|saved)\s+songs\b|\bsaved\s+tracks\b"
    r"|\bby\s+[a-z][a-z0-9'’-]+"
    r"|\b(?:play|put|drop|queue|cue|spin|blast)\s+(?:it|that|this|these"
    r"|those|something|anything)\b"
    r"|\bon\s+(?:the|my|your|this|her|his)\s+(?:speakers?|desktop|house|pc"
    r"|echo[\w'-]*|phone|sonos|player|computer|riko)\b"
    r"|\b(?:right\s+)?here\b", re.IGNORECASE)
# 'play it by ear' is improvisation, not the player
_MUSIC_BY_EAR = re.compile(r"\bby\s+ear\b", re.IGNORECASE)
# idioms 'play' rides on that are not music asks
_MUSIC_IDIOMS = re.compile(
    r"\bplay\s+(?:with|nice|dead|dumb|fair|safe|hooky|possum|fool)\b",
    re.IGNORECASE)
# bare 'put on / play <thing>' objects that are plainly not music
_MUSIC_NOT_OBJECT = re.compile(
    r"\b(?:heater|heating|fan|lights?|lamps?|tv|television|kettle|oven"
    r"|stove|cooker|dishwasher|washer|dryer|microwave|radiator|humidifier"
    r"|air\s*con(?:ditioning)?|air\s*freshener|jacket|coat|jumpers?|shirts?"
    r"|shoes|trainers?|socks?|hat|gloves?|scarf|trousers|jeans|pyjamas?"
    r"|pajamas?|make-?up|perfume|aftershave|sunscreen|weight|face|smile"
    r"|movie|movies|films?|shows?|episodes?|videos?|podcasts?|dvd|news"
    r"|ads?|advertisements?|trailers?|documentar(?:y|ies)|games?|chess"
    r"|cards?|football|soccer|basketball|tennis|darts|poker|pool|guitar"
    r"|piano|violin|drums|instrument|instruments|wii|xbox|playstation)\b",
    re.IGNORECASE)


def _music_request(raw: str, norm: str) -> bool:
    """True when the (raw, normalised) message is an imperative music play
    ask. Caller has already rejected the shared _REQUEST_NEGATIVES."""
    gated = (any(_MUSIC_GATE.match(s) for s in (raw, norm))
             or _MUSIC_GATE_B.search(raw) or _MUSIC_GATE_B.search(norm)
             or _MUSIC_GATE_C.search(raw) or _MUSIC_GATE_C.search(norm))
    if not gated:
        return False
    if _MUSIC_BY_EAR.search(norm) or _MUSIC_IDIOMS.search(norm):
        return False
    if not any(p.search(norm) for p in _MUSIC_CASES):
        return False
    if _MUSIC_ANCHOR.search(norm):
        return True
    # bare title ask ('put on Kind of Blue'): only music-shaped when the
    # object is not a plainly non-music noun
    return not _MUSIC_NOT_OBJECT.search(norm)


def detect_music_request(text: str, vocative_names=()) -> bool:
    """True when the USER message IMPERATIVELY asks for music to play
    ('play X', 'could you play X by Y please', 'put on X', 'can you put
    some X on', 'play my X playlist', 'play it here'). Questions about
    what is playing and past mentions never match."""
    raw = str(text or "").strip()
    if not raw or _REQUEST_NEGATIVES.search(raw):
        return False
    norm = normalize_workspace_text(raw, vocative_names)
    if not norm or _REQUEST_NEGATIVES.search(norm):
        return False
    return _music_request(raw, norm)


# music completion claims: the fabricated-success wording this persona
# actually uses when no spotify_play ran (live reply 2026-11-18: '"You
# Oughta Know" ... is now playing on Riko'). Paired with the music action
# kind: the guard only consults them on a zero-tool-call turn that answered
# a music ask, so honest 'what is playing?' answers (which ran
# spotify_now_playing) are untouched.
_MUSIC_CLAIM_RES = [re.compile(p, re.IGNORECASE) for p in [
    r"\b(?:is|'s|\u2019s|are)\s+(?:now\s+|up\s+and\s+|currently\s+|already\s+)?"
    r"playing\b",
    r"\bnow\s+playing\b",
    r"\bplaying\b[^.!?\n]{0,16}\bon\b",
    r"\bspinning\b",
    r"\bqueued\b",
    r"\bstarts?\b[^.!?\n]{0,24}\bafter\b",
    r"\bup\s+next\b",
    r"\bdrop(?:s|ping)?\b[^.!?\n]{0,12}\bon\b",
    r"\bfir(?:e|ing)\b[^.!?\n]{0,12}\bup\b",
]]
_CLAIM_RES = _CLAIM_RES + _MUSIC_CLAIM_RES


def claims_music_action(reply: str) -> bool:
    """True when a final reply claims MUSIC specifically is playing /
    queued / started ('is now playing', 'spinning', 'queued up', 'up
    next', 'firing it up'…). Already part of ``claims_completed_action``;
    exposed separately for tests and logging."""
    text = str(reply or "")
    return any(p.search(text) for p in _MUSIC_CLAIM_RES)


# ── refusal guard ───────────────────────────────────────────────────────────
#
# The claimed-action guard above catches the past-tense lie; this one
# catches the shrug (live case: 'Switch to Workspace 4.' -> "the tool
# reports the switch, yet your screen clearly isn't following it, and I have
# no way to actually press Super+4"). A reply that REFUSES a request the hub
# could serve with an OFFERED tool gets the same single re-run: she has a
# tool for this and must call it, not ask the owner to press keys.
# Checking whether a matching tool was actually offered is the server's job
# (detect_action_request_kind + the offered-name list).

_REFUSAL_RES = [re.compile(p, re.IGNORECASE) for p in [
    r"\bi\s+(?:can'?t|can\u2019t|cannot|ca(?:n)?['\u2019]t)\b",
    r"\bi(?:\s*['\u2019]m|\s+am)\s+(?:not\s+able|unable)\b",
    r"\b(?:there(?:['\u2019]?s|\s+is)\s+|i\s+have\s+|have\s+)no\s+way\s+to\b",
    # "press Super+4", "press the Super key", "pressing Super 4"
    r"\bpress(?:es|ing|ed)?\b[^.!?\n]{0,14}\bsuper\b",
    r"\bsuper\s*(?:key\s*)?\+",
    r"you(?:'ll|\u2019ll|\s+will)\s+(?:just\s+)?(?:have\s+to|need\s+to)\s+press\b",
]]

REFUSAL_NUDGE = ("You have a tool for this; call it instead of refusing.")


def refuses_tool_backed_action(reply: str) -> bool:
    """True when a final reply REFUSES to act ('I can't…', 'I'm unable to',
    'there's no way to', 'press Super+4', 'you'll have to press…'). The
    server fires only when the user message was an imperative action request
    AND a matching tool was offered but not called."""
    text = str(reply or "")
    return any(p.search(text) for p in _REFUSAL_RES)


# ── workspace-switch pre-act matcher ────────────────────────────────────────
#
# The weather pre-fetch, but for the owner's most common desktop command.
# Conservative imperative matcher: "switch to workspace 4", "go to desktop
# 2", "change to virtual desktop 3", "switch to workspace gaming", "switch
# to the coding desktop", each with an optional "on|to the <screen> screen"
# (the desktop tool maps position words / descriptions itself,
# docs/DESKTOP_SENSE.md). Questions ABOUT switching, past mentions and
# vague targets ("switch to the other desktop") never match. The bare
# "switch to 4" counts ONLY when the previous assistant turn in this
# persona chat called switch_workspace — otherwise the number could be
# anything. The server performs the switch itself through the client-tool
# channel and injects the result (server.py, docs/API.md "Workspace
# pre-act").

_WS_SOFTENER = (r"(?:so|then|now|please|pls|just|quickly|try\s+to"
                r"|go\s+ahead\s+and|could\s+you\s+please|could\s+you"
                r"|can\s+you\s+please|can\s+you|would\s+you|will\s+you)")
_WS_VERBS = (r"(?:switch\w*|change\w*|move\w*|go(?:es)?|jump\w*|shift\w*"
             r"|flick\w*)")
_WS_GATE = re.compile(
    rf"^\s*(?:{_WS_SOFTENER}\s+)?{_WS_VERBS}\b", re.IGNORECASE)
_WS_GATE_POLITE = re.compile(
    rf"\b(?:(?:could|can|would|will)\s+you\s+(?:please\s+|just\s+|also\s+)?"
    rf"|i\s+(?:want|need|would\s+like)\s+you\s+to\s+(?:please\s+|just\s+)?)"
    rf"{_WS_VERBS}\b", re.IGNORECASE)

# "... on|to the <screen> screen" -> the tool's monitor argument
_WS_MONITOR = re.compile(
    r"\b(?:on|to|in)\s+the\s+([a-z][a-z0-9 .'-]{0,30}?)\s+screen\b",
    re.IGNORECASE)
# "switch to [the] [virtual] workspace|desktop|ws [#]4|<name>" — target
# AFTER the keyword
_WS_KW_VALUE = re.compile(
    r"\b(?:to|onto|over\s+to)\s+(?:the\s+|my\s+|your\s+)?"
    r"(?:virtual\s+)?(?:workspace|desktop|ws)\b\s*#?\s*"
    r"(?P<value>\d{1,2}|[a-z][a-z0-9_-]{0,30})?", re.IGNORECASE)
# "switch to the coding desktop" — target BEFORE the keyword
_WS_VALUE_KW = re.compile(
    r"\b(?:to|onto|over\s+to)\s+(?:the\s+|my\s+|your\s+)"
    r"(?P<value>[a-z][a-z0-9 -]{1,30}?)\s+(?:virtual\s+)?"
    r"(?:workspace|desktop)\b", re.IGNORECASE)
# "switch to #5" — the hash IS the workspace marker, no keyword needed
_WS_HASH = re.compile(
    r"\b(?:to|onto|over\s+to)\s+#\s*(?P<num>\d{1,2})\b", re.IGNORECASE)
# "switch workspace to 4" — keyword BEFORE the verb phrase, number after it
_WS_KW_TO = re.compile(
    r"\b(?:workspace|desktop)\b[^.!?\n]{0,10}?\b(?:to|onto)\s+#?"
    r"(?P<num>\d{1,2})\b", re.IGNORECASE)
# bare "switch to 4" (no keyword anywhere) — only after a switch_workspace
# turn (prev_switch)
_WS_BARE = re.compile(
    r"\b(?:to|onto|over\s+to)\s+(?:the\s+)?(?:number\s+)?(?P<num>\d{1,2})\b",
    re.IGNORECASE)
# targets the tool cannot act on by name: deixis, not a workspace name
_WS_STOP = {"other", "previous", "next", "last", "same", "new", "empty",
            "current", "here", "there", "top", "bottom", "left", "right",
            "overview", "own", "main",
            # Whisper homophones are numbers after the keyword, never names
            "won", "too", "for", "ate"}

# ── what Whisper actually hears: words for workspace numbers ───────────────
#
# The live bug: 'And switch to workspace one.' matched nothing — the gate
# wanted the verb at position 0 and the target wanted digits. One shared
# normalisation feeds BOTH the pre-act matcher and the claimed-action guard
# (detect_action_request_kind), so a phrasing can never slip through one and
# not the other.

_WS_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
             "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
             "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
             "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
             "twenty": 20}
_WS_ORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
            "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
            "eleventh": 11, "twelfth": 12, "thirteenth": 13, "fourteenth": 14,
            "fifteenth": 15, "sixteenth": 16, "seventeenth": 17,
            "eighteenth": 18, "nineteenth": 19, "twentieth": 20}
# Whisper homophones count ONLY directly after the workspace/desktop keyword
# and only at the END of the ask ("switch to desktop to" = desktop 2);
# elsewhere "to"/"for" are ordinary prepositions.
_WS_HOMOPHONES = {"won": 1, "to": 2, "too": 2, "for": 4, "ate": 8}

# leading fillers/conjunctions the owner (and Whisper) put before the ask
_WS_FILLER = re.compile(
    r"^(?:and|but|also|so|then|now|ok|okay|alright|right|yeah|yes|anyway"
    r"|basically|anyhow|please|pls|just|hey|hi|hello|um|uh|erm|look|listen)"
    r"[,\s]+", re.IGNORECASE)
# polite openers when they lead (the gates handle them mid-message)
_WS_POLITE = re.compile(
    r"^(?:could|can|would|will)\s+you\s+(?:please\s+|just\s+|also\s+)?",
    re.IGNORECASE)
# one-word vocative ("Furina, switch…"); multi-word names ride on the
# vocative_names parameter below
_WS_VOCATIVE = re.compile(r"^[\w'-]+\s*[!,]\s+")
# trailing softeners after the target
_WS_TAIL = re.compile(
    r"[,\s]+(?:please|pls|now|for\s+me|thanks|thank\s+you|cheers|ta)"
    r"[,\s]*[?!.]*\s*$", re.IGNORECASE)

# "<keyword> <number word>" -> "<keyword> <digit>" ("workspace one" -> 1)
_WS_KW_WORD = re.compile(
    r"\b(?P<kw>workspace|desktop|ws)\b(?P<sep>\s*(?:number\s+)?#?\s*)"
    r"(?P<w>[a-zA-Z]+)\b")
# same for a Whisper homophone, but only when it ENDS the ask
_WS_KW_HOMO = re.compile(
    r"\b(?P<kw>workspace|desktop|ws)(?P<sep>\s*(?:number\s+)?#?\s*)"
    r"(?P<w>won|to|too|for|ate)\b[\s]*[!?.]*\s*$", re.IGNORECASE)
# "switch to the first workspace" -> "switch to workspace 1"
_WS_ORD_BEFORE = re.compile(
    r"\b(?P<pre>to|onto|over\s+to)\s+(?:the\s+|my\s+|our\s+|your\s+)?"
    r"(?P<w>first|second|third|fourth|fifth|sixth|seventh|eighth|ninth"
    r"|tenth|eleventh|twelfth|thirteenth|fourteenth|fifteenth|sixteenth"
    r"|seventeenth|eighteenth|nineteenth|twentieth)\s+"
    r"(?P<kw>virtual\s+workspace|virtual\s+desktop|workspace|desktop)\b",
    re.IGNORECASE)


def _kw_word_sub(word_map):
    def sub(m):
        n = word_map.get(m.group("w").lower())
        return f"{m.group('kw')}{m.group('sep')}{n}" if n else m.group(0)
    return sub


def normalize_workspace_text(text: str,
                             vocative_names=()) -> str:
    """Strip leading fillers/conjunctions/polite openers/vocatives and
    trailing softeners, then rewrite word-form workspace targets to digits
    ('workspace one' -> 'workspace 1', 'the third desktop' -> 'desktop 3',
    the Whisper homophones 'won/to/too/for/ate' directly after the keyword
    and only at the end of the ask). Shared by the workspace pre-act and
    the action-request guard so both see the same normalised ask.
    `vocative_names` strips a leading persona-name vocative ('Furina …')."""
    t = str(text or "").strip()
    names = [re.escape(str(n).strip()) for n in vocative_names or ()
             if str(n).strip()]
    name_re = (re.compile(r"^(?:hey\s+|hi\s+|ok\s+|so\s+)?"
                          r"(?:" + "|".join(names) + r")\s*[!,]?\s+",
                          re.IGNORECASE) if names else None)
    for _ in range(8):
        t2 = _WS_FILLER.sub("", t, count=1)
        t2 = _WS_POLITE.sub("", t2, count=1)
        if name_re is not None:
            t2 = name_re.sub("", t2, count=1)
        t2 = _WS_VOCATIVE.sub("", t2, count=1)
        t2 = _WS_TAIL.sub("", t2)
        if t2 == t:
            break
        t = t2.strip()
    t = _WS_KW_HOMO.sub(_kw_word_sub(_WS_HOMOPHONES), t)
    t = _WS_KW_WORD.sub(_kw_word_sub(_WS_WORDS | _WS_ORDS), t)
    t = _WS_ORD_BEFORE.sub(
        lambda m: (f"{m.group('pre')} {m.group('kw')} "
                   f"{_WS_ORDS[m.group('w').lower()]}"), t)
    return t



def detect_workspace_switch_request(text: str,
                                    prev_switch: bool = False,
                                    vocative_names=()) -> dict | None:
    """The workspace switch the USER message imperatively asks for, or None.

    Returns a dict {"workspace": <target for the tool>, "monitor": str or
    None}: a number ("4"; number words, ordinals and the Whisper homophones
    are normalised to digits) or a workspace name ("gaming"); monitor
    carries the "on the <screen> screen" phrase verbatim for the tool to
    resolve. Leading fillers/conjunctions ("And switch…"), polite openers
    and vocatives (`vocative_names`, plus any "Name," prefix) and trailing
    "please/now/for me" are normalised away first. Conservative: questions
    about switching, past mentions, vague targets ("the other desktop") and
    the bare "switch to N" WITHOUT a prior switch_workspace turn never
    match.
    """
    raw = str(text or "").strip()
    if not raw or _REQUEST_NEGATIVES.search(raw):
        return None
    norm = normalize_workspace_text(raw, vocative_names)
    if not norm or _REQUEST_NEGATIVES.search(norm):
        return None
    if not (_WS_GATE.match(norm) or _WS_GATE.match(raw)
            or _WS_GATE_POLITE.search(norm)):
        return None
    monitor = None
    m = _WS_MONITOR.search(norm)
    if m:
        monitor = re.sub(r"\s+", " ", m.group(1)).strip(" ,.'\"") or None
        norm = (norm[:m.start()] + " " + norm[m.end():])
    m = _WS_KW_VALUE.search(norm)
    if m:
        value = (m.group("value") or "").strip()
        if not value or value.lower() in _WS_STOP:
            return None
        return {"workspace": value, "monitor": monitor}
    m = _WS_VALUE_KW.search(norm)
    if m:
        value = re.sub(r"\s+", " ", m.group("value")).strip(" ,.'\"")
        if not value or value.lower() in _WS_STOP:
            return None
        return {"workspace": value, "monitor": monitor}
    m = _WS_HASH.search(norm)
    if m:
        return {"workspace": m.group("num"), "monitor": monitor}
    m = _WS_KW_TO.search(norm)
    if m:
        return {"workspace": m.group("num"), "monitor": monitor}
    if prev_switch:
        m = _WS_BARE.search(norm)
        if m:
            return {"workspace": m.group("num"), "monitor": monitor}
    return None


# ── repeat-request matcher ─────────────────────────────────────────────────
#
# "Try that again." after a workspace switch means: run the SAME switch
# again. The whole message must be the repeat ask (optionally with leading
# fillers and trailing punctuation), so "say that again" (text) or "open
# firefox again" never match; the server additionally requires that the
# previous assistant turn actually switched a workspace, and replays the
# args stored in that turn's tools_used entry.

_WS_REPEAT = re.compile(
    r"^(?:(?:and|so|then|now|ok|okay|just|please|pls)[,\s]+)*"
    r"(?:tr(?:y|ied)\s+(?:to\s+)?(?:do\s+|run\s+|switch\s+)?"
    r"(?:that|this|it)?\s*again"
    r"|again|(?:do|run|switch|move)\s+(?:that|this|it)\s+again"
    r"|once\s+more(?:\s+please)?|one\s+more\s+time"
    r"|redo(?:\s+(?:that|this|it))?|re[\s-]?try(?:\s+(?:that|this|it))?)"
    r"(?:\s+(?:please|pls))?[,.!\s]*$", re.IGNORECASE)


def detect_repeat_request(text: str) -> bool:
    """True when the WHOLE message is a bare repeat ask ('try that again',
    'again', 'do it again', 'once more', 'try again', 'retry', 'one more
    time', …). The server re-runs the last workspace pre-act with the same
    args only when the previous assistant turn switched a workspace."""
    return bool(_WS_REPEAT.match(str(text or "").strip()))


# ── retry-after-failure follow-up matcher ──────────────────────────────────
#
# The live case (2026-11-18): spotify_play failed with 'no Spotify Connect
# device named "Riko" is online', the owner started the player and said
# 'I've started the player, do it here please.' — she FABRICATED the success
# instead of re-running the call. When the previous assistant turn's
# tools_used carries a FAILED call (its trace entry has an `error` — set by
# hub/toolloop.py) and the whole message is an acknowledge-the-blocker
# clause plus a short do-it-again ask, the hub replays that call itself with
# the stored args (the incident's 'do it here' retargets the device). The
# WHOLE message must be the follow-up, so new asks ('play something else',
# 'open firefox') never match; deferred ('later', 'in five minutes') does
# not either. Returns {"device": None | "default" | "<name word>"}:
# 'here'/'on the desktop' = "default" (the fixed desktop player),
# 'on the House' = the name word for the server to match against known
# devices.

_RETRY_FILLER = (r"(?:(?:and|so|then|now|ok|okay|alright|right|yeah|yes"
                 r"|well|sure|great|cool|perfect|fine|good|understood"
                 r"|anyway|um|uh|erm|nice)[,.\s]+)*")
# the blocker-resolved clause: 'I've started the player', 'it's on now',
# 'the player is back up' — optional, followed by a comma/pause
_RETRY_ACK = (r"(?:(?:i(?:'ve|\u2019ve|\s+have|\s+just)?\s+(?:just\s+|back\s+)?"
              r"(?:started|launched|opened|booted|restarted|reconnected"
              r"|rebooted|fixed|turned|switched|woke|woken|spun)"
              r"[\w'\u2019\s-]{0,24}"
              r"|(?:the\s+|our\s+|your\s+|my\s+)?(?:player|app|desktop"
              r"|computer|machine|pc|spotify|speaker|box)[\w'\u2019\s-]{0,16}"
              r"(?:is|\u2019s|\s+is)\s+(?:now\s+|back\s+|all\s+|finally\s+)?"
              r"(?:on|up|online|started|running|ready|back|awake)"
              r"|it(?:'s|\u2019s|\s+is|\s+was)?\s+(?:now\s+|back\s+|all\s+)?"
              r"(?:on|up|online|started|ready|back)(?:\s+now)?))"
              r"\s*[,;]?\s*(?:(?:and|so)\s+)?")
# the do-it-again ask
_RETRY_ASK = (r"(?:go\s+ahead(?:\s+and\s+do\s+it)?|go\s+on|do\s+(?:it|that"
              r"|this|so)(?:\s+again)?|try\s+(?:to\s+)?(?:do\s+|run\s+|play\s+)?"
              r"(?:it|that|this|again)(?:\s+again)?|have\s+another\s+go"
              r"|give\s+it\s+another\s+(?:try|go)|run\s+(?:it|that)\s+again"
              r"|again|once\s+more(?:\s+please)?|one\s+more\s+time"
              r"|re[\s-]?try(?:\s+(?:that|it|this|again))?|same\s+again"
              r"|play\s+it(?:\s+again)?|put\s+it(?:\s+on)?|start\s+it(?:\s+again)?"
              r"|fire\s+it\s+up)")
# the optional place: 'here' names no device; 'on the <word>' carries one.
# The dev branch may start the message ('on the desktop please'), the
# 'here' branch always follows the ask.
_RETRY_LOC = (r"(?:\s+(?P<here>(?:right\s+)?here)\b"
              r"|[\s,;]*(?:in|on)\s+(?:the|my|this|our|your)\s+"
              r"(?P<dev>[a-z][\w'-]{1,19}))")
_RETRY_TAIL = r"(?:\s+(?:please|pls|now|for\s+me|then|babe))?"
# a deferred ask is not 'do it now'
_RETRY_NOT = re.compile(
    r"\b(?:later|tonight|tomorrow|afterwards|eventually|again\s+in"
    r"|in\s+\w+\s+(?:minutes?|hours?|secs?|seconds?))\b", re.IGNORECASE)

_RETRY_FOLLOWUP = re.compile(
    r"^\s*" + _RETRY_FILLER + r"(?:" + _RETRY_ACK + r")?"
    r"(?:(?P<ask>" + _RETRY_ASK + r")\s*)?"
    r"(?:\s+(?:now|right\s+away|please)\b)?"       # 'do it now on the X'
    r"(?P<loc>" + _RETRY_LOC + r")?"
    + _RETRY_TAIL + r"[,.!?\s]*$", re.IGNORECASE)

# place words that mean the fixed desktop player, not a named device
_RETRY_DEFAULT_DEV = {"desktop", "pc", "machine", "computer", "speaker",
                      "speakers", "room", "riko", "house-desktop"}


def detect_retry_followup(text: str) -> dict | None:
    """{'device': None | 'default' | '<name word>'} when the WHOLE message
    is a retry-after-failure follow-up ('I've started the player, do it
    here please', 'it's on now, try again', 'ok do it now', 'go ahead',
    'try that again', 'on the desktop please', 'do it here'), or None. The
    server fires only when the previous assistant turn's tools_used holds a
    failed call ('error' set); bare 'here' alone is never enough."""
    m = _RETRY_FOLLOWUP.match(str(text or "").strip())
    if not m or _RETRY_NOT.search(str(text or "")):
        return None
    ask = m.group("ask")
    dev = (m.group("dev") or "").lower()
    here = bool(m.group("here"))
    if not ask and not dev:
        return None                      # bare 'here' is not an ask
    device = None
    if dev and dev not in _RETRY_DEFAULT_DEV:
        device = dev
    elif dev or here:
        device = "default"
    return {"device": device}


def retry_replay_block(tool: str, label: str, result_line: str = "",
                       error: str = "") -> str:
    """The system-message block carrying the hub's own replay of the last
    failed call: the real result line the tool produced, or the real error
    when it failed again. She must describe THIS, nothing else."""
    if error:
        return ("The owner asked you to retry the action that failed last "
                f"turn and the hub replayed it for you ({label}). It "
                "failed again: " + str(error) + ". Tell the owner plainly "
                "and in character what failed; never claim the action "
                f"succeeded, and do not call {tool} again for this.")
    return ("The owner asked you to retry the action that failed last turn "
            f"and the hub replayed it for you ({label}). Real result: "
            + str(result_line) + ". Base your reply on this exact result "
            "and nothing else; do not call " + str(tool) + " again for "
            "this request.")


# ── workspace-complaint matcher ────────────────────────────────────────────
#
# The owner says the switch did not show ("Unfortunately, it isn't."). The
# hub then READS the real desktop state (desktop_monitors / desktop_focused)
# and injects it — it never re-switches behind his back, and she must report
# what the read actually says. The server fires this only when the previous
# assistant turn switched a workspace, which keeps the phrasing list safe.

_COMPLAINT_RES = [re.compile(p, re.IGNORECASE) for p in [
    r"\bit(?:'s|\u2019s|\s+is|\s+was)?\s*(?:really\s+|actually\s+)?"
    r"(?:not|n[\u2019']?t)\b",
    r"\bit\s+did(?:n[\u2019']?t|\s+not)\b",
    r"\bnothing\s+(?:happened|changed|moved|showed|appeared)",
    r"\bstill\s+(?:on|in|at|seeing|showing|looking\s+like)\b",
    r"\b(?:didn[\u2019']?t|didn\s+not|never|hasn[\u2019']?t|has\s+not)"
    r"\s+(?:switch|change|move|work|show|help)\b",
    r"\bno[,.\s]+(?:it\s+)?did(?:n[\u2019']?t|\s+not)\b",
    r"\bnot\s+(?:showing|visible|working|up)\b",
    r"\b(?:looks?|seems?)\s+(?:the\s+same|no\s+different|unchanged)\b",
]]


def detect_workspace_complaint(text: str) -> bool:
    """True when the message says the last action did not happen ('it
    isn't', 'it didn't', 'nothing happened', "it's not showing", 'still
    on', "didn't switch", 'no it didn't', …). Checked by the server only
    when the previous assistant turn switched a workspace."""
    t = str(text or "").strip()
    return bool(t) and any(p.search(t) for p in _COMPLAINT_RES)


# ── hallucinated-tool-talk guard ───────────────────────────────────────────
#
# Live case: no tool ran, yet "my tools insist workspace 1 is showing".
# A zero-tool-call reply that CITES tool evidence gets the same single
# re-run as the promise/claim/refusal guards (shared cap): either call the
# tool or say she doesn't know.

_TOOL_TALK_RES = [re.compile(p, re.IGNORECASE) for p in [
    r"\bmy\s+tools?\b",
    r"\b(?:the|this|your|all\s+my)\s+tools?\b[^.!?\n]{0,20}"
    r"\b(?:says?|said|insists?|confirms?|reports?|tells?)\b",
    r"\b(?:hyprland|hyprctl|swaymsg|kwin|the\s+compositor|the\s+desktop"
    r"|the\s+monitor)\b[^.!?\n]{0,20}\b(?:says?|said|insists?|confirms?"
    r"|reports?)\b",
    r"\bit\s+confirms?\b",
    r"\baccording\s+to\s+the\s+(?:desktop|tool|tools|compositor|hyprland)\b",
]]

TOOL_TALK_NUDGE = ("You called no tool this turn; don't cite tool results "
                   "you didn't get. Call the tool or say you don't know.")


def claims_tool_evidence(reply: str) -> bool:
    """True when a final reply cites tool evidence ('my tools insist…',
    'the tool says…', 'Hyprland confirms', 'it confirms', 'according to the
    desktop'…). Checked by the server only on turns that made no tool call
    while tools were offered."""
    text = str(reply or "")
    return any(p.search(text) for p in _TOOL_TALK_RES)


def workspace_switch_block(workspace: str, monitor: str | None,
                           payload=None, error: str = "") -> str:
    """The system-prompt block carrying the hub's own pre-acted switch:
    the success result, or the error when the client tool failed."""
    where = f"workspace {workspace}"
    if monitor:
        where += f" on the {monitor} screen"
    if error:
        return (f"The hub tried to switch the owner's screen to {where} "
                "via the desktop tool and it failed: " + str(error)
                + ". Tell the owner what failed, briefly and in character. "
                  "Do not call switch_workspace again for this request.")
    return (f"You just switched the owner's screen to {where} via the "
            "desktop tool. Result: "
            + json.dumps(payload, ensure_ascii=False, default=str)
            + ". Confirm briefly in character; if the result is an error, "
              "say what failed. Do not call switch_workspace again for "
              "this request.")


def workspace_state_block(payload, error: str = "") -> str:
    """The system-prompt block for a complaint-driven state read: the owner
    says the last switch did not show, so the hub read the live desktop
    state. She reports the read honestly; the hub never re-switches here."""
    if error:
        return ("The owner says the workspace switch did not show, and the "
                "hub could not read the desktop state: " + str(error)
                + ". Say plainly that you could not check the screen right "
                  "now; do not claim any result, and offer to retry. Never "
                  "claim a tool result you didn't receive.")
    return ("The owner says the switch didn't show. Current state from the "
            "desktop: "
            + json.dumps(payload, ensure_ascii=False, default=str,
                         separators=(",", ":"))
            + ". Report this honestly; if it differs from what you claimed, "
              "apologise and offer to retry. Never claim a tool result you "
              "didn't receive.")

# ── read-aloud matchers (docs/READ_ALOUD.md) ────────────────────────────────
#
# Two conservative matchers feed the hub reading pre-act, the action-request
# kind for the claim/refusal guards, and the claimed/promised-action vocab:
#
#   detect_reading_control — imperative READING CONTROL commands over an
#     already-running session: pause / resume / stop, skip / back a
#     paragraph, next / previous chapter, "go to chapter N", "where are we
#     (in the book)". The message must BE the command (after normalising
#     fillers/vocatives/softeners) — "pause the movie", "stop talking",
#     "did you pause it" and "I read a book yesterday" never match. The
#     question-shaped "where are we in the book" is the one accepted
#     question (it asks for a read, not an action), and it must name the
#     book/chapter/reading so "where are we going with this" stays out.
#
#   detect_reading_start — imperative START asks: "read me X", "read out
#     X", "read aloud X", "read X to me", "read ~/Books/dune.epub",
#     "read the file open in Kate", "carry on with my book", "continue
#     reading Dune", each optionally with "chapter three" / "from the
#     start". Questions and past mentions never match ("what are you
#     reading?", "I read a book yesterday").
#
# Whisper normalisation rides on normalize_workspace_text (fillers,
# vocatives like "Okay Furina,", polite openers, trailing "please/now"),
# plus chapter number words ("chapter three" -> "chapter 3",
# "twenty-second" -> 22). Timer-fired turns are skipped by the server.

_RD_NUM_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
                "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_RD_NUM_ONES = dict(_WS_WORDS)
_RD_NUM_ONES.update(_WS_ORDS)


def _reading_number_word(text: str) -> int | None:
    """Parse an English number (<= 99) from words: 'three' -> 3,
    'twenty-second' / 'twenty two' -> 22, 'fifteenth' -> 15."""
    t = re.sub(r"[-\s]+and[-\s]+", " ", str(text or "").strip().lower())
    t = re.sub(r"[-\s]+", " ", t)
    if not t:
        return None
    if t.isdigit():
        n = int(t)
        return n if 1 <= n <= 999 else None
    tens = 0
    if " " in t:
        first, second = t.split(" ", 1)
        if first in _RD_NUM_TENS:
            tens = _RD_NUM_TENS[first]
            t = second
    n = _RD_NUM_ONES.get(t)
    if n is None:
        return None
    total = tens + n
    return total if 1 <= total <= 999 else None


_RD_CHAP_WORD = re.compile(
    r"\b(?P<kw>chapter|chap|part)(?P<sep>\s*(?:number\s+|#|no\.)?\s+)"
    r"(?P<w>[a-z]+(?:[-\s]+(?:one|two|three|four|five|six|seven|eight|nine"
    r"|second|third|fourth|fifth|sixth|seventh|eighth|ninth))?)\b",
    re.IGNORECASE)
_RD_CHAP_ORD = re.compile(
    r"\b(?P<pre>to|onto|the)\s+(?:the\s+)?(?P<w>first|second|third|fourth"
    r"|fifth|sixth|seventh|eighth|ninth|tenth)\s+(?P<kw>chapter)\b",
    re.IGNORECASE)


def normalize_reading_text(text: str, vocative_names=()) -> str:
    """Whisper-style normalisation for the reading matchers: trailing
    softeners come off FIRST (normalize_workspace_text swallows a leading
    command word in 'pause, please' — it reads everything before the last
    comma as filler), then the shared filler/vocative/polite strip, then
    chapter number words rewritten to digits ('chapter three' ->
    'chapter 3', 'the third chapter' -> 'chapter 3')."""
    raw = str(text or "")
    soft = raw
    prev = None
    while prev != soft:
        prev = soft
        soft = re.sub(r"[,;.!?\s]+$", "", soft)
        soft = re.sub(r"\b(?:please|kindly|now|aloud|out\s+loud|to\s+me"
                      r"|for\s+me)$", "", soft, flags=re.IGNORECASE).strip()
    t = normalize_workspace_text(soft, vocative_names)
    if not t.strip():
        t = normalize_workspace_text(raw, vocative_names)

    def chap_sub(m):
        n = _reading_number_word(m.group("w"))
        return f"{m.group('kw')} {n}" if n else m.group(0)

    t = _RD_CHAP_WORD.sub(chap_sub, t)
    t = _RD_CHAP_ORD.sub(
        lambda m: f"{m.group('pre')} {_WS_ORDS[m.group('w').lower()]} "
                  f"{m.group('kw')}", t)
    return t


_RD_CHAP_NUM = re.compile(
    r"\b(?:chapter|chap|part)\b\s*(?:no\.?\s*|#)?\s*(\d{1,3})\b",
    re.IGNORECASE)

# exact-message controls (checked on the normalised text, end-anchored)
_RD_CONTROLS = [
    ("pause", re.compile(
        r"^(?:pause(?:\s+it|\s+(?:the|my|our)\s+(?:book|reading|chapter"
        r"|story|audiobook|narration))?|hold\s+(?:the|my)\s+book)$",
        re.IGNORECASE)),
    ("stop", re.compile(
        r"^(?:stop\s+(?:the|my|our)\s+(?:book|reading|story|audiobook"
        r"|narration|reading\s+aloud)|stop\s+reading|end\s+(?:the|my)\s+"
        r"(?:book|reading))$", re.IGNORECASE)),
    ("resume", re.compile(
        r"^(?:resume(?:\s+it|\s+(?:the|my)\s+(?:book|reading))?"
        r"|\s*resume\s+reading|continue\s+reading(?:\s+it)?"
        r"|carry\s+on\s+reading|carry\s+on\s+with\s+(?:the|my)\s+(?:book|reading)"
        r"|keep\s+reading|go\s+on\s+reading|pick\s+it\s+back\s+up"
        r"|resume\s+where\s+we\s+left\s+off)$", re.IGNORECASE)),
    ("next_paragraph", re.compile(
        r"^(?:next\s+paragraph|skip\s+(?:the|this|a)?\s*paragraph"
        r"|skip\s+(?:ahead|forward)|paragraph)\s*$", re.IGNORECASE)),
    ("previous_paragraph", re.compile(
        r"^(?:previous\s+paragraph|last\s+paragraph"
        r"|back\s+(?:up\s+)?(?:a|one)\s+paragraph"
        r"|go\s+back\s+a\s+paragraph)$", re.IGNORECASE)),
    ("next_chapter", re.compile(
        r"^(?:next\s+chapter|skip\s+to\s+(?:the\s+)?next\s+chapter"
        r"|skip\s+(?:this|the|my|a|one)?\s*chapter"
        r"|advance\s+(?:the\s+)?chapter|chapter\s+forward)$",
        re.IGNORECASE)),
    ("previous_chapter", re.compile(
        r"^(?:previous\s+chapter|last\s+chapter|back\s+(?:a|one)\s+chapter"
        r"|go\s+back\s+a\s+chapter)$", re.IGNORECASE)),
]
_RD_GOTO = re.compile(
    r"^(?:(?:go|jump|skip|head|move|advance|open|start|play)\b"
    r"[^.!?]{0,14}?\bchapter\b\s*(?:no\.?\s*|#)?\s*(?P<n>\d{1,3})"
    r"|chapter\s*(?:no\.?\s*|#)?\s*(?P<bare>\d{1,3}))[^.!?]*$",
    re.IGNORECASE)
# "where are we (in the book)" — the one question-shaped control: cue +
# first-person subject + a reading noun, in any order
_RD_WHERE_CUE = re.compile(
    r"\b(?:where|how\s+far|how\s+much|what\s+(?:chapter|page|position"
    r"|percentage))\b", re.IGNORECASE)
_RD_WHERE_SUBJ = re.compile(r"\b(?:we|i|we're|we\s+are|am\s+i)\b",
                            re.IGNORECASE)
_RD_BOOK_NOUN = re.compile(
    r"\b(?:book|chapter|reading|read|story|audiobook|narration|document"
    r"|novel|paper|article|note)\b", re.IGNORECASE)


def detect_reading_control(text: str, vocative_names=()) -> dict | None:
    """The reading CONTROL the message imperatively asks for (or None):
    {action: pause|resume|stop|next_paragraph|previous_paragraph|
    next_chapter|previous_chapter|goto_chapter|where, chapter: int|None}.
    Conservative: the WHOLE normalised message must be the command;
    questions and past mentions never match (the 'where are we' form is
    the exception and must name the book)."""
    raw = str(text or "").strip()
    if not raw:
        return None
    norm = normalize_reading_text(raw, vocative_names).strip()
    if not norm:
        return None
    if (_RD_WHERE_CUE.search(norm) and _RD_WHERE_SUBJ.search(norm)
            and _RD_BOOK_NOUN.search(norm)
            and not re.search(r"\b(?:read|reading)\s+(?:me|it|the|you)\b",
                              norm, re.IGNORECASE)):
        return {"action": "where", "chapter": None}
    if _REQUEST_NEGATIVES.search(raw) or _REQUEST_NEGATIVES.search(norm):
        return None
    for action, res in _RD_CONTROLS:
        if res.match(norm):
            return {"action": action, "chapter": None}
    m = _RD_GOTO.match(norm)
    if m:
        n = m.group("n") or m.group("bare")
        try:
            return {"action": "goto_chapter", "chapter": max(1, int(n))}
        except ValueError:
            return None
    return None


# Review R1 finding 1: a control phrase without a reading noun ('Pause.',
# 'resume it', 'skip ahead') is ambiguous with music/other domains — the
# server pre-acts it only over a live reading session (hub.reading.
# control_gate_ok + the store's newest bookmark). Phrases that name the
# object ('pause the book', 'next chapter') always pre-act.
_RD_CONTROL_NOUN = re.compile(
    r"\b(?:reading|read|book|books|chapter|chap|part|paragraph|story"
    r"|stories|narration|audiobook|novel|document|article|page)\b",
    re.IGNORECASE)


def reading_control_has_noun(text: str, vocative_names=()) -> bool:
    """True when the control phrase names a reading object explicitly
    ('pause the book', 'skip this chapter'); False for bare verbs
    ('Pause.', 'resume it', 'skip ahead')."""
    return bool(_RD_CONTROL_NOUN.search(
        normalize_reading_text(text, vocative_names)))


# start gate: the verb leads the normalised message
_RD_START_GATE = re.compile(
    r"^(?:read|narrate|recite|carry\s+on\s+with|continue\s+reading"
    r"|keep\s+reading|resume\s+(?:my|the)\s+(?:book|reading)"
    r"|pick\s+up\s+(?:my|the)\s+(?:book|reading))\b", re.IGNORECASE)
_RD_PATH = re.compile(
    r"(?:^|(?<=\s))((?:~|/)[^\s'\"`]+?\.(?:txt|md|markdown|epub|docx|odt"
    r"|rtf|html?|pdf|doc))\b", re.IGNORECASE)
_RD_KATE = re.compile(
    r"\bkate\b[^.!?]{0,20}\b(?:open|opened|file|document|tab|editor|current"
    r"|active)\b|\b(?:file|document|tab)\b[^.!?]{0,16}\bin\s+kate\b",
    re.IGNORECASE)
_RD_FROM_START = re.compile(
    r"\bfrom\s+(?:the\s+)?(?:start|beginning)|from\s+scratch"
    r"|\bagain\s+from\b", re.IGNORECASE)
# the read verb needs an object word after it ('read me Dune', 'read it
# to me'); bare 'read!' or 'stop and read' noise stays out
_RD_HAS_OBJECT = re.compile(
    r"^(?:read|narrate|recite)\b\s+(?:me\b|out\b|aloud\b|it\b|the\b|my\b"
    r"|this\b|that\b|that\s+one\b|~/|/|[\w'\u2018\u201c\"(])",
    re.IGNORECASE)
# objects that are plainly not reading asks
_RD_NOT_OBJECT = re.compile(
    r"\bread\b\s+(?:me\s+)?(?:the\s+)?(?:room|the\s+riot|the\s+rules?\b"
    r"|the\s+rest\s+of\s+(?:my\s+life|the\s+riot)|him|her|them|my\s+mind"
    r"|my\s+lips|between\s+the\s+lines|the\s+news\s+aloud\s+later"
    r"|the\s+weather)\b", re.IGNORECASE)


# future/conditional asks belong to timers or chat, not a pre-act now
_RD_FUTURE = re.compile(
    r"\b(?:tomorrow|tonight|later|afterwards?\b|after\b|before\b|when\b"
    r"|if\b|next\s+(?:week|month|time|year)|in\s+\d+\s*(?:min|hour|day"
    r"|week))\b", re.IGNORECASE)

# Review R1 finding 2: generic creative asks — "Read me a story", "read me
# something nice" — she makes those up herself; a bare read verb + article
# + creative noun with NO title/path/note/file/chapter cue is chat, not a
# read-aloud session. Full-object match only: "a story about whales" keeps
# its query.
_RD_GENERIC_ASK = re.compile(
    r"^(?:(?:a|an|one|some|any|the)\s+)?"
    r"(?:(?:nice|funny|good|great|short|long|new|old|bedtime|scary"
    r"|random|cool|interesting|weird|happy|fairy|quick|little)[\s-]+)*"
    r"(?:story|stories|tale|tales|joke|jokes|poem|poems|poetry|song|songs"
    r"|something|anything|thing)"
    r"(?:\s+(?:nice|funny|good|great|short|new|bedtime))?$",
    re.IGNORECASE)

# Review R1 finding 4: source hints. A note object names Obsidian; a
# file/document object is source 'file' only with a path- or filename-like
# target; the Kate shapes stay with the kate matcher.
_RD_NOTE_CUE = re.compile(
    r"\b(?:my|the|this|that|a|an|one|our)\s+(?:obsidian\s+)?note\b"
    r"|\bobsidian\s+note\b", re.IGNORECASE)
_RD_FILE_CUE = re.compile(r"\b(?:file|document)\b", re.IGNORECASE)
# 'what's open in Kate' = "read what's open in Kate" — question-shaped but
# an imperative ask in practice, and 'what' would otherwise trip the shared
# request negatives.
_RD_WHATS_KATE = re.compile(
    r"^what(?:['\u2019]?s|\s+is)?\s+(?:the\s+)?(?:file\s+|doc\s+"
    r"|document\s+)?open(?:ed)?\s+in\s+kate\b", re.IGNORECASE)


def detect_reading_start(text: str, vocative_names=()) -> dict | None:
    """The read-aloud START the message imperatively asks for (or None):
    {query, path, source, chapter, from_start} with only the fields the
    message actually carries (query/path/source may be None, chapter None,
    from_start False). 'carry on with my book' / bare 'continue reading'
    return source='bookmark' with no query; the client tool resolves the
    rest."""
    raw = str(text or "").strip()
    if not raw:
        return None
    norm0 = normalize_reading_text(raw, vocative_names).strip()
    if _RD_WHATS_KATE.match(norm0):
        # 'what's open in Kate' names no object: the Kate document IS the
        # ask (checked before the shared negatives, which reject 'what').
        return {"query": None, "path": None, "source": "kate",
                "chapter": None, "from_start": bool(_RD_FROM_START.search(norm0))}
    if _REQUEST_NEGATIVES.search(raw):
        return None
    norm = norm0
    if not norm or _REQUEST_NEGATIVES.search(norm):
        return None
    if not _RD_START_GATE.match(norm):
        return None
    if _RD_FUTURE.search(norm):
        return None
    resume_book = re.match(
        r"^(?:carry\s+on\s+with|continue\s+reading|keep\s+reading"
        r"|resume\s+(?:my|the)\s+(?:book|reading)"
        r"|pick\s+up\s+(?:my|the)\s+(?:book|reading))\b", norm,
        re.IGNORECASE)
    if _RD_START_GATE.match(norm) and not resume_book \
            and not _RD_HAS_OBJECT.match(norm):
        return None
    if _RD_NOT_OBJECT.search(norm):
        return None
    # a relative document token ('Trips/Lisbon.md', 'dune.epub') IS the
    # object: the client fuzzy-resolves it (vault note or file); keep it
    # intact instead of letting the word cleanup eat the extension
    rel = re.search(r"(?:(?<=\s)|^)"
                    r"([^\s./][^\s]*?/[^\s]+\.(?:txt|md|markdown|epub|docx"
                    r"|odt|rtf|html?|pdf|doc)|[^\s./]+\.(?:txt|md|markdown"
                    r"|epub|docx|odt|rtf|html?|pdf|doc))\b", norm,
                    re.IGNORECASE)
    rel_token = rel.group(1).strip() if rel else None
    if rel_token and rel_token.startswith(("~", "/")):
        rel_token = None
    out: dict = {"query": None, "path": None, "source": None,
                 "chapter": None, "from_start": bool(_RD_FROM_START.search(norm))}
    m = _RD_PATH.search(norm)
    if m:
        out["path"] = m.group(1)
    m = _RD_CHAP_NUM.search(norm)
    if m:
        try:
            out["chapter"] = max(1, int(m.group(1)))
        except ValueError:
            pass
    if _RD_KATE.search(norm):
        out["source"] = "kate"
    elif (_RD_NOTE_CUE.search(norm) and not out["path"]
          and not rel_token):
        # 'my note about the trip' is an Obsidian note (the vault is the
        # note store); an explicit doc token (Trips/Lisbon.md) stays auto
        out["source"] = "obsidian"
    elif _RD_FILE_CUE.search(norm) and (out["path"] or rel_token):
        # 'the file <x>' only pins the source when <x> is path-like or
        # filename-like; 'the file about the trip' keeps the fuzzy order
        out["source"] = "file"
    # the title/object: strip the verb phrase, pronoun shells, path and
    # chapter clause; what reads as a name is the query
    obj = norm
    if resume_book:
        obj = obj[resume_book.end():]
    obj = re.sub(r"^(?:read|narrate|recite)\b", " ", obj, flags=re.IGNORECASE)
    obj = re.sub(r"\b(?:to\s+me|for\s+me|out\s+loud|aloud)\b", " ", obj,
                 flags=re.IGNORECASE)
    if out["path"]:
        obj = obj.replace(out["path"], " ")
    obj = re.sub(r"\b(?:the\s+)?(?:file|document|book|novel|note|paper"
                 r"|article)\b", " ", obj, flags=re.IGNORECASE)
    obj = re.sub(r"\b(?:chapter|chap|part)\s*(?:no\.?\s*|#)?\s*\d{1,3}\b",
                 " ", obj, flags=re.IGNORECASE)
    obj = re.sub(r"\b(?:from\s+(?:the\s+)?(?:start|beginning)|from\s+scratch"
                 r"|\bagain\s+from|open(?:ed)?|currently|actively?\b|tab"
                 r"|in\s+kate|kate|please|now|aloud|the\s+uploaded"
                 r"|uploaded|read|reading|rest|on)\b", " ", obj,
                 flags=re.IGNORECASE)
    if out["source"] == "obsidian":
        # 'my note about the trip' → query 'trip': the connector and the
        # word 'note' are not part of the note title (finding 4)
        obj = re.sub(r"\b(?:about|regarding|called|named|titled|obsidian"
                     r"|note|notes)\b", " ", obj, flags=re.IGNORECASE)
    obj = re.sub(r"[,.!?\"`'~]+", " ", obj)
    obj = re.sub(r"\s+", " ", obj).strip(" .,!?\"'`")
    prev = None
    while prev != obj:  # peel leftover pronoun/stopword shells off the head
        prev = obj
        obj = re.sub(r"^(?:me|my|it|the|this|that|some|of|and|to|out)\b\s*",
                     "", obj, flags=re.IGNORECASE).strip()
    if rel_token and not out["path"]:
        obj = rel_token  # keep the document token exactly
    if (obj and out["source"] is None and not out["path"]
            and rel_token is None and out["chapter"] is None
            and _RD_GENERIC_ASK.fullmatch(obj)):
        return None    # generic creative ask: she makes one up (finding 2)
    if resume_book and not obj:
        out["source"] = "bookmark"
    if obj and not out["path"]:
        stop = re.match(r"^(?:it|this|that|one|again|something|anything"
                        r"|more|everything)$", obj, re.IGNORECASE)
        if not stop:
            out["query"] = obj[:200]
    if resume_book:
        out["source"] = out["source"] or ("bookmark" if not out["query"] else None)
    if not any((out["path"], out["source"], out["query"])):
        # nothing concrete: bare 'read it to me' could be a note she just
        # wrote, so only a real reading noun (not the word 'read') may
        # fall back to the bookmark/auto order
        if re.search(r"\b(?:book|novel|chapter|story|audiobook|narration"
                     r"|document|article|paper|md|epub|pdf|txt)\b", norm,
                     re.IGNORECASE):
            out["source"] = "bookmark"
        else:
            return None
    return out


def reading_block(kind: str, args: dict, payload=None, error: str = "") -> str:
    """The system-prompt block carrying the hub's own pre-acted reading
    command: her reply must be ONE honest short line about the result —
    the narration itself happens on the desktop, never in the transcript."""
    what = "started the read-aloud" if kind == "start" else \
        f"sent the reading control '{args.get('action', '')}'"
    if error:
        return (f"The hub tried to {what} via the desktop tool and it "
                "failed: " + str(error) + ". Tell the owner what failed in "
                "ONE short honest line. Do not call the reading tools "
                "again for this request.")
    return (f"You just made the hub {what} via the desktop tool. Result: "
            + json.dumps(payload, ensure_ascii=False, default=str)
            + ". Reply with ONE short honest line about that result (the "
              "book itself is read on the desktop, never in your reply); "
              "if the result is an error, say what failed. Do not call "
              "the reading tools again for this request.")


def _reading_action_request(raw: str, norm: str) -> bool:
    """Reading half of detect_action_request_kind: the message is a
    reading control or start ask (both already conservative)."""
    if detect_reading_control(norm) is not None:
        return True
    return detect_reading_start(raw) is not None


# reading completion claims (docs/READ_ALOUD.md "claim vocabulary"):
# "starting chapter three", "picking up where we left off", "pausing the
# book", "resumed reading". Paired by the claimed-action guard with a
# reading control/start ask, so honest answers to other questions are
# untouched.
_READING_CLAIM_RES = [re.compile(p, re.IGNORECASE) for p in [
    r"\bstarting\s+(?:chapter|reading|the\s+book|the\s+reading)\b",
    r"\bpick(?:s|ed|ing)?\b[^.!?\n]{0,6}\bup\b[^.!?\n]{0,24}"
    r"\b(?:where\s+we\s+left\s+off"
    r"|it\b|the\s+book|my\s+book|the\s+chapter)\b",
    r"\b(?:paus\w+|resum\w+|stopp\w+|skip\w+|continu\w+)\b[^.!?\n]{0,14}"
    r"\b(?:the|my|our)\s+(?:book|chapter|reading|paragraph)\b",
    r"\b(?:pausing|paused|resuming|resumed|stopping|stopped|skipping)\b"
    r"[^.!?\n]{0,10}\b(?:reading|it\b)",
    r"\bnow\s+reading\b",
    r"\b(?:on|in)\s+chapter\s+\d\b",
    r"\bi(?:'|\u2019)?(?:ve|\b(?:have|had|just))?\s+(?:just\s+|now\s+)?"
    r"(?:read|started|resumed|continued|carried)\s+(?:it|the\s+(?:book"
    r"|chapter|reading)|reading|on)\b",
]]
_CLAIM_RES = _CLAIM_RES + _READING_CLAIM_RES

# ACTIVE reading claims (docs/READ_ALOUD.md "Reading-status pre-fetch"):
# "It's reading right now." / "reading it now" / "I'm still reading it."
# The live bug: the bookmark said finished and no narration played, yet
# she twice answered "It's reading right now." to "are you reading?". The
# reading-status guard retries such a reply once when the turn ran no
# read-aloud and the live state says she is not reading.
_READING_ACTIVE_CLAIM_RES = [re.compile(p, re.IGNORECASE) for p in [
    r"\bit(?:['\u2019]s|\s+is)\s+(?:(?:still|right\s+now|now|actually"
    r"|currently)\s+)*reading\b",
    r"\breading\s+(?:it|the\s+(?:book|file|document|chapter)|away"
    r"|to\s+you|aloud)\b[^.!?\n]{0,20}\b(?:right\s+now|now|currently"
    r"|at\s+the\s+moment)\b",
    r"\bi(?:['\u2019]m|\s+am)\s+(?:(?:still|now|right\s+now|currently)\s+)*"
    r"reading\b(?:\s+(?:it|the\s+(?:book|file|document|chapter)|away"
    r"|to\s+you|aloud))?\b",
    r"\b(?:still|currently)\s+reading\s+(?:it|the\s+(?:book|file|chapter)"
    r"|away)\b",
]]
_CLAIM_RES = _CLAIM_RES + _READING_ACTIVE_CLAIM_RES


def claims_reading_active(reply: str) -> bool:
    """Does the reply claim the read-aloud is playing RIGHT NOW?"""
    text = str(reply or "")
    return any(p.search(text) for p in _READING_ACTIVE_CLAIM_RES)


# ── reading-STATE questions (docs/READ_ALOUD.md "Reading-status pre-fetch") ─
# "have you read it out?", "are you reading (it)?", "is it reading?",
# "did you finish?", "what are you reading?" — READS, not actions. The hub
# answers them from the desktop's read-only reading_status tool (logged
# auto, like the workspace-state pre-fetch) and injects the live state so
# the reply cannot claim a narration that is not playing. The whole
# normalised message must BE the question (conservative, like the control
# matchers): "are you reading my mind?" and "did you finish the dishes?"
# stay out.

_RD_STATUS_RES = [re.compile(p, re.IGNORECASE) for p in [
    # "are you (still|right now|now|currently) reading (it|the book|to me)?"
    # (normalize_reading_text may have eaten the trailing 'now'/'to me',
    # leaving stranded fragments like 'right' — tolerated at the end)
    r"^(?:so\s+|well\s+|and\s+)?are\s+you\s+(?:(?:still|right\s+now|now"
    r"|currently)\s+)?reading\b"
    r"(?:\s+(?:it|the\s+(?:book|file|document|chapter|reading)|away"
    r"|to\s+me|aloud))?(?:\s+(?:right|out|loud|aloud|now))?\s*[?.!]*$",
    # "is it/the book/the narration (still) reading|playing|going|being read?"
    r"^(?:so\s+|well\s+|and\s+)?is\s+(?:it|the\s+(?:book|file|document"
    r"|chapter|reading|narration))\s+(?:(?:still|right\s+now|now"
    r"|actually)\s+)?(?:reading|playing|going|being\s+read)\b[^.!?]*$",
    # "have you started/begun (reading)?"
    r"^(?:so\s+|well\s+|and\s+)?have\s+you\s+(?:just\s+)?(?:started|begun)"
    r"\b[^.!?]*(?:reading|the\s+(?:book|file|document))[^.!?]*$",
    # "have you / did you read it out (loud)?" ('out loud' may already be
    # stripped -> 'did you read it (aloud)' shape kept as its own variant)
    r"^(?:so\s+|well\s+|and\s+)?(?:have\s+you|did\s+you)\s+read\b[^.!?]*"
    r"\b(?:out|aloud)\b[^.!?]*$",
    r"^(?:so\s+|well\s+|and\s+)?(?:have\s+you|did\s+you)\s+read\s+"
    r"(?:it|the\s+(?:book|file|document|chapter)"
    r"|[\w.\-]+\.(?:txt|pdf|epub|md|docx?|pptx?|html?|rst|log|csv))\b"
    r"(?:\s+(?:out|loud|aloud|now))?\s*[?.!]*$",
    # "what (book|file) are you reading (right now)?"
    r"^(?:so\s+|well\s+|and\s+)?what\s+(?:book|novel|file|document|chapter"
    r")?\s*are\s+you\s+(?:now\s+)?reading\b[^.!?]*$",
    # "(have you|did you|are you) finish(ed)? (reading|the book|it)?"
    r"^(?:so\s+|well\s+|and\s+)?(?:have\s+you|did\s+you|are\s+you)"
    r"\s+finish(?:ed)?\s*(?:up\s*)?(?:(?:reading|the\s+(?:book|chapter|file"
    r"|document|novel)|it)\s*)?[?.!]*$",
]]

# raw-text shape for the out-loud ask: normalize_reading_text eats the
# trailing 'out loud'/'aloud', and the target name may carry no extension
# ('did you read speaking_test out loud?' -> 'did you read speaking_test'
# proves nothing). Match the un-stripped sentence for this one shape.
_RD_OUTLOUD_RAW = re.compile(
    r"^(?:so\s+|well\s+|and\s+)?(?:have\s+you|did\s+you)\s+read\b[^.!?]*"
    r"\b(?:out\s+loud|aloud)\b[^.!?]*[?.!]*$", re.IGNORECASE)


def detect_reading_status_question(text: str, vocative_names=()) -> dict | None:
    """{} when the message is a question about the CURRENT reading state
    (or None). Questions only — imperative start/control asks belong to the
    pre-act matchers, which the server consults first, and the patterns
    here are fully anchored, so the shared imperative-shaped negatives
    (which/Did/have/…) would wrongly reject them."""
    raw = str(text or "").strip()
    if not raw:
        return None
    norm = normalize_reading_text(raw, vocative_names).strip()
    if not norm:
        return None
    if _RD_OUTLOUD_RAW.match(raw) \
            or any(p.match(norm) for p in _RD_STATUS_RES):
        return {}
    return None


def reading_status_block(payload, error: str = "") -> str:
    """System block carrying the live read-aloud state for a state question:
    her reply must state THAT truth, not a hopeful 'it's reading'."""
    if error:
        return ("The hub tried to read the desktop read-aloud state for "
                "this question and it failed: " + str(error) + ". Tell the "
                "owner you cannot see the reading state right now — do NOT "
                "claim anything is reading. ONE short honest line.")
    return ("The hub just read the live read-aloud state from the desktop "
            "(reading_status). State: "
            + json.dumps(payload if payload is not None else {},
                         ensure_ascii=False, default=str)
            + ". Answer from THIS state only: 'reading' = narration is "
              "playing right now; 'paused' = stopped mid-book, it will not "
              "continue by itself; 'idle' = nothing is reading. Never say "
              "you are reading while the state is not 'reading'. ONE short "
              "honest line.")


def reading_state_nudge(state: str) -> str:
    """Claimed-action-guard nudge for an active-reading claim the live
    state contradicts."""
    return ("The desktop just reported the read-aloud state for this turn: "
            f"'{state}'. No read-aloud ran this turn and '{state}' is not "
            "'reading' — nothing is playing. Drop the claim, say what the "
            "state really is, in ONE short honest line.")


# chip labels for the reading_control pre-act (contract action list)
READING_CONTROL_LABELS = {
    "pause": "pausing the reading",
    "resume": "resuming the reading",
    "stop": "stopping the reading",
    "next_paragraph": "skipping to the next paragraph",
    "previous_paragraph": "going back a paragraph",
    "next_chapter": "skipping to the next chapter",
    "previous_chapter": "going back a chapter",
    "goto_chapter": "jumping to a chapter",
    "where": "checking the reading position",
}
