"""Config keys of the retired desktop Spotify player (round MA6a,
docs/MUSIC_ASSISTANT.md "MA6").

The desktop's own Spotify Connect player — Spotify's Soloist, or legacy
spotifyd, under the Connect name "Riko" — was removed: the PC plays through
the Music Assistant desktop companion (round MA4), with TIDAL Hi-Fi as the
fallback, and Spotify plays there through Music Assistant. Old
`desktop.music` keys for that player must never crash an owner's config:
they are ignored with ONE log line at start.
"""
from __future__ import annotations

# every desktop.music key only the Soloist/spotifyd player read
RETIRED_KEYS = ("player", "spotifyd", "soloist", "soloist_home",
                "device_name", "backend", "binary", "extra_args",
                "spotifyd_cache")


def retired_keys(music_cfg) -> list:
    """The retired keys present in `desktop.music` (config order kept)."""
    if not isinstance(music_cfg, dict):
        return []
    return [k for k in music_cfg if k in RETIRED_KEYS]


def note_retired(music_cfg, log=print) -> list:
    """Log ONE line naming the ignored keys (nothing when none is set).
    Never raises; returns the keys it named."""
    keys = retired_keys(music_cfg)
    if keys:
        try:
            log("[music] ignoring desktop.music "
                + ", ".join(keys)
                + ": the desktop's own Spotify player (Soloist/spotifyd) "
                  "was retired — the PC plays through Music Assistant "
                  "(docs/MUSIC_ASSISTANT.md MA6)")
        except Exception:  # noqa: BLE001 — a broken logger never stops boot
            pass
    return keys
