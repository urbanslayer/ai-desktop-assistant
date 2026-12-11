"""TZ1 config chunk: desktop.touch.zones schema (docs/TOUCH.md round TZ1).

Proves four things:
1. character_config.yaml ships the inert upper_chest/lower_waist zone schema
   (expression/animation/prompt: none, speak: false).
2. The REAL merged loader (riko.config.load_config) deep-merges a
   character_config.local.yaml override over the shipped base: upper_chest
   gets the override key by key, lower_waist stays inert.
3. The /settings seam (riko.viewer._desktop_settings) passes the desktop
   section wholesale, so the page sees settings.touch.zones with no viewer
   change — on both the shipped config and the merged one.
4. The runtime touch seams accept the new part names: desktop's
   touch_control_cmd forwards them untouched (no whitelist), and the hub's
   touch.reaction_prompt formats them cleanly for the model.
"""
import os
import shutil
from pathlib import Path

# desktop.py imports PySide6; offscreen like tests/test_desktop_touch_glue.py
os.environ["QT_QPA_PLATFORM"] = "offscreen"
for _var in ("DISPLAY", "WAYLAND_DISPLAY", "HYPRLAND_INSTANCE_SIGNATURE",
             "SWAYSOCK", "DBUS_SESSION_BUS_ADDRESS"):
    os.environ.pop(_var, None)

import yaml

from riko.config import load_config
from riko.viewer import _desktop_settings

REPO = Path(__file__).resolve().parent.parent

ZONES = ("upper_chest", "lower_waist")

INERT = {"enabled": True, "expression": "none", "animation": "none",
         "prompt": "none", "speak": False, "hub_event": "none",
         "cooldown_ms": 2000}


def _cfg():
    return yaml.safe_load((REPO / "character_config.yaml").read_text(encoding="utf-8"))


def _merged_with(tmp_path, local_yaml):
    """The REAL loader on a tmp copy of the shipped config + a local override."""
    base = tmp_path / "character_config.yaml"
    shutil.copy(REPO / "character_config.yaml", base)
    (tmp_path / "character_config.local.yaml").write_text(local_yaml,
                                                          encoding="utf-8")
    return load_config(base)


# ── the shipped schema ────────────────────────────────────────
def test_touch_zones_present_and_inert():
    zones = _cfg()["desktop"]["touch"]["zones"]
    assert set(zones) == set(ZONES)
    for name in ZONES:
        z = zones[name]
        assert z["enabled"] is True       # R2: master switch ships on
        assert z["expression"] == "none"
        assert z["animation"] == "none"
        assert z["prompt"] == "none"
        assert "sound" not in z            # renamed sound -> prompt (TZ1 review)
        # speak accepts bool and string (YAML reads bare on/off as bools)
        assert z["speak"] is False or z["speak"] == "false"
        # R2 open reaction fields: inert hub event, 2 s hub debounce
        assert z["hub_event"] == "none"
        assert z["cooldown_ms"] == 2000


def test_merged_loader_passes_r2_fields_through_desktop_settings(tmp_path):
    """R2: enabled/hub_event/cooldown_ms ride the merged loader and the
    /settings seam to the page unchanged."""
    merged = _merged_with(tmp_path, """\
desktop:
  touch:
    zones:
      upper_chest:
        enabled: false
        hub_event: chest_patted
        cooldown_ms: 500
""")
    zones = merged["desktop"]["touch"]["zones"]
    assert zones["upper_chest"]["enabled"] is False
    assert zones["upper_chest"]["hub_event"] == "chest_patted"
    assert zones["upper_chest"]["cooldown_ms"] == 500
    settings_zones = _desktop_settings(merged)["touch"]["zones"]
    assert settings_zones["upper_chest"]["enabled"] is False
    assert settings_zones["upper_chest"]["hub_event"] == "chest_patted"
    assert settings_zones["upper_chest"]["cooldown_ms"] == 500
    # untouched zone keeps the shipped inert R2 defaults
    assert settings_zones["lower_waist"]["enabled"] is True
    assert settings_zones["lower_waist"]["hub_event"] == "none"
    assert settings_zones["lower_waist"]["cooldown_ms"] == 2000


