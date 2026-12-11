"""Regression test: every fetch/api()/audioBlobUrl()/playInto() call in the
web config page must hit a route that hub/server.py actually registers with
the same HTTP method.

The original bug this catches: the Preview button fetched
`/api/personas/{id}/voice/preview` with GET while the route is POST — the
page said "preview failed: Method not allowed" (405) while every curl of
the route worked fine.

The extraction is deliberately dumb (regex over the page script): it only
resolves calls whose path is a string or template literal (`${...}` parts
become one path param each; `"/api/x/" + pid` counts as one param segment;
query strings are dropped). Calls with a runtime variable path
(e.g. playInto(ctx, r.audio_url)) cannot be checked statically and are
listed, not asserted on.
"""
import re
from pathlib import Path

from fastapi.testclient import TestClient  # noqa: F401  (keeps fastapi dep obvious)
from fastapi.routing import APIRoute

from hub.server import create_app

PAGE = Path(__file__).resolve().parent.parent / "hub" / "static" / "index.html"

# function -> index of the path argument and of the options argument
CALL_ARGS = {"api": (0, 1), "fetch": (0, 1), "audioBlobUrl": (0, 1), "playInto": (1, 2)}
CALL_RE = re.compile(r"\b(" + "|".join(CALL_ARGS) + r")\s*\(")


def page_script(html_text: str) -> str:
    m = re.search(r"<script>(.*?)</script>", html_text, re.S)
    assert m, "index.html must contain exactly one <script> block"
    return m.group(1)


def _match_paren(src: str, open_idx: int) -> int:
    """Index of the ')' closing the '(' at open_idx, skipping string contents."""
    depth, i, n = 0, open_idx, len(src)
    while i < n:
        c = src[i]
        if c in "\"'`":  # skip the string (no nested backticks in this page)
            q, i = c, i + 1
            while i < n:
                if src[i] == "\\":
                    i += 2
                    continue
                if src[i] == q:
                    break
                i += 1
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise AssertionError("unbalanced parens in page script")


def _split_args(inner: str) -> list[str]:
    """Split a call's inner text on top-level commas."""
    args, buf, depth, i, n = [], [], 0, 0, len(inner)
    while i < n:
        c = inner[i]
        if c in "\"'`":
            q = c
            buf.append(c)
            i += 1
            while i < n:
                buf.append(inner[i])
                if inner[i] == "\\":
                    buf.append(inner[i + 1])
                    i += 2
                    continue
                if inner[i] == q:
                    break
                i += 1
        elif c in "([{":
            depth += 1
            buf.append(c)
        elif c in ")]}":
            depth -= 1
            buf.append(c)
        elif c == "," and depth == 0:
            args.append("".join(buf))
            buf = []
        else:
            buf.append(c)
        i += 1
    args.append("".join(buf))
    return args


def normalize_path(arg: str):
    """Page path expression -> canonical path template, or None if the path
    is a runtime expression we cannot resolve statically."""
    arg = arg.strip()
    m = re.fullmatch(r"`([^`]*)`", arg, re.S)
    if m:  # template literal: every ${...} is one path param
        lit = re.sub(r"\$\{[^}]*\}", "{p}", m[1])
    else:
        m = re.match(r"(['\"])(.*?)\1(.*)$", arg, re.S)
        if not m:
            return None
        lit, rest = m[2], m[3]
        # "/api/x/" + pid (plain identifier) = one more path param;
        # anything after a '?' is query, not path
        if "?" not in lit and re.fullmatch(r"\s*\+\s*[\w.$]+\s*", rest):
            lit += "{p}"
    return lit.split("?")[0].rstrip()


def page_calls() -> tuple[list, list]:
    """([ (method, path-template, line), ... ], [ (fn, snippet, line), ... ])"
    for statically resolvable calls and for dynamic-path calls."""
    src = page_script(PAGE.read_text(encoding="utf-8"))
    calls, dynamic = [], []
    for m in CALL_RE.finditer(src):
        fn = m.group(1)
        path_i, opts_i = CALL_ARGS[fn]
        inner = src[m.end():_match_paren(src, m.end() - 1)]
        args = _split_args(inner)
        line = src.count("\n", 0, m.start()) + 1
        if len(args) <= path_i:
            continue
        path = normalize_path(args[path_i])
        if path is None:
            dynamic.append((fn, args[path_i].strip(), line))
            continue
        opts = args[opts_i] if len(args) > opts_i else ""
        mm = re.search(r"""method\s*:\s*['"](\w+)['"]""", opts)
        calls.append(((mm.group(1).upper() if mm else "GET"), path, line))
    return calls, dynamic


