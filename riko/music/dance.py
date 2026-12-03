"""Should she dance to this? The pure decision rule (docs/DANCE.md round D1).

One question, decided HERE and nowhere else: is music playing that she may
dance to? The page gets the verdict as a ``dance:state {"on":bool,"bpm":int}``
page command and stays dumb about ownership — so the same rule can be unit
tested with a dict.

Owner decision (D1): dance happens ONLY while the track plays on the
desktop's OWN player, never on a phone speaker, never on another app.
Round MA6a (docs/MUSIC_ASSISTANT.md "MA6"): the desktop's own Spotify player
(Soloist/spotifyd, Connect name "Riko") is retired, so "her own player" is
the PC's Music Assistant player (round MA4, the desktop companion) as the
HUB reports it — a Spotify snapshot never starts the groove.

Fixed tempo until a real BPM source exists (docs/DANCE.md): the caller
passes the clamped ``desktop.music.dance_bpm`` value in; this module only
echoes it, so "where does the tempo come from" has one answer too.
"""
from __future__ import annotations


def _norm(text):
    return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())


def should_dance(snap, enabled, ma_player=""):
    """True iff the dance toggle is on and `snap` is the PC's OWN Music
    Assistant player actually playing.

    `snap` is the desktop's ``_music_state`` dict. Only a snapshot with
    ``source: "music_assistant"`` (riko/music/ma_companion.ticker_snapshot,
    from the hub's view of the player) that names ``ma_player`` — the
    player this PC registered — and is playing qualifies. The companion's
    MPRIS never produces such a snapshot: it mirrors remote queues too.
    Missing/None snap, any other source (a Spotify snapshot from a phone or
    an Echo), another player name or a paused/stopped player all say no.
    """
    if not enabled or not isinstance(snap, dict):
        return False
    if snap.get("source") != "music_assistant":
        return False
    want = _norm(ma_player)
    return bool(want) and _norm(snap.get("device")) == want \
        and snap.get("playing") is True
