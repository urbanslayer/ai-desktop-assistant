"""TF11 seam contract: scripts/fake_forge.py (the hub tests' stand-in) MUST
answer like the REAL forge (forge/app/main.py) — same route set, same status
codes, same top-level response shapes on the shared flow. The hub was built
against the fake in TF10 and the real forge in TF9; this test drives BOTH
with the same requests and fails on any divergence (the seam bug class).
"""
from __future__ import annotations

import copy
import subprocess
import sys
import time
from pathlib import Path

import pytest
import requests

from forge.app.cloud import ScriptedCloud

from tests.test_forge_support import (CODE_OK, KEY, PLAN_OK, ForgeServer,
                                      ScriptedLocal, bearer, free_port)

FAKE = str(Path(__file__).resolve().parent.parent / "scripts" / "fake_forge.py")
FKEY = "fake-" + "contract-key"

# ── the two "personalities" (same flow, app-specific setups/args) ────────
# real: ScriptedCloud answers the assessments/plan/review; plan builds
# tiny_sum declaring ONE secret + ONE setting so the deploy gate fires on
# both lists. fake: build_tool=mail_watcher (declares MAIL_USER/MAIL_PASS
# + MAIL_HOST) — the same gate shape, different names.
H = {"__assess__": {"verdict": "feasible", "summary": "ok",
                    "options": [{"id": "a", "kind": "hub_builtin",
                                 "title": "builtin", "summary": "s",
                                 "endpoints": [], "settings": [],
                                 "secrets": [], "owner_setup": "",
                                 "risk": "read", "est_cost_usd": 0.0}],
                    "questions": []}}
F = {"__assess__": {"verdict": "feasible_with_changes", "summary": "ok",
                    "options": [{"id": "a", "kind": "forge_tool",
                                 "title": "build it", "summary": "s",
                                 "endpoints": [],
                                 "settings": ["MY_SETTING"],
                                 "secrets": ["API_KEY"],
                                 "owner_setup": "", "risk": "read",
                                 "est_cost_usd": 0.4}],
                    "questions": []}}
PLAN2 = copy.deepcopy(PLAN_OK)
PLAN2["manifest"].update({"secrets": ["API_KEY"],
                          "settings": ["MY_SETTING"], "endpoints": []})
BAD = {"__assess__": {"verdict": "maybe", "summary": "x", "options": [],
                      "questions": []}}
F2 = {"__assess__": {"verdict": "feasible", "summary": "ok",
                     "options": [{"id": "a", "kind": "forge_tool",
                                  "title": "t", "summary": "s",
                                  "endpoints": [], "settings": [],
                                  "secrets": [], "owner_setup": "",
                                  "risk": "read", "est_cost_usd": 0.4}],
                     "questions": []}}

REAL_SCRIPT = [H, F, PLAN2, {"verdict": "pass", "findings": [],
                             "risk_notes": "", "host_justification": ""},
               BAD, F2, {"ok": True}]


class Http:
    def __init__(self, base, key):
        self.base, self.key = base, key

    def call(self, method, path, body=None, auth=True):
        h = bearer(self.key) if auth else {}
        r = requests.request(method, self.base + path, json=body, headers=h,
                             timeout=30)
        try:
            data = r.json()
        except Exception:
            data = None
        return r.status_code, data

    def wait(self, path, want, timeout=60):
        deadline = time.time() + timeout
        d = None
        while time.time() < deadline:
            st, d = self.call("GET", path)
            if st == 200 and (d or {}).get("state") in want:
                return d
            time.sleep(0.1)
        raise AssertionError(f"{path} never reached {want}: {d}")


@pytest.fixture()
def real_forge(tmp_path):
    with ForgeServer(tmp_path, cloud=ScriptedCloud(copy.deepcopy(REAL_SCRIPT)),
                     local=ScriptedLocal([CODE_OK])) as s:
        yield Http(s.base, KEY)


