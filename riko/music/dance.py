"""Should she dance to this? The pure decision rule (docs/DANCE.md round D1).

One question, decided HERE and nowhere else: is music playing that she may
dance to? The page gets the verdict as a ``dance:state {"on":bool,"bpm":int}``
page command and stays dumb about ownership — so the same rule can be unit
tested with a dict, exactly like :func:`riko.music.mpris.qualifies`.

Owner decision (D1): dance happens ONLY while the track plays on the
desktop's OWN player (``desktop.music.device_name``, default "Riko"), never
on a phone speaker, never on another app. The hub's own
``/voice/now_playing`` feed already filters by mode == "riko"
(:func:`riko.music.mpris.qualifies`); this is the player-identity half of
that same sentence, written down once instead of three times.

Fixed tempo until a real BPM source exists (docs/DANCE.md): the caller
passes the clamped ``desktop.music.dance_bpm`` value in; this module only
echoes it, so "where does the tempo come from" has one answer too.
"""
from __future__ import annotations


def _norm(text):
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def should_dance(snap, enabled, device_name="Riko", local_active=None,
                 ma_player=""):
    """True iff the dance toggle is on and `snap` is OUR player actually
    playing.

    `snap` is the desktop's ``_music_state`` dict (mirrors the hub's
    ``now_playing`` event): at least {playing, device}. Extra keys (title,
    mode, ...) are ignored. Missing/None snap, no device name on our side,
    a different device (a phone's "Galaxy Buds", a room speaker) or a
    stopped player all say no. Device compare is case-insensitive and
    trimmed, like the hub's own device matching.

    `local_active` (docs/DANCE.md live bug D1.1-desktop): the LOCAL Soloist
    feed's answer to "is Soloist the active Connect device?" — the same
    signal ducking uses (SoloistDuck._active_playing). The hub's
    currently-playing endpoint has no ``device`` object at all, so a live
    snapshot of OUR player can legitimately carry ``device: ""``; then the
    local feed names the device the hub cannot. A snapshot that DOES name a
    device is trusted absolutely: another device never dances, even when
    the feed claims active. None (no local feed / never reported) falls
    back to no — this module stays pure, the caller injects the signal.

    Round MA4 (docs/MUSIC_ASSISTANT.md): a snapshot with ``source:
    "music_assistant"`` is the PC's OWN Music Assistant player (desktop
    companion) as the HUB reports it — it dances only when it is playing
    and names ``ma_player`` (the player this PC registered). The
    companion's MPRIS never produces such a snapshot: it mirrors remote
    queues too.
    """
    if not enabled or not isinstance(snap, dict):
        return False
    if snap.get("source") == "music_assistant":
        want = _norm(ma_player)
        return bool(want) and _norm(snap.get("device")) == want \
            and snap.get("playing") is True
    want = str(device_name or "").strip().lower()
    if not want:
        return False
    have = str(snap.get("device") or "").strip().lower()
    if have:
        if have != want:
            return False       # a named foreign device: no local override
    elif not local_active:
        return False           # deviceless snapshot: only our live local
                               # Soloist can vouch that it is OUR playback
    return bool(snap.get("playing"))