def registered_routes(tmp_path) -> set:
    """{(METHOD, canonical path), ...} as create_app registers them."""
    app = create_app(tmp_path / "hubdata")
    out = set()
    for route in app.routes:
        if isinstance(route, APIRoute):
            canon = re.sub(r"\{[^}]+\}", "{p}", route.path)
            for method in route.methods:
                out.add((method, canon))
    return out


def key(path: str) -> str:
    return "/".join("{p}" if seg == "{p}" else seg for seg in path.split("/"))


def test_page_script_extracts_a_meaningful_number_of_calls():
    calls, dynamic = page_calls()
    assert len(calls) >= 20, f"only {len(calls)} static calls extracted — regex broken?"
    # exactly the calls with a runtime path (chat audio_url + the plumbing helpers)
    assert {fn for fn, _, _ in dynamic} <= {"api", "fetch", "audioBlobUrl", "playInto"}


def test_every_page_call_matches_a_registered_route(tmp_path):
    """The regression: a GET/POST mismatch (like the old GET /voice/preview
    405) shows up here as a (method, path) pair with no matching route."""
    routes = registered_routes(tmp_path)
    bad = [(method, path, line) for method, path, line in page_calls()[0]
           if (method, path) not in routes]
    assert not bad, "page calls routes the hub does not register:\n" + "\n".join(
        f"  {m} {p}  (index.html script line {ln})" for m, p, ln in bad)


def test_voice_preview_is_fetched_with_post():
    """The original bug, spelled out: Preview must POST, never GET."""
    calls, _ = page_calls()
    preview = {(m, p) for m, p, _ in calls if p.endswith("/voice/preview")}
    assert ("POST", "/api/personas/{p}/voice/preview") in preview
    assert ("GET", "/api/personas/{p}/voice/preview") not in preview


def test_history_tab_has_selection_controls():
    """The select + delete / remember UI exists and wires to the per-message
    routes (single delete, bulk delete, remember, 'load older' paging)."""
    html = PAGE.read_text(encoding="utf-8")
    script = page_script(html)
    for el in ("hselall", "hdelsel", "hshort", "holder"):
        assert f'id="{el}"' in html, f"history toolbar control {el} missing"
    for token in ("hmenu", "hdelone", "hmem", "hsel", "Load older",
                  "Delete selected", "Add to memory", "show only empty/short"):
        assert token in html, f"history UI token {token!r} missing"
    calls, _ = page_calls()
    pairs = {(m, p) for m, p, _ in calls}
    assert ("POST", "/api/history/delete") in pairs
    assert ("DELETE", "/api/history/{p}") in pairs
    assert ("POST", "/api/history/{p}/remember") in pairs
    assert "before=" in script          # 'load older' paging param
    assert "history_changed" in script  # live refresh on deletes


def test_animations_tab_controls():
    """The Animations tab (docs/SELF_ANIMATION.md) exists and wires every
    action to a real model-scoped route with the right method."""
    html = PAGE.read_text(encoding="utf-8")
    for el in ("tab-animations", "apick", "areload", "alist", "acount"):
        assert f'id="{el}"' in html, f"animations control {el} missing"
    for token in ("Preview", "Keep", "Rename", "Delete",
                  "animations_changed"):
        assert token in html, f"animations UI token {token!r} missing"
    calls, _ = page_calls()
    pairs = {(m, p) for m, p, _ in calls}
    assert ("GET", "/api/personas/{p}/animations") in pairs
    assert ("POST", "/api/personas/{p}/animations/{p}/preview") in pairs
    assert ("PUT", "/api/personas/{p}/animations/{p}") in pairs
    assert ("DELETE", "/api/personas/{p}/animations/{p}") in pairs


def test_homelab_tab_controls():
    """The Homelab tab (docs/HOMELAB.md Part B) sits between Animations and
    Settings, and every fetch hits a real /api/homelab/* route."""
    html = PAGE.read_text(encoding="utf-8")
    for el in ("tab-homelab", "olink", "obadges", "ohosts", "ohostadd",
               "opubkey", "ocopykey", "psecret", "oapikey", "opsec",
               "oexlinux", "oadvsave"):
        assert f'id="{el}"' in html, f"homelab control {el} missing"
    for token in ("Homelab", "PVEAuditor", "authorized_keys",
                  "riko@pve", "Never enter SSH details", "run_command",
                  "Save Linux", "not configured", "commands.hosts"):
        assert token in html, f"homelab UI token {token!r} missing"
    tabs = re.findall(r'data-tab="([a-z]+)"', html)
    assert tabs.index("homelab") == tabs.index("animations") + 1
    # TF2: the Forge tab sits between Homelab and Settings
    assert tabs.index("forge") == tabs.index("homelab") + 1
    assert tabs.index("settings") == tabs.index("forge") + 1
    calls, _ = page_calls()
    pairs = {(m, p) for m, p, _ in calls}
    assert ("GET", "/api/homelab/status") in pairs
    assert ("GET", "/api/homelab/config") in pairs
    assert ("PUT", "/api/homelab/config") in pairs
    assert ("GET", "/api/homelab/ssh-key") in pairs
    assert ("POST", "/api/homelab/test/{p}") in pairs   # backend + per-host Test