# ── the real merged loader: local override over the shipped base ──
def test_local_override_merges_over_shipped_zones(tmp_path):
    merged = _merged_with(tmp_path, """\
desktop:
  touch:
    zones:
      upper_chest:
        expression: happy
        speak: true
""")
    zones = merged["desktop"]["touch"]["zones"]
    # the override lands on upper_chest, key by key
    assert zones["upper_chest"]["expression"] == "happy"
    assert zones["upper_chest"]["speak"] is True
    # keys the override did not mention keep the shipped inert values
    assert zones["upper_chest"]["animation"] == "none"
    assert zones["upper_chest"]["prompt"] == "none"
    # lower_waist stays completely inert
    assert zones["lower_waist"] == INERT
    # and the /settings seam passes BOTH zones through on the merged config
    settings_zones = _desktop_settings(merged)["touch"]["zones"]
    assert set(settings_zones) == set(ZONES)
    assert settings_zones["upper_chest"]["expression"] == "happy"
    assert settings_zones["upper_chest"]["speak"] is True
    assert settings_zones["lower_waist"]["speak"] is False


# ── the /settings plumbing (shipped config) ───────────────────
def test_desktop_settings_passes_zones_through():
    settings = _desktop_settings(_cfg())
    zones = settings["touch"]["zones"]
    assert set(zones) == set(ZONES)
    for name in ZONES:
        assert zones[name]["prompt"] == "none"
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
    # R2: the example also shows the new open reaction fields
    assert zones["upper_chest"]["enabled"] is True
    assert zones["upper_chest"]["hub_event"] == "chest_patted"
    assert zones["upper_chest"]["cooldown_ms"] == 2000


# ── runtime seams accept the new part names ───────────────────
def test_zone_comments_document_r3_speak_rule():
    """R3: the zone field docs must say speak no longer gates the post —
    the hub's Settings → Touch zone reply (verbatim line) or speak:true
    decides whether she answers."""
    text = (REPO / "character_config.yaml").read_text(encoding="utf-8")
    assert "no longer gates" in text
    assert "Touch zone reply" in text
    example = (REPO / "character_config.local.example.yaml").read_text(
        encoding="utf-8")
    assert "no longer gates" in example
    assert "Touch zone reply" in example


def test_touch_control_cmd_accepts_zone_parts():
    """desktop's /control/touch branch has no part whitelist: the two new
    zone parts forward untouched with kind=poke."""
    import desktop
    for part in ZONES:
        fwd = []
        r = desktop.touch_control_cmd({"kind": "poke", "part": part},
                                      lambda *a: fwd.append(a))
        assert r == {"ok": True}
        assert fwd == [("poke", part, None)]   # forwarded as-is, one notice


def test_hub_reaction_prompt_formats_zone_parts():
    """The hub's model instruction renders the part names cleanly."""
    from hub import touch as hub_touch
    for part, words in (("upper_chest", "upper chest"),
                        ("lower_waist", "lower waist")):
        prompt = hub_touch.reaction_prompt("poke", None, part)
        assert words in prompt                 # human-readable part name
        assert "_" not in prompt               # never leaks the raw config key
        assert prompt.startswith("The owner just poked you.")


# ── YAML gotcha through the REAL loader: bare on/off are bools ──
def test_bare_on_off_flow_through_merged_loader(tmp_path):
    """Bare `on`/`off` parse as booleans; quoted strings stay strings — both
    ride the merged loader and the /settings seam unchanged."""
    zones = _merged_with(tmp_path, """\
desktop:
  touch:
    zones:
      upper_chest:
        speak: on
      lower_waist:
        speak: "on"
""")["desktop"]["touch"]["zones"]
    assert zones["upper_chest"]["speak"] is True    # bare on -> bool True
    assert zones["lower_waist"]["speak"] == "on"    # quoted stays the string
