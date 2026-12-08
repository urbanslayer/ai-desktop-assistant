"""TF6: the Forge tab edits caps + openai prices, and PUT passes through.

The owner report: caps showed only as a read-only hint line, so they could
never be changed from the page (docs/TOOL_FORGE.md owner decision 5 says the
page edits them), and openai.price_in/price_out had no fields at all.

Part 1 is a static page audit driven BY THE FORGE: every DEFAULT_CAPS key
read from forge/app/config.py must have a number input whose min/max match
the forge's own ranges — a new forge cap with no page field fails here.
Part 2 drives a real hub -> real in-process forge and proves the nested
{caps: {...}} body survives the hub PUT route untouched (and that a forge
400 for an out-of-range cap reaches the page as the forge's own text).
"""
import re
import sys
import threading
import time
from pathlib import Path

import pytest
import requests as rq
from fastapi.testclient import TestClient

_REPO = Path(__file__).resolve().parents[1]
try:
    import forge as _forge_pkg
    if not hasattr(_forge_pkg, "__path__"):
        # import-order shadow: hub/forge.py can land in sys.modules as the
        # top-level 'forge' (hub/server.py's standalone fallback), hiding
        # the forge/ package depending on which test file imported first
        raise ImportError("top-level 'forge' is a module, not the package")
except ImportError:
    sys.modules.pop("forge", None)
    sys.path.insert(0, str(_REPO))       # repo root FIRST: forge/ package wins
    import forge  # noqa: F401
from forge.app.config import _INT_CAPS, _NUM_CAPS, DEFAULT_CAPS
from hub.server import create_app

REPO = _REPO
PAGE = REPO / "hub" / "static" / "index.html"
FKEY = "caps-" + "test-key"

# TF9 contract: caps gain assessments_per_day. The page leads the forge
# here (docs/TOOL_FORGE.md 'Rounds TF9 + TF10' run in parallel; the forge
# sibling owns forge/app/config.py). Explicitly listed so a DIFFERENT
# page-only cap still fails the audit below.
PAGE_ONLY_CAPS = {"assessments_per_day"}
PAGE_KNOWN_CAPS = set(DEFAULT_CAPS) | PAGE_ONLY_CAPS


# ── part 1: the page carries an input per forge cap/range ────────────────

def _input_tag(html: str, el_id: str) -> str:
    m = re.search(rf'<input id="{el_id}"[^>]*>', html)
    assert m, f"page has no input id={el_id!r}"
    return m.group(0)


def _attrs(tag: str) -> dict:
    return dict(re.findall(r'(\w+)="([^"]*)"', tag))


def test_number_input_for_every_forge_cap():
    """One number input per DEFAULT_CAPS key, min/max = the forge ranges
    (a forge cap added without a page field, or with drifted ranges, fails).

    TF9/PAGE-ONLY: the page already carries `assessments_per_day` (contract
    default 10). Until the TF9 sibling lands the key in forge/app/config.py
    (his file, not ours) it is an explicitly-listed page-only cap — once it
    appears in DEFAULT_CAPS the loop above audits its range like the rest."""
    html = PAGE.read_text(encoding="utf-8")
    for key in DEFAULT_CAPS:
        tag = _input_tag(html, f"fcap_{key}")
        a = _attrs(tag)
        assert a.get("type") == "number", f"fcap_{key} must be type=number"
        assert "step" in a
        if key in _NUM_CAPS:
            lo, hi, _ = _NUM_CAPS[key]
        elif key in _INT_CAPS:
            lo, hi = _INT_CAPS[key]
        else:                      # new cap with no declared range in forge
            pytest.fail(f"cap {key!r} has no range in forge/app/config.py")
        assert float(a["min"]) == float(lo), (key, a.get("min"), lo)
        assert float(a["max"]) == float(hi), (key, a.get("max"), hi)
    assert set(DEFAULT_CAPS) <= PAGE_KNOWN_CAPS
    # the page-only cap exists with a sane integer range (0..100)
    a = _attrs(_input_tag(html, "fcap_assessments_per_day"))
    assert a.get("type") == "number"
    assert float(a["min"]) == 0.0 and float(a["max"]) == 100.0


def test_price_inputs_exist():
    """openai.price_in / price_out (contract config) get USD fields too:
    0..10000 per 1M tokens, step 0.01 — the forge validates the same range."""
    html = PAGE.read_text(encoding="utf-8")
    for el_id in ("fprice_in", "fprice_out"):
        a = _attrs(_input_tag(html, el_id))
        assert a.get("type") == "number"
        assert float(a["min"]) == 0.0 and float(a["max"]) == 10000.0
        assert float(a["step"]) == 0.01


