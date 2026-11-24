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


def should_dance(snap, enabled, device_name="Riko"):
    """True iff the dance toggle is on and `snap` is OUR player actually
    playing.

    `snap` is the desktop's ``_music_state`` dict (mirrors the hub's
    ``now_playing`` event): at least {playing, device}. Extra keys (title,
    mode, ...) are ignored. Missing/None snap, no device name on our side,
    a different device (a phone's "Galaxy Buds", a room speaker) or a
    stopped player all say no. Device compare is case-insensitive and
    trimmed, like the hub's own device matching.
    """
    if not enabled or not isinstance(snap, dict):
        return False
    want = str(device_name or "").strip().lower()
    if not want:
        return False
    have = str(snap.get("device") or "").strip().lower()
    if not have or have != want:
        return False
    return bool(snap.get("playing"))