def test_forge_tab_controls():
    """The Forge tab (docs/TOOL_FORGE.md round TF2 + TF10) sits between
    Homelab and Settings, keeps secrets write-only, shows the feasibility
    check (verdict, option radios, endpoints, settings, write badges), and
    every api() call hits a real /api/forge/* route (the audit test above
    proves they exist)."""
    html = PAGE.read_text(encoding="utf-8")
    for el in ("tab-forge", "fbadge", "fstrip", "fprops", "fdetail",
               "fverdict", "fcode", "ftools", "fo_key", "fcc_token",
               "fsave", "fsecrets", "fsecmsg",
               # TF10: feasibility check + endpoints/settings/host keys
               "fassessment", "fendpoints", "fhostkeys", "fsettings",
               "fsetmsg", "fcap_assessments_per_day"):
        assert f'id="{el}"' in html, f"forge control {el} missing"
    for token in ("deploy", "retire", "default (ask)",
                  "*** stored", "forge_update",
                  # TF3b: owner sets tool secrets from the page (write-only)
                  "tool secrets (write-only)", "save secrets",
                  # TF10: assessment options, hand-off, retry, badges
                  "assessing…", "Hand off to developer",
                  "Retry assessment", "options", "owner setup",
                  "est cost", "ssh host key", "tls: insecure-lan",
                  '>write</span>', "tool settings (visible values)",
                  "settings (visible values)", "assessments / day"):
        assert token in html, f"forge UI token {token!r} missing"
    # owner hand only: code shown via textContent, never innerHTML, and
    # there is NO chat-visible tool that approves or deploys
    assert '$("fcode").textContent' in html
    assert '$("fcode").innerHTML = "<' not in html
    script = page_script(html)
    assert "PROPOSE" not in script   # the page never forges proposals
    # TF10: the new option/settings renderers are textContent-only
    # (empty-string innerHTML clears are fine; values go through textContent)
    for fn in ("renderFAssessment", "fEndpointEls", "fSettingsRows"):
        start = script.index(f"function {fn}(")
        nxt = script.find("\nfunction ", start + 1)
        nxt2 = script.find("\nasync function ", start + 1)
        if nxt2 >= 0:
            nxt = nxt2 if nxt < 0 else min(nxt, nxt2)
        body = script[start:nxt if nxt > 0 else len(script)]
        m2 = re.search(r"innerHTML\s*=\s*(.)", body)
        assert not m2 or m2.group(1) in "\"'" and \
            body[m2.end() - 1:m2.end() + 1] in ('""', "''"), \
            f"{fn} assigns innerHTML to a value: {body[m2.start():m2.end()+20]}"
    calls, _ = page_calls()
    pairs = {(m, p) for m, p, _ in calls}
    for pair in (("GET", "/api/forge/status"), ("GET", "/api/forge/config"),
                 ("PUT", "/api/forge/config"),
                 ("POST", "/api/forge/config/test"),
                 ("GET", "/api/forge/proposals"),
                 ("GET", "/api/forge/proposals/{p}"),
                 ("POST", "/api/forge/proposals/{p}/approve"),
                 ("POST", "/api/forge/proposals/{p}/reject"),
                 ("POST", "/api/forge/proposals/{p}/assess"),
                 ("GET", "/api/forge/builds/{p}"),
                 ("GET", "/api/forge/builds/{p}/files"),
                 ("POST", "/api/forge/builds/{p}/deploy"),
                 ("POST", "/api/forge/builds/{p}/cancel"),
                 ("PUT", "/api/forge/builds/{p}/secrets"),
                 ("PUT", "/api/forge/builds/{p}/settings"),
                 ("PUT", "/api/forge/tools/{p}"),
                 ("GET", "/api/forge/tools"),
                 ("DELETE", "/api/forge/tools/{p}"),
                 ("PUT", "/api/forge/tools/{p}/permission")):
        assert pair in pairs, pair