def test_page_js_sends_caps_numbers_and_prices():
    """Only-changed rule kept: caps are gathered as numbers under `caps`,
    prices under openai; the read-only hint line is gone; the JS cap list
    equals DEFAULT_CAPS so a new forge cap fails the static audit."""
    html = PAGE.read_text(encoding="utf-8")
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    assert '"caps: " + Object.entries' not in script   # old read-only line
    m = re.search(r"const FCAPS = \[(.*?)\];", script, re.S)
    assert m, "FCAPS list missing"
    listed = re.findall(r'"([a-z_]+)"', m.group(1))
    assert set(listed) <= PAGE_KNOWN_CAPS, "FCAPS grew an unknown cap"
    assert set(DEFAULT_CAPS) <= set(listed), "FCAPS drifted from DEFAULT_CAPS"
    assert set(listed) - set(DEFAULT_CAPS) <= PAGE_ONLY_CAPS
    m = re.search(r"const FPRICE = \[(.*?)\];", script, re.S)
    assert m and "openai.price_in" in m.group(1) and "openai.price_out" in m.group(1)
    assert re.search(r"body\.caps = caps", script)
    assert re.search(r'fput\(body, key, num\)', script)   # prices as numbers
    # new values are written via .value/.textContent only — the caps block
    # is static HTML, so no innerHTML was introduced for it
    assert "innerHTML" not in html.split('id="fcap_open_proposals"')[1] \
                                     .split('id="fsave"')[0]


def test_caps_hint_matches_forge_behaviour():
    """The hint must state what cloud.py/pipeline.py actually do: the USD
    caps gate only paid backends; claude-code gets --max-budget-usd and its
    cost is only logged as notional; prices 0 => cost unknown => the
    max_calls_unknown_price monthly cap counts calls."""
    html = PAGE.read_text(encoding="utf-8")
    for token in ("enforced only on paid API backends",
                  "--max-budget-usd", "notional only",
                  "cost is unknown", "monthly calls (cost unknown)"):
        assert token in html, f"caps hint token {token!r} missing"


def test_test_button_shows_real_result():
    """Test must surface the forge's real POST /config/test answer
    (ok, latency_ms, error), not a flat 'forge reachable.'"""
    html = PAGE.read_text(encoding="utf-8")
    assert "forge reachable." not in html
    assert '"backend ok ("' in html
    assert "latency_ms" in html
    assert '"backend test failed: "' in html


# ── part 2: hub PUT /api/forge/config -> real forge, nested caps intact ──

@pytest.fixture()
def real_forge(tmp_path):
    """The REAL forge app (in-process uvicorn on a free port)."""
    import uvicorn
    from forge.app.main import create_app as forge_create_app
    from tests.test_forge_support import free_port
    port = free_port()
    svc = forge_create_app(key=FKEY, data_dir=str(tmp_path / "forge"),
                           allow_fake=True)
    server = uvicorn.Server(uvicorn.Config(
        svc, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            if rq.get(base + "/health", timeout=1).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)
    else:
        server.should_exit = True
        t.join(5)
        raise AssertionError("real forge did not come up")
    yield {"base": base}
    server.should_exit = True
    t.join(10)


def test_hub_put_caps_reaches_forge_intact(tmp_path, real_forge):
    """PUT {caps:{per_build_usd:5}} through the hub must land in the REAL
    forge (deep-merge: every other cap keeps its default), and a forge 400
    for an out-of-range cap must come back with the forge's own text."""
    app = create_app(
        tmp_path / "hubdata",
        mcp_defaults={"forge_url": real_forge["base"], "forge_key": FKEY},
        forge_poller_defaults={"interval_s": 3600.0})
    client = TestClient(app)
    try:
        r = client.put("/api/forge/config", json={"caps": {"per_build_usd": 5}})
        assert r.status_code == 200, r.text
        caps = r.json()["config"]["caps"]
        assert caps["per_build_usd"] == 5.0
        assert caps["open_proposals"] == DEFAULT_CAPS["open_proposals"]

        # straight to the forge: the nested body survived the hub untouched
        f = rq.get(real_forge["base"] + "/config",
                   headers={"Authorization": f"Bearer {FKEY}"}, timeout=5)
        assert f.status_code == 200
        assert f.json()["caps"]["per_build_usd"] == 5.0
        assert f.json()["caps"]["month_usd"] == DEFAULT_CAPS["month_usd"]

        # prices take the same route
        r = client.put("/api/forge/config",
                       json={"openai": {"price_in": 1.5, "price_out": 0.25}})
        assert r.status_code == 200, r.text
        assert r.json()["config"]["openai"]["price_in"] == 1.5

        # out of range: the forge's own 400 text reaches the page
        r = client.put("/api/forge/config", json={"caps": {"month_usd": 1e9}})
        assert r.status_code == 400, r.text
        assert "caps.month_usd out of range" in r.json()["detail"]
    finally:
        stop = getattr(app.state, "forge_stop", None)
        if stop is not None:
            stop.set()
        try:
            app.state.mcp.shutdown()
        except Exception:
            pass