@pytest.fixture()
def fake_forge():
    port = free_port()
    proc = subprocess.Popen([sys.executable, FAKE, "--http", str(port),
                             "--key", FKEY],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            if requests.get(base + "/health", timeout=1).status_code == 200:
                break
        except Exception:
            time.sleep(0.15)
    else:
        proc.terminate()
        raise AssertionError("fake forge did not come up")
    yield Http(base, FKEY)
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except Exception:
        proc.kill()


def keys(data):
    return set(data) if isinstance(data, dict) else None


@pytest.fixture()
def pair(real_forge, fake_forge):
    """(real, fake, adapter): the adapter carries the per-app names/hooks."""
    adapter = {
        "handoff_opt": "a",              # real: only option a (hub_builtin)
        "forge_opt": "a",
        "tool": "tiny_sum",
        "setting": "MY_SETTING",
        "secrets": {"API_KEY": "v"},
    }

    def fake_hook(body):                # __test/state (NOT contract)
        requests.post(fake_forge.base + "/__test/state", json=body,
                      headers={"Authorization": f"Bearer {FKEY}"}, timeout=5)
    adapter["fake_hook"] = fake_hook
    fake_hook({"assess_result": ""})    # deterministic start
    return real_forge, fake_forge, adapter


def both(pair):
    return pair[0], pair[1]


def eq_pair(label, a, b):
    assert a == b, f"{label}: real={a!r} fake={b!r}"


def test_health_and_status_shapes(pair):
    A, B = both(pair)
    eq_pair("GET /health status", A.call("GET", "/health")[0],
            B.call("GET", "/health")[0])
    eq_pair("GET /health keys", keys(A.call("GET", "/health")[1]),
            keys(B.call("GET", "/health")[1]))
    sa, da = A.call("GET", "/status")
    sb, db = B.call("GET", "/status")
    eq_pair("GET /status status", sa, sb)
    eq_pair("GET /status keys", keys(da), keys(db))
    eq_pair("caps keys", keys(da["caps"]), keys(db["caps"]))
    assert "assessments_per_day" in da["caps"] and \
        "assessments_per_day" in db["caps"]
    eq_pair("queue keys", keys(da["queue"]), keys(db["queue"]))
    # unauthenticated: both 401
    eq_pair("GET /status no-auth",
            A.call("GET", "/status", auth=False)[0],
            B.call("GET", "/status", auth=False)[0])


def test_config_shapes(pair):
    A, B = both(pair)
    ca, cb = A.call("GET", "/config"), B.call("GET", "/config")
    eq_pair("GET /config status", ca[0], cb[0])
    eq_pair("GET /config keys", keys(ca[1]), keys(cb[1]))
    eq_pair("openai keys", keys(ca[1]["openai"]), keys(cb[1]["openai"]))
    eq_pair("bad cap",
            A.call("PUT", "/config", {"caps": {"nope": 1}})[0],
            B.call("PUT", "/config", {"caps": {"nope": 1}})[0])
    wa, wb = A.call("PUT", "/config", {"caps": {"max_tools": 9}}), \
        B.call("PUT", "/config", {"caps": {"max_tools": 9}})
    eq_pair("PUT /config status", wa[0], wb[0])
    eq_pair("PUT /config keys", keys(wa[1]), keys(wb[1]))


def test_full_shared_flow(pair):
    A, B, ad = pair
    fh = ad["fake_hook"]

    # ── bad bodies / bad ids ─────────────────────────────────────────────
    eq_pair("POST /proposals empty need",
            A.call("POST", "/proposals", {"need": ""})[0],
            B.call("POST", "/proposals", {"need": ""})[0])
    eq_pair("GET /proposals/bad!id",
            A.call("GET", "/proposals/bad%21id")[0],
            B.call("GET", "/proposals/bad%21id")[0])
    eq_pair("GET /builds/nope",
            A.call("GET", "/builds/b999999")[0],
            B.call("GET", "/builds/b999999")[0])

    # ── p1: assessed, then the hub_builtin option HANDS OFF ──────────────
    a1 = A.call("POST", "/proposals", {"need": "sum two numbers",
                                       "examples": [], "persona": "u",
                                       "existing_tool_names": []})
    fh({"assess_result": ""})
    b1 = B.call("POST", "/proposals", {"need": "sum two numbers",
                                       "examples": [], "persona": "u",
                                       "existing_tool_names": []})
    eq_pair("POST /proposals status", a1[0], b1[0])
    eq_pair("POST /proposals keys", keys(a1[1]), keys(b1[1]))
    # the real queues its worker; BOTH answers carry the PRE-worker state
    eq_pair("POST /proposals state", a1[1]["state"], b1[1]["state"])
    pida, pidb = a1[1]["id"], b1[1]["id"]
    A.wait(f"/proposals/{pida}", ("assessed",))
    B.wait(f"/proposals/{pidb}", ("assessed",))

    la, lb = A.call("GET", "/proposals"), B.call("GET", "/proposals")
    eq_pair("GET /proposals wrapper", keys(la[1]), keys(lb[1]))
    ra = [p for p in la[1]["proposals"] if p["id"] == pida][0]
    rb = [p for p in lb[1]["proposals"] if p["id"] == pidb][0]
    eq_pair("proposal row keys", keys(ra), keys(rb))
    eq_pair("proposal body keys", keys(ra["body"]), keys(rb["body"]))
    assert isinstance(ra["assessment"]["options"], list) and \
        isinstance(rb["assessment"]["options"], list)
    # the real sanitizer's option shape is the target: settings [{name}]
    optb = rb["assessment"]["options"][0]
    for o in (ra["assessment"]["options"] + [optb]):
        assert isinstance(o.get("endpoints", []), list)

    eq_pair("approve unknown option",
            A.call("POST", f"/proposals/{pida}/approve",
                   {"option": "zz"})[0],
            B.call("POST", f"/proposals/{pidb}/approve",
                   {"option": "zz"})[0])
    eq_pair("approve no option",
            A.call("POST", f"/proposals/{pida}/approve", {})[0],
            B.call("POST", f"/proposals/{pidb}/approve", {})[0])
    ha = A.call("POST", f"/proposals/{pida}/approve",
                {"option": ad["handoff_opt"]})
    # fake: its hub_builtin option is id "b"
    hb = B.call("POST", f"/proposals/{pidb}/approve", {"option": "b"})
    eq_pair("approve(handoff) status", ha[0], hb[0])
    eq_pair("approve(handoff) keys", keys(ha[1]), keys(hb[1]))
    eq_pair("approve(handoff) state", ha[1]["state"], hb[1]["state"])
    eq_pair("approve(handoff) has no build_id",
            "build_id" in ha[1], "build_id" in hb[1])
    eq_pair("re-approve handoff",
            A.call("POST", f"/proposals/{pida}/approve",
                   {"option": ad["handoff_opt"]})[0],
            B.call("POST", f"/proposals/{pidb}/approve",
                   {"option": "b"})[0])
    eq_pair("assess a handoff row (409)",
            A.call("POST", f"/proposals/{pida}/assess")[0],
            B.call("POST", f"/proposals/{pidb}/assess")[0])

    # ── p2: forge_tool option -> build -> awaiting_owner ─────────────────
    fh({"assess_result": "", "build_tool": "mail_watcher"})
    a2 = A.call("POST", "/proposals", {"need": "sum two numbers too",
                                       "examples": [], "persona": "u",
                                       "existing_tool_names": []})[1]
    b2 = B.call("POST", "/proposals", {"need": "sum two numbers too",
                                       "examples": [], "persona": "u",
                                       "existing_tool_names": []})[1]
    pida2, pidb2 = a2["id"], b2["id"]
    A.wait(f"/proposals/{pida2}", ("assessed",))
    B.wait(f"/proposals/{pidb2}", ("assessed",))
    aa = A.call("POST", f"/proposals/{pida2}/approve",
                {"option": ad["forge_opt"]})
    bb = B.call("POST", f"/proposals/{pidb2}/approve", {"option": "a"})
    eq_pair("approve(build) status", aa[0], bb[0])
    eq_pair("approve(build) keys", keys(aa[1]), keys(bb[1]))
    assert aa[1]["state"] == bb[1]["state"] == "approved"
    build_a, build_b = aa[1]["build_id"], bb[1]["build_id"]
    A.wait(f"/builds/{build_a}", ("awaiting_owner", "failed"))
    B.wait(f"/builds/{build_b}", ("awaiting_owner", "failed"))

    ga, gb = A.call("GET", f"/builds/{build_a}"), B.call("GET", f"/builds/{build_b}")
    eq_pair("build row status", ga[0], gb[0])
    eq_pair("build row keys", keys(ga[1]), keys(gb[1]))
    assert ga[1]["state"] == gb[1]["state"] == "awaiting_owner"
    fa_, fb_ = A.call("GET", f"/builds/{build_a}/files"), \
        B.call("GET", f"/builds/{build_b}/files")
    eq_pair("files keys", keys(fa_[1]), keys(fb_[1]))
    assert "endpoints" in fa_[1] and "ssh_host_keys" in fa_[1]
    la_, lb_ = A.call("GET", f"/builds/{build_a}/log"), \
        B.call("GET", f"/builds/{build_b}/log")
    eq_pair("log keys", keys(la_[1]), keys(lb_[1]))
    eq_pair("cancel a finished build",
            A.call("POST", f"/builds/{build_a}/cancel")[0],
            B.call("POST", f"/builds/{build_b}/cancel")[0])

    # ── the combined deploy gate ─────────────────────────────────────────
    da, db_ = A.call("POST", f"/builds/{build_a}/deploy"), \
        B.call("POST", f"/builds/{build_b}/deploy")
    eq_pair("deploy gate status", da[0], db_[0])
    eq_pair("deploy gate keys", keys(da[1]), keys(db_[1]))
    eq_pair("deploy gate error text", da[1]["error"], db_[1]["error"])
    assert da[1]["missing"] and db_[1]["missing"]
    assert da[1]["missing_set"] and db_[1]["missing_set"]
    eq_pair("PUT build secrets bad name",
            A.call("PUT", f"/builds/{build_a}/secrets",
                   {"NOPE": "v"})[0],
            B.call("PUT", f"/builds/{build_b}/secrets", {"NOPE": "v"})[0])
    eq_pair("PUT build settings bad name",
            A.call("PUT", f"/builds/{build_a}/settings",
                   {"NOPE": "v"})[0],
            B.call("PUT", f"/builds/{build_b}/settings", {"NOPE": "v"})[0])
    eq_pair("PUT build settings non-string",
            A.call("PUT", f"/builds/{build_a}/settings",
                   {"MY_SETTING": 7})[0],
            B.call("PUT", f"/builds/{build_b}/settings",
                   {"MAIL_HOST": 7})[0])
    eq_pair("PUT build secrets on bad id",
            A.call("PUT", "/builds/bad%21id/secrets", {"X": "v"})[0],
            B.call("PUT", "/builds/bad%21id/secrets", {"X": "v"})[0])
    sa = A.call("PUT", f"/builds/{build_a}/settings", {"MY_SETTING": "x"})
    sb = B.call("PUT", f"/builds/{build_b}/settings", {"MAIL_HOST": "mail.local"})
    eq_pair("PUT settings ok status", sa[0], sb[0])
    eq_pair("PUT settings ok keys", keys(sa[1]), keys(sb[1]))
    sa = A.call("PUT", f"/builds/{build_a}/secrets", ad["secrets"])
    sb = B.call("PUT", f"/builds/{build_b}/secrets",
                {"MAIL_USER": "u", "MAIL_PASS": "p"})
    eq_pair("PUT secrets ok status", sa[0], sb[0])
    eq_pair("PUT secrets ok keys", keys(sa[1]), keys(sb[1]))
    da = A.call("POST", f"/builds/{build_a}/deploy")
    db_ = B.call("POST", f"/builds/{build_b}/deploy")
    eq_pair("deploy ok status", da[0], db_[0])
    eq_pair("deploy ok keys", keys(da[1]), keys(db_[1]))
    assert da[1]["ok"] and db_[1]["ok"]

    # ── live tool rows ───────────────────────────────────────────────────
    ta, tb = A.call("GET", "/tools"), B.call("GET", "/tools")
    eq_pair("tools wrapper", keys(ta[1]), keys(tb[1]))
    rowa = next(r for r in ta[1]["tools"] if r["manifest"]["name"] == "tiny_sum")
    rowb = next(r for r in tb[1]["tools"]
                if r["manifest"]["name"] == "mail_watcher")
    eq_pair("tool row keys", keys(rowa), keys(rowb))
    eq_pair("PUT tool bad setting name",
            A.call("PUT", "/tools/tiny_sum", {"settings": {"NOPE": "v"}})[0],
            B.call("PUT", "/tools/mail_watcher", {"settings": {"NOPE": "v"}})[0])
    eq_pair("PUT tool non-string setting",
            A.call("PUT", "/tools/tiny_sum", {"settings": {"MY_SETTING": 7}})[0],
            B.call("PUT", "/tools/mail_watcher", {"settings": {"MAIL_HOST": 7}})[0])
    ua = A.call("PUT", "/tools/tiny_sum", {"enabled": False})
    ub = B.call("PUT", "/tools/mail_watcher", {"enabled": False})
    eq_pair("PUT tool enabled status", ua[0], ub[0])
    eq_pair("PUT tool enabled keys", keys(ua[1]), keys(ub[1]))
    eq_pair("PUT tool no such tool",
            A.call("PUT", "/tools/no_such", {"enabled": True})[0],
            B.call("PUT", "/tools/no_such", {"enabled": True})[0])

    # ── p3: assess_failed -> owner retry answers 202 QUEUED (TF11) ───────
    fh({"assess_result": "fail"})
    a3 = A.call("POST", "/proposals", {"need": "and once more", "examples": [],
                                       "persona": "u",
                                       "existing_tool_names": []})[1]
    b3 = B.call("POST", "/proposals", {"need": "and once more", "examples": [],
                                       "persona": "u",
                                       "existing_tool_names": []})[1]
    A.wait(f"/proposals/{a3['id']}", ("assess_failed",))
    B.wait(f"/proposals/{b3['id']}", ("assess_failed",))
    qa = A.call("POST", f"/proposals/{a3['id']}/assess")
    fh({"assess_result": ""})
    qb = B.call("POST", f"/proposals/{b3['id']}/assess")
    eq_pair("assess retry status", qa[0], qb[0])
    eq_pair("assess retry keys", keys(qa[1]), keys(qb[1]))
    # 202 + the PRE-retry state + the assess:"queued" marker (TF11);
    # the ids legitimately differ per app
    qa_body = dict(qa[1], id="?")
    qb_body = dict(qb[1], id="?")
    assert qa_body == qb_body
    # the per-day cap is spent by the WORKER, not the route (TF11):
    # an over-cap assess answers 202 anyway and lands assess_failed with
    # "daily assessment cap" as the row error (real-forge counterpart is
    # unit-tested in test_forge_tf9; the fake must behave the same).
    fh({"assessments_today": 999, "assess_result": "fail"})
    b4 = B.call("POST", "/proposals", {"need": "cap probe", "examples": [],
                                       "persona": "u",
                                       "existing_tool_names": []})[1]
    B.wait(f"/proposals/{b4['id']}", ("assess_failed",))
    rowb = B.call("GET", f"/proposals/{b4['id']}")[1]
    assert "daily assessment cap" in str(rowb.get("error"))
    assert rowb.get("option") is None
    fh({"assessments_today": 0, "assess_result": ""})

    # ── retire + config test (last: consumes the script tail) ────────────
    ra = A.call("DELETE", "/tools/tiny_sum")
    rb = B.call("DELETE", "/tools/mail_watcher")
    eq_pair("DELETE tool status", ra[0], rb[0])
    eq_pair("DELETE tool keys", keys(ra[1]), keys(rb[1]))
    eq_pair("DELETE retired tool",
            A.call("DELETE", "/tools/tiny_sum")[0],
            B.call("DELETE", "/tools/mail_watcher")[0])
    ca, cb = A.call("POST", "/config/test", {}), B.call("POST", "/config/test", {})
    eq_pair("config test status", ca[0], cb[0])
    eq_pair("config test keys", keys(ca[1]), keys(cb[1]))


def test_route_set_matches_shared_admin_routes(tmp_path):
    """The fake must expose EXACTLY the real forge's admin route set (the
    hub proxies these 1:1); per-app extras (/broker, /egress vs /__test*,
    /mcp) are filtered out."""
    import importlib.util

    from forge.app.main import create_app
    svc = create_app(key="x", data_dir=str(tmp_path / "rt"),
                     cloud=lambda: ScriptedCloud([]), local=None,
                     runner=None, allow_fake=True)
    real_routes = set()
    for r in svc.admin.routes:
        for m in getattr(r, "methods", None) or set():
            if m in ("GET", "POST", "PUT", "DELETE"):
                real_routes.add((m, r.path))
    real_routes -= {("POST", "/broker/{token}"), ("POST", "/egress/{token}")}

    spec = importlib.util.spec_from_file_location("fake_forge_mod", FAKE)
    fake_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fake_mod)
    fake_routes = set()
    for r in fake_mod.build_app("k").routes:
        for m in getattr(r, "methods", None) or set():
            if m in ("GET", "POST", "PUT", "DELETE"):
                fake_routes.add((m, r.path))
    fake_shared = {x for x in fake_routes
                   if not x[1].startswith("/__test")
                   and x[1] not in ("/mcp", "/docs", "/redoc",
                                    "/openapi.json",
                                    "/docs/oauth2-redirect")}
    assert real_routes == fake_shared, \
        f"only-real={sorted(real_routes - fake_shared)} " \
        f"only-fake={sorted(fake_shared - real_routes)}"
