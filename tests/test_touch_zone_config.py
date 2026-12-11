"""TZ1 config chunk: desktop.touch.zones schema (docs/TOUCH.md round TZ1).

Proves three things:
1. character_config.yaml ships the inert upper_chest/lower_waist zone schema.
2. The /settings seam (riko.viewer._desktop_settings) passes the desktop
   section wholesale, so the page sees settings.touch.zones with no viewer
   change.
3. character_config.local.example.yaml parses and documents the override.
"""
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parent.parent

ZONES = ("upper_chest", "lower_waist")


def _cfg():
    return yaml.safe_load((REPO / "character_config.yaml").read_text(encoding="utf-8"))


# ── the shipped schema ────────────────────────────────────────
def test_touch_zones_present_and_inert():
    zones = _cfg()["desktop"]["touch"]["zones"]
    assert set(zones) == set(ZONES)
    for name in ZONES:
        z = zones[name]
        assert z["expression"] == "none"
        assert z["animation"] == "none"
        assert z["sound"] == "none"
        # speak accepts bool and string (YAML reads bare on/off as bools)
        assert z["speak"] is False or z["speak"] == "false"


# ── the /settings plumbing ────────────────────────────────────
def test_desktop_settings_passes_zones_through():
    from riko.viewer import _desktop_settings

    settings = _desktop_settings(_cfg())
    zones = settings["touch"]["zones"]
    assert set(zones) == set(ZONES)
    for name in ZONES:
        assert zones[name]["speak"] is False or zones[name]["speak"] == "false"


# ── the local example documents the override ──────────────────
def test_local_example_parses_and_shows_override():
    text = (REPO / "character_config.local.example.yaml").read_text(encoding="utf-8")
    assert "upper_chest" in text
    # the commented example block must parse once uncommented: take the
    # contiguous '#' region starting at the '# desktop:' marker
    lines = text.splitlines()
    start = next(i for i, l in enumerate(lines) if l == "# desktop:")
    end = next((i for i, l in enumerate(lines) if i > start and not l.startswith("#")),
               len(lines))
    block = "\n".join(l[2:] if l.startswith("# ") else "" for l in lines[start:end])
    parsed = yaml.safe_load(block)
    zones = parsed["desktop"]["touch"]["zones"]
    assert zones["upper_chest"]["expression"] == "happy"
    assert zones["upper_chest"]["speak"] is True


# ── YAML gotcha: bare on/off are bools, loaders accept both ───
def test_bare_on_off_read_as_bools():
    parsed = yaml.safe_load("speak: on\nother: off\nquoted: \"on\"\n")
    assert parsed["speak"] is True
    assert parsed["other"] is False
    assert parsed["quoted"] == "on"