def test_touch_zone_feeling_controls():
    """R4 (docs/TOUCH.md "R4 zone feelings"): the Touch card carries the
    two per-zone FEELING inputs (blank = off, maxlength 300, helper text),
    Save starts disabled until the settings loaded, change detection is
    keyed to t.zone_feelings, a zone field changed to blank is sent as ""
    (so the hub clears it) instead of being skipped like the number
    fields, and the saved-overrides label counts the nested per-zone
    object. The R3 zone_replies token must be gone from the served page."""
    html = PAGE.read_text(encoding="utf-8")
    for el in ("tchrup", "tchrlow"):
        assert f'id="{el}"' in html, f"zone feeling input {el} missing"
    for token in ("Upper chest feeling", "Lower waist feeling",
                  "shy and flustered, a little embarrassed",
                  "how she feels when touched here; she answers in her own words",
                  'maxlength="300"'):
        assert token in html, f"touch zone UI token {token!r} missing"
    assert 'id="tchsave" disabled' in html   # Save until settings loaded
    assert "zone_replies" not in html        # the R3 key is gone entirely
    script = page_script(html)
    assert "tchZf" in script                 # change-detection state
    # changed fields are sent — including blanks ("" clears the zone)
    assert 'zf.upper_chest = $("tchrup").value' in script
    assert 'zf.lower_waist = $("tchrlow").value' in script
    assert 'if (Object.keys(zf).length) t.zone_feelings = zf;' in script
    # the saved-overrides label counts nested per-zone objects too
    assert 'Object.values(v).includes("saved")' in script


def test_touch_zone_name_controls():
    """R7 (docs/TOUCH.md "R7 zone names"): the Touch card carries the two
    per-zone NAME inputs (tchnup/tchnlow, maxlength 40, placeholder = the
    built-in name) above the feeling inputs; the feeling labels (tchlup/
    tchllow) read '<Name> feeling' and are rewritten via textContent;
    change detection is keyed to t.zone_names and a blank sends ""."""
    html = PAGE.read_text(encoding="utf-8")
    for el in ("tchnup", "tchnlow", "tchlup", "tchllow"):
        assert f'id="{el}"' in html, f"zone name control {el} missing"
    for token in ('maxlength="40"', 'placeholder="upper chest"',
                  'placeholder="lower waist"',
                  'read after "the", e.g. "chest", "tummy"'):
        assert token in html, f"zone name UI token {token!r} missing"
    script = page_script(html)
    assert "tchZn" in script                 # change-detection state
    # changed fields are sent — including blanks ("" = built-in name)
    assert 'zn.upper_chest = $("tchnup").value' in script
    assert 'zn.lower_waist = $("tchnlow").value' in script
    assert 'if (Object.keys(zn).length) t.zone_names = zn;' in script
    # the feeling labels follow the name via textContent, never innerHTML
    assert '$("tchlup").textContent' in script
    assert '$("tchllow").textContent' in script


def test_touch_zone_cooldown_controls():
    """R5 (docs/TOUCH.md "R5 zone cooldown"): the zone feelings row also
    carries the zone lane's two number inputs (tchzcool/tchzmax) with the
    helper text; they load/send exactly like tchcool/tchmax (blank =
    skip)."""
    html = PAGE.read_text(encoding="utf-8")
    for el in ("tchzcool", "tchzmax"):
        assert f'id="{el}"' in html, f"zone cooldown input {el} missing"
    for token in ("Zone cooldown s (0-3600)", "Zone max per 10 min (0-100)",
                  "seconds between replies to zone taps; separate",
                  "from the touch cooldown above"):
        assert token in html, f"zone cooldown UI token {token!r} missing"
    script = page_script(html)
    # loaded like the general pair (blank when null) ...
    assert '$("tchzcool").value = t.zone_cooldown_s == null ? "" : t.zone_cooldown_s;' in script
    assert '$("tchzmax").value = t.zone_max_per_10min == null ? "" : t.zone_max_per_10min;' in script
    # ... and sent only when non-blank
    assert 'if ($("tchzcool").value !== "") t.zone_cooldown_s = Number($("tchzcool").value);' in script
    assert 'if ($("tchzmax").value !== "") t.zone_max_per_10min = Number($("tchzmax").value);' in script


def test_dashboard_tile_picker_controls():
    """The Settings-tab Dashboard card (docs/API.md "Dashboard (Android
    kiosk)") exists inside the settings section with status line, search +
    domain filter, pinned list with per-row label input, count and Save,
    and every fetch hits a real dashboard route."""
    html = PAGE.read_text(encoding="utf-8")
    for el in ("dash-status", "dash-q", "dash-domain", "dash-search",
               "dash-found", "dash-pinned", "dash-count", "dash-save",
               "dash-err", "dash-ok"):
        assert f'id="{el}"' in html, f"dashboard control {el} missing"
    for token in ("Dashboard tiles", "Pinned tiles", "Save tiles",
                  "blank = HA name", "/48", "dash-label"):
        assert token in html, f"dashboard UI token {token!r} missing"
    section = html.split('<section id="tab-settings"', 1)[1].split("</section>", 1)[0]
    assert 'id="dash-save"' in section   # the picker lives in the Settings tab
    calls, _ = page_calls()
    pairs = {(m, p) for m, p, _ in calls}
    assert ("GET", "/api/dashboard/ha/status") in pairs
    assert ("GET", "/api/dashboard/ha/entities") in pairs
    assert ("PUT", "/api/dashboard/config") in pairs
