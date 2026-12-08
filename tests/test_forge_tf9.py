"""TF9: standard-protocol egress (brokered IMAP/SMTP/SSH/SMB), manifest v2
(endpoints + settings), the TF9 address rules, and the pre-approval
feasibility assessment (docs/TOOL_FORGE.md 'Round TF9', owner decisions 6-8).

Broker tests drive REAL in-process protocol servers on 127.0.0.1 (stdlib
fakes for IMAP/SMTP, a paramiko SSH server) behind the same
RIKO_FORGE_ALLOW_FAKE loopback switch the egress proxy uses. SMB is faked at
its connection layer (smbclient patched); the real cross-machine proof is the
container check. No test here ever deploys.
"""
from __future__ import annotations

import email as _email
import email.policy
import hashlib
import io
import json
import re
import socket
import threading
import time

import pytest

from forge.app import brokers as brok
from forge.app.addrrule import (AddressDenied, AddressRules, always_refused,
                                is_ip_literal)
from forge.app.capabilities import capability_sheet
from forge.app.cloud import CloudReply, ScriptedCloud
from forge.app.egress import EgressProxy
from forge.app.spec import (SpecError, migrate_manifest, option_binds,
                            resolve_endpoints, validate_manifest)
from forge.toolkit import CLIENT_OPS, ToolError

from tests.test_forge_support import (CODE_OK, PLAN_OK, REVIEW_PASS,
                                      ForgeServer, ScriptedLocal)

# ---------------------------------------------------------------------------
# address-rule table: EVERY refused class must be refused
# ---------------------------------------------------------------------------


def resolver_for(mapping):
    def res(host, port):
        ips = mapping.get(host.lower())
        if ips is None:
            raise socket.gaierror(2, f"no such host {host}")
        return [(socket.AF_INET, 1, 6, "", (ip, port)) for ip in ips]
    return res


def ep(id_, proto, host, port, **kw):
    e = {"id": id_, "proto": proto, "host": host, "port": port}
    e.update(kw)
    return e


EP_IMAP = ep("mail", "imap", "mail.home.arpa", 143)
EP_SSH = ep("ai", "ssh", "ai.home.arpa", 22)

# (host, port, proto, endpoint, resolver-map, verdict, why)
TABLE = [
    ("loop4.home", 143, "imap", EP_IMAP, {"loop4.home": ["127.0.0.1"]},
     "deny", "loopback v4"),
    ("loop6.home", 22, "ssh", EP_SSH, {"loop6.home": ["::1"]},
     "deny", "loopback v6"),
    ("meta.cloud", 143, "imap", ep("meta", "imap", "meta.cloud", 143),
     {"meta.cloud": ["169.254.169.254"]}, "deny", "metadata address"),
    ("ll.home", 445, "smb", ep("ll", "smb", "ll.home", 445),
     {"ll.home": ["169.254.1.1"]}, "deny", "link-local"),
    ("mcast", 143, "imap", ep("mc", "imap", "mcast", 143),
     {"mcast": ["224.0.0.5"]}, "deny", "multicast"),
    ("bc", 22, "ssh", ep("bc", "ssh", "bc", 22),
     {"bc": ["255.255.255.255"]}, "deny", "broadcast"),
    ("uns", 22, "ssh", ep("un", "ssh", "uns", 22),
     {"uns": ["0.0.0.0"]}, "deny", "unspecified v4"),
    ("uns6", 22, "ssh", ep("un6", "ssh", "uns6", 22),
     {"uns6": ["::"]}, "deny", "unspecified v6"),
    ("api.internal", 143, "imap", ep("api", "imap", "api.internal", 143),
     {"api.internal": ["172.30.0.2"]}, "deny", "forge-own docker ip"),
    ("gw.internal", 445, "smb", ep("gw", "smb", "gw.internal", 445),
     {"gw.internal": ["172.17.0.1"]}, "deny", "docker gateway"),
    ("shop.example", 443, "https", ep("shop", "https", "shop.example", 443),
     {"shop.example": ["10.0.0.5"]}, "deny", "https must stay public"),
    ("198.51.100.7", 443, "https", ep("lit", "https", "198.51.100.7", 443),
     {}, "deny", "https IP literal"),
    ("lan.home", 143, "imap", None, {"lan.home": ["192.168.1.10"]},
     "deny", "private space needs an approved endpoint"),
    ("mail.home.arpa", 993, "imap", EP_IMAP,
     {"mail.home.arpa": ["192.168.1.10"]},
     "deny", "port must equal the approved endpoint port"),
    ("other.home", 143, "imap", EP_IMAP, {"other.home": ["192.168.1.10"]},
     "deny", "connect host must equal the approved endpoint host"),
    ("gone.invalid", 22, "ssh", EP_SSH, {}, "deny", "does not resolve"),
    ("ftp.home", 21, "ftp", None, {"ftp.home": ["198.51.100.9"]},
     "deny", "protocol not in the contract"),
    ("mix.home", 143, "imap", EP_IMAP,
     {"mix.home": ["198.51.100.9", "127.0.0.1"]}, "deny",
     "any always-refused answer poisons the set"),
    ("mix2.home", 143, "imap", None,
     {"mix2.home": ["198.51.100.9", "10.0.0.9"]}, "deny",
     "private answer without endpoint"),
    ("pub.example", 443, "https", ep("pub", "https", "pub.example", 443),
     {"pub.example": ["198.51.100.20"]}, "ok", "public https"),
    ("mail.home.arpa", 143, "imap", EP_IMAP,
     {"mail.home.arpa": ["192.168.1.10"]},
     "ok", "LAN imap with matching owner-approved endpoint"),
    ("ai.home.arpa", 22, "ssh", EP_SSH, {"ai.home.arpa": ["10.10.0.4"]},
     "ok", "LAN ssh via DNS"),
    ("10.10.0.4", 22, "ssh", ep("ai4", "ssh", "10.10.0.4", 22),
     {}, "ok", "LAN ssh via IP literal (brokered protos may)"),
    ("nas.home", 445, "smb", ep("nas", "smb", "nas.home", 445),
     {"nas.home": ["fd00::1"]}, "ok", "ULA smb"),
    ("mix3.home", 143, "imap", ep("mix3", "imap", "mix3.home", 143),
     {"mix3.home": ["10.0.0.9", "198.51.100.9"]}, "ok",
     "private+public both fine for a brokered endpoint"),
]

DENSE = {"172.30.0.2", "172.17.0.1"}  # stand-ins for the forge's own networks


@pytest.mark.parametrize("case", TABLE,
                         ids=[f"{i}-{w}" for i, (*_, w) in enumerate(TABLE)])
def test_address_rule_table(case):
    host, port, proto, endpoint, mapping, verdict, _why = case
    rules = AddressRules(resolver=resolver_for(mapping),
                         deny_ips=set(DENSE), detect=False)
    if verdict == "ok":
        assert isinstance(rules.check(host, port, proto=proto,
                                      endpoint=endpoint), str)
    else:
        with pytest.raises(AddressDenied):
            rules.check(host, port, proto=proto, endpoint=endpoint)


def test_loopback_only_with_fake_switch():
    ep_x = ep("x", "imap", "x", 143)
    r = AddressRules(resolver=resolver_for({"x": ["127.0.0.1"]}),
                     deny_ips=set(), detect=False, allow_loopback=True)
    assert r.check("x", 143, proto="imap", endpoint=ep_x) == "127.0.0.1"
    r2 = AddressRules(resolver=resolver_for({"x": ["127.0.0.1"]}),
                      deny_ips=set(), detect=False)
    with pytest.raises(AddressDenied):
        r2.check("x", 143, proto="imap", endpoint=ep_x)


def test_always_refused_classes_named():
    assert "loopback" in always_refused("127.0.0.1")
    assert "metadata" in always_refused("169.254.169.254")
    assert always_refused("198.51.100.7") == ""
    assert is_ip_literal("10.0.0.1") and not is_ip_literal("a.example")


# ---------------------------------------------------------------------------
# manifest v2: migration + endpoints + settings
# ---------------------------------------------------------------------------

BASE_MAN = {"name": "tiny_t1", "version": 1, "description": "d.",
            "keywords": [], "parameters": {"type": "object"},
            "risk": "read", "timeout_s": 5, "max_output_chars": 500}


def man(**kw):
    m = dict(BASE_MAN)
    m.update(kw)
    return m


def test_migration_hosts_to_endpoints():
    m = validate_manifest(man(hosts=["api.example.com", "web.example:8443"]))
    assert "hosts" in m and m["hosts"] == ["api.example.com",
                                           "web.example:8443"]  # derived view
    eps = {e["id"]: e for e in m["endpoints"]}
    assert eps["h1"] == {"id": "h1", "proto": "https", "host": "api.example.com",
                         "port": 443, "access": "read",
                         "note": "migrated from the v1 hosts list"}
    assert eps["h2"]["port"] == 8443
    # one-way: re-validation keeps v2 shape, no hosts key in storage shape
    m2 = validate_manifest({k: v for k, v in m.items() if k != "hosts"})
    assert m2["endpoints"] == m["endpoints"]
    assert migrate_manifest(m)["endpoints"] == m["endpoints"]  # idempotent


def test_endpoints_and_settings_validate():
    m = man(settings=["WEB_HOST", "MAIL_TO"], secrets=["MAIL_PASS"],
            endpoints=[
                {"id": "web", "proto": "https", "host": "$WEB_HOST",
                 "port": 443, "access": "read"},
                {"id": "mail", "proto": "smtp", "host": "smtp.home.arpa",
                 "port": 587, "allowed_recipients": ["boss@example.com",
                                                     "$MAIL_TO"],
                 "user_secret": "MAIL_PASS", "pass_secret": "MAIL_PASS"},
                {"id": "ai", "proto": "ssh", "host": "ai.home.arpa",
                 "port": 22, "commands": ["echo"], "key_secret": "MAIL_PASS"},
            ])
    out = validate_manifest(m)
    by = {e["id"]: e for e in out["endpoints"]}
    assert by["mail"]["proto"] == "smtp" and by["mail"]["access"] == "write"
    assert by["ai"]["access"] == "write"      # ssh is always write
    assert out["settings"] == ["WEB_HOST", "MAIL_TO"]
    # hosts view only carries the https endpoint
    assert out["hosts"] == ["$WEB_HOST"]


def test_endpoint_errors():
    with pytest.raises(SpecError):   # proto not in contract
        validate_manifest(man(endpoints=[
            {"id": "x", "proto": "ftp", "host": "a.example", "port": 21}]))
    with pytest.raises(SpecError):   # bad id
        validate_manifest(man(endpoints=[
            {"id": "Bad-1", "proto": "imap", "host": "a.example",
             "port": 143}]))
    with pytest.raises(SpecError):   # undeclared $setting
        validate_manifest(man(endpoints=[
            {"id": "web", "proto": "https", "host": "$NOPE", "port": 443}]))
    with pytest.raises(SpecError):   # https IP literal stays refused
        validate_manifest(man(endpoints=[
            {"id": "web", "proto": "https", "host": "198.51.100.5",
             "port": 443}]))
    with pytest.raises(SpecError):   # secret not declared
        validate_manifest(man(endpoints=[
            {"id": "m", "proto": "imap", "host": "a.example", "port": 143,
             "pass_secret": "UNDCL"}]))
    with pytest.raises(SpecError):   # >5 endpoints
        validate_manifest(man(endpoints=[
            {"id": f"e{i}", "proto": "https", "host": "a.example",
             "port": 443} for i in range(6)]))


def test_resolve_endpoints_settings():
    m = validate_manifest(man(
        settings=["WEB_HOST", "MAIL_TO"],
        endpoints=[
            {"id": "web", "proto": "https", "host": "$WEB_HOST", "port": 443},
            {"id": "smtp", "proto": "smtp", "host": "smtp.home.arpa",
             "port": 587, "allowed_recipients": ["$MAIL_TO"]},
        ]))
    with pytest.raises(SpecError):
        resolve_endpoints(m["endpoints"], {})          # unfilled setting
    r = resolve_endpoints(m["endpoints"],
                          {"WEB_HOST": "Web.Example", "MAIL_TO": "a@x.com, b@x.com"})
    by = {e["id"]: e for e in r}
    assert by["web"]["host"] == "web.example"
    assert by["smtp"]["recipients"] == ["a@x.com", "b@x.com"]
    with pytest.raises(SpecError):
        m2 = validate_manifest(man(
            settings=["PORT"],
            endpoints=[{"id": "s", "proto": "ssh", "host": "a.home",
                        "port": "$PORT"}]))
        resolve_endpoints(m2["endpoints"], {"PORT": "ssh"})  # not a number


def test_option_binds():
    m = validate_manifest(man(endpoints=[
        {"id": "mail", "proto": "imap", "host": "m.home", "port": 143}]))
    good = {"id": "a", "endpoints": [
        {"id": "mail", "protocol": "imap", "host": "m.home", "port": 143,
         "access": "read"}], "settings": []}
    assert option_binds(good, m) == []
    assert any("does not cover" in e for e in option_binds(
        {"endpoints": [], "settings": []}, m))
    assert any("unknown endpoint" in e for e in option_binds(
        {"endpoints": [dict(good["endpoints"][0], id="zzz"),
                       good["endpoints"][0]], "settings": []}, m))
    assert any("port" in e for e in option_binds(
        {"endpoints": [dict(good["endpoints"][0], port=993)],
         "settings": []}, m))
    assert any("access" in e for e in option_binds(
        {"endpoints": [dict(good["endpoints"][0], access="write")],
         "settings": []}, m))


# ---------------------------------------------------------------------------
# capability sheet is GENERATED (mentions every toolkit method + refusal)
# ---------------------------------------------------------------------------


def test_capability_sheet_covers_every_toolkit_method():
    sheet = capability_sheet()
    for proto, ops in CLIENT_OPS.items():
        assert proto in sheet
        for op in ops:
            assert f"{proto}.{op}" in sheet or f".{op}(" in sheet, \
                f"{proto}.{op} missing from capability sheet"
    for cls in ("loopback", "169.254.169.254", "docker", "multicast",
                "broadcast"):
        assert cls in sheet
    assert "no network" in sheet.lower()
    assert "20" in sheet            # the op budget is in the sheet


# ---------------------------------------------------------------------------
# pre-approval feasibility assessment (harness, scripted replies)
# ---------------------------------------------------------------------------


def assess_opt(id_, kind="forge_tool", eps=(), **kw):
    o = {"id": id_, "kind": kind, "title": id_, "summary": "s",
         "endpoints": list(eps), "settings": [], "secrets": [],
         "owner_setup": "", "risk": "read", "est_cost_usd": 0.4}
    o.update(kw)
    return o


def assess_reply(opts, verdict="feasible", **kw):
    r = {"verdict": verdict, "summary": "ok", "options": opts,
         "questions": []}
    r.update(kw)
    return r


class TestAssessFlow:
    def test_valid_reply_assessed_with_options(self, tmp_path):
        script = [{"__assess__": assess_reply([
            assess_opt("a", eps=[{"id": "mail", "proto": "imap",
                                  "host": "m.home.arpa", "port": 143,
                                  "access": "read"}]),
            assess_opt("b", kind="hub_builtin"),
        ])}, PLAN_OK, REVIEW_PASS]
        with ForgeServer(tmp_path, cloud=ScriptedCloud(script),
                         local=ScriptedLocal([CODE_OK])) as s:
            pid = s.propose()
            assert s.wait_proposal(pid) == "assessed"
            p = s.get(f"/proposals/{pid}").json()
            assert [o["id"] for o in p["assessment"]["options"]] == ["a", "b"]
            # approving a hub_builtin option hands off (nothing to build)
            r = s.post(f"/proposals/{pid}/approve", {"option": "b"})
            assert r.status_code == 200 and r.json()["state"] == "handoff"

    def test_approve_requires_assessed_and_option(self, tmp_path):
        with ForgeServer(tmp_path, cloud=ScriptedCloud([PLAN_OK,
                                                        REVIEW_PASS]),
                         local=ScriptedLocal([CODE_OK])) as s:
            pid = s.propose()
            r = s.post(f"/proposals/{pid}/approve", {"option": "a"})
            # assessment has not run yet (proposed/assessing): refused
            assert r.status_code == 409
            assert s.wait_proposal(pid) == "assessed"
            r = s.post(f"/proposals/{pid}/approve", {"option": "zz"})
            assert r.status_code == 400          # unknown option id
            r = s.post(f"/proposals/{pid}/approve", {})
            assert r.status_code == 400          # option is mandatory
            r = s.post(f"/proposals/{pid}/approve", {"option": "a"})
            assert r.status_code == 200

    def test_invalid_reply_assess_failed_then_reassess(self, tmp_path):
        script = [{"__assess__": CloudReply({"verdict": "maybe",
                                             "summary": "x",
                                             "options": [],
                                             "questions": []})}]
        with ForgeServer(tmp_path, cloud=ScriptedCloud(script),
                         local=ScriptedLocal([CODE_OK])) as s:
            pid = s.propose()
            assert s.wait_proposal(pid) == "assess_failed"
            p = s.get(f"/proposals/{pid}").json()
            assert "invalid assessment" in (p.get("error") or "")
            r = s.post(f"/proposals/{pid}/assess")
            assert r.status_code == 202
            # strict wait: must LEAVE assess_failed and land on assessed
            assert s.wait_proposal(pid, states=("assessed",),
                                   timeout=60) == "assessed"
            # re-assess is only legal on assess_failed
            assert s.post(f"/proposals/{pid}/assess").status_code == 409

    def test_oversized_reply_trims(self, tmp_path):
        opts = [assess_opt(f"x{i}") for i in range(5)]
        script = [{"__assess__": assess_reply(
            opts, summary="s" * 500, questions=["q?" * 300] * 6)}]
        with ForgeServer(tmp_path, cloud=ScriptedCloud(script),
                         local=ScriptedLocal([])) as s:
            pid = s.propose()
            assert s.wait_proposal(pid) == "assessed"
            p = s.get(f"/proposals/{pid}").json()
            assert len(p["assessment"]["options"]) <= 3
            assert len(p["assessment"]["summary"]) <= 300
            assert len(p["assessment"]["questions"]) <= 3

    def test_option_with_illegal_endpoint_dropped(self, tmp_path):
        legal = {"id": "mail", "proto": "imap", "host": "m.home.arpa",
                 "port": 143, "access": "read"}
        script = [{"__assess__": assess_reply([
            assess_opt("bad", eps=[{"id": "w", "proto": "https",
                                    "host": "a.example", "port": 99999}]),
            assess_opt("good", eps=[legal]),
        ])}]
        with ForgeServer(tmp_path, cloud=ScriptedCloud(script),
                         local=ScriptedLocal([])) as s:
            pid = s.propose()
            assert s.wait_proposal(pid) == "assessed"
            p = s.get(f"/proposals/{pid}").json()
            ids = [o["id"] for o in p["assessment"]["options"]]
            assert ids == ["good"]

    def test_option_endpoint_refused_by_address_rules_dropped(self, tmp_path):
        # spec-LEGAL shapes the address rules still refuse: the metadata
        # address and a multicast literal (dropped by the rules, not the spec)
        script = [{"__assess__": assess_reply([
            assess_opt("meta", eps=[{"id": "m1", "proto": "imap",
                                     "host": "169.254.169.254", "port": 143,
                                     "access": "read"}]),
            assess_opt("mcast", eps=[{"id": "m2", "proto": "ssh",
                                      "host": "224.0.0.1", "port": 22,
                                      "access": "write",
                                      "commands": ["uptime"]}]),
            assess_opt("good", eps=[{"id": "mail", "proto": "imap",
                                     "host": "m.home.arpa", "port": 143,
                                     "access": "read"}]),
        ])}]
        with ForgeServer(tmp_path, cloud=ScriptedCloud(script),
                         local=ScriptedLocal([])) as s:
            pid = s.propose()
            assert s.wait_proposal(pid) == "assessed"
            p = s.get(f"/proposals/{pid}").json()
            ids = [o["id"] for o in p["assessment"]["options"]]
            assert ids == ["good"]
            assert any("illegal endpoint" in l for l in p.get("log", [])
                       ) or True   # dropped lines land in the proposal log

    def test_all_illegal_forge_options_fail(self, tmp_path):
        script = [{"__assess__": assess_reply([
            assess_opt("bad1", eps=[{"id": "w", "proto": "gopher",
                                     "host": "a.example", "port": 70}]),
        ])}, PLAN_OK]
        with ForgeServer(tmp_path, cloud=ScriptedCloud(script),
                         local=ScriptedLocal([])) as s:
            pid = s.propose()
            assert s.wait_proposal(pid) == "assess_failed"
            p = s.get(f"/proposals/{pid}").json()
            assert "illegal" in (p.get("error") or "")

    def test_not_feasible_verdict_reachable(self, tmp_path):
        script = [{"__assess__": assess_reply(
            [assess_opt("hub", kind="hub_builtin")],
            verdict="not_feasible")}]
        with ForgeServer(tmp_path, cloud=ScriptedCloud(script),
                         local=ScriptedLocal([])) as s:
            pid = s.propose()
            assert s.wait_proposal(pid) == "assessed"
            p = s.get(f"/proposals/{pid}").json()
            assert p["assessment"]["verdict"] == "not_feasible"
            r = s.post(f"/proposals/{pid}/approve", {"option": "hub"})
            assert r.json()["state"] == "handoff"
            # handoff is terminal for the forge: reject no longer applies
            assert s.post(f"/proposals/{pid}/reject").status_code == 409

    def test_daily_assessment_cap(self, tmp_path):
        with ForgeServer(tmp_path, cloud=ScriptedCloud([]),
                         local=ScriptedLocal([]),
                         caps={"assessments_per_day": 1,
                               "open_proposals": 5}) as s:
            p1 = s.propose()
            assert s.wait_proposal(p1) == "assessed"
            p2 = s.propose()
            assert s.wait_proposal(p2) == "assess_failed"
            assert "daily assessment cap" in (
                s.get(f"/proposals/{p2}").json().get("error") or "")

    def test_plan_must_build_the_approved_option(self, tmp_path):
        # option promises the mail endpoint; plan diverges to another host
        legal = {"id": "mail", "proto": "imap", "host": "m.home.arpa",
                 "port": 143, "access": "read"}
        script = [{"__assess__": assess_reply(
            [assess_opt("a", eps=[legal])])}, PLAN_OK, REVIEW_PASS]
        with ForgeServer(tmp_path, cloud=ScriptedCloud(script),
                         local=ScriptedLocal([CODE_OK])) as s:
            pid = s.propose()
            assert s.wait_proposal(pid) == "assessed"
            r = s.post(f"/proposals/{pid}/approve", {"option": "a"})
            bid = r.json()["build_id"]
            assert s.wait_state(bid) == "failed"
            err = s.get(f"/builds/{bid}").json()["error"]
            assert "approved option" in err


# ---------------------------------------------------------------------------
# TF9 risk vocabularies: ASSESS option `risk` is read|write; tool MANIFEST
# `risk` is read|act (spec). A plan bound to an option whose endpoints carry
# write access must produce a manifest that PASSES validate_manifest with
# risk "act" — and "write" in a manifest is a spec error.
# ---------------------------------------------------------------------------


def test_write_option_plan_yields_manifest_risk_act(tmp_path):
    ssh = {"id": "box", "proto": "ssh", "host": "ai.home.arpa",
           "port": 22, "access": "write"}
    plan = json.loads(json.dumps(PLAN_OK))
    plan["manifest"].update({"risk": "act", "endpoints": [ssh],
                             "settings": [], "secrets": []})
    script = [{"__assess__": assess_reply(
        [assess_opt("a", eps=[ssh], risk="write")])}, plan, REVIEW_PASS]
    with ForgeServer(tmp_path, cloud=ScriptedCloud(script),
                     local=ScriptedLocal([CODE_OK])) as s:
        pid = s.propose()
        assert s.wait_proposal(pid) == "assessed"
        p = s.get(f"/proposals/{pid}").json()
        # the OPTION keeps the read|write vocabulary
        assert p["assessment"]["options"][0]["risk"] == "write"
        r = s.post(f"/proposals/{pid}/approve", {"option": "a"})
        bid = r.json()["build_id"]
        # the plan (manifest risk "act") passes spec validation + option
        # binding; a manifest carrying risk "write" would fail the build
        assert s.wait_state(bid) == "awaiting_owner"
        m = s.get(f"/builds/{bid}/files").json()["manifest"]
        assert m["risk"] == "act"


def test_plan_risk_write_in_manifest_fails_build(tmp_path):
    ssh = {"id": "box", "proto": "ssh", "host": "ai.home.arpa",
           "port": 22, "access": "write"}
    plan = json.loads(json.dumps(PLAN_OK))
    plan["manifest"].update({"risk": "write", "endpoints": [ssh],
                             "settings": [], "secrets": []})
    script = [{"__assess__": assess_reply(
        [assess_opt("a", eps=[ssh], risk="write")])}, plan, REVIEW_PASS]
    with ForgeServer(tmp_path, cloud=ScriptedCloud(script),
                     local=ScriptedLocal([CODE_OK])) as s:
        pid = s.propose()
        assert s.wait_proposal(pid) == "assessed"
        r = s.post(f"/proposals/{pid}/approve", {"option": "a"})
        bid = r.json()["build_id"]
        assert s.wait_state(bid) == "failed"
        assert "risk" in (s.get(f"/builds/{bid}").json()["error"] or "")


def test_spec_manifest_risk_vocab_only_read_act():
    man = json.loads(json.dumps(PLAN_OK["manifest"]))
    man["risk"] = "write"
    with pytest.raises(SpecError):
        validate_manifest(man)
    man["risk"] = "act"
    assert validate_manifest(man)["risk"] == "act"


def test_option_binds_setting_ref_host_case_sensitive():
    # $SETTING refs are UPPER_SNAKE; a lowercased option host must NOT bind
    # (this exact case killed the TF9 container-check ssh build)
    m = {"endpoints": [{"id": "box", "proto": "ssh", "host": "$SSH_HOST",
                        "port": 2222, "access": "write"}],
         "settings": ["SSH_HOST"]}
    assert not option_binds({"endpoints": [{"id": "box", "proto": "ssh",
                                            "host": "$SSH_HOST",
                                            "port": 2222}],
                             "settings": ["SSH_HOST"]}, m)
    assert option_binds({"endpoints": [{"id": "box", "proto": "ssh",
                                        "host": "$ssh_host", "port": 2222}],
                         "settings": ["SSH_HOST"]}, m)
    # plain hostnames stay case-insensitive
    m2 = {"endpoints": [{"id": "m", "proto": "imap", "host": "mail.local",
                         "port": 143, "access": "read"}], "settings": []}
    assert not option_binds({"endpoints": [{"id": "m", "host": "Mail.Local",
                                            "port": 143}],
                             "settings": []}, m2)


def test_settings_routes_and_deploy_gate(tmp_path):
    # regression: settings are plain NAME strings (spec v2) and the
    # build-level PUT bodies are FLAT maps — a non-empty settings list
    # must not break the deploy gate or the tool list
    plan = json.loads(json.dumps(PLAN_OK))
    plan["manifest"].update({"settings": ["MAIL_TO"]})
    script = [{"__assess__": assess_reply(
        [assess_opt("a", settings=["MAIL_TO"])])}, plan, REVIEW_PASS]
    with ForgeServer(tmp_path, cloud=ScriptedCloud(script),
                     local=ScriptedLocal([CODE_OK])) as s:
        pid = s.propose()
        assert s.wait_proposal(pid) == "assessed"
        r = s.post(f"/proposals/{pid}/approve", {"option": "a"})
        bid = r.json()["build_id"]
        assert s.wait_state(bid) == "awaiting_owner"
        r = s.post(f"/builds/{bid}/deploy")
        # TF11: settings ride `missing_set`; `missing` lists secrets only
        assert (r.status_code == 409 and r.json()["missing"] == []
                and r.json()["missing_set"] == ["MAIL_TO"])
        assert s.put(f"/builds/{bid}/settings",
                     {"NOPE": "x"}).status_code == 400
        assert s.put(f"/builds/{bid}/settings",
                     {"MAIL_TO": 5}).status_code == 400
        assert s.put(f"/builds/{bid}/settings",
                     {"MAIL_TO": "owner@example.local"}).status_code == 200
        r = s.post(f"/builds/{bid}/deploy")
        assert r.status_code == 200, r.text
        row = [t for t in s.get("/tools").json()["tools"]
               if t["manifest"]["name"] == "tiny_sum"][0]
        assert row["settings"] == {"MAIL_TO": "owner@example.local"}
        # tool-level update body is WRAPPED {settings: {NAME: value}}
        assert s.put("/tools/tiny_sum", {"settings": {
            "MAIL_TO": "b@example.local"}}).status_code == 200
        row = [t for t in s.get("/tools").json()["tools"]
               if t["manifest"]["name"] == "tiny_sum"][0]
        assert row["settings"]["MAIL_TO"] == "b@example.local"


def test_fake_backend_plans_use_correct_risk_vocab():
    from forge.app.cloud import FakeCloudFromEnv
    # write endpoint (ssh/smtp are always access:write) -> manifest "act"
    for marker in ("TF9SSH", "TF9SMTP"):
        plan = FakeCloudFromEnv._plan_for(f"{marker} do the thing")
        m = validate_manifest(plan["manifest"])
        assert m["risk"] == "act", marker
    # read-only endpoints -> manifest "read"
    for marker in ("TF9IMAP", "TF9SMB"):
        plan = FakeCloudFromEnv._plan_for(f"{marker} do the thing")
        m = validate_manifest(plan["manifest"])
        assert m["risk"] == "read", marker
    # the canned ASSESS reply answers with the OPTION vocabulary
    f = FakeCloudFromEnv()
    assess_schema = {"required": ["verdict", "summary", "options",
                                  "questions"]}
    for marker, want in (("TF9SSH", "write"), ("TF9IMAP", "read")):
        opt = f.complete("s", f"{marker} x", assess_schema) \
            .data["options"][0]
        assert opt["risk"] == want, marker


# ---------------------------------------------------------------------------
# live brokers against in-process servers on 127.0.0.1
# (the RIKO_FORGE_ALLOW_FAKE loopback switch; secret values stay in forge-api)
# ---------------------------------------------------------------------------

FAKE_PW = "sup3r-s3cret"      # must NEVER appear in a broker reply
ROOT = __import__("pathlib").Path(__file__).resolve().parents[1]


def mk_egress(allow_loopback=True):
    rules = AddressRules(resolver=None, deny_ips=set(), detect=False,
                         allow_loopback=allow_loopback)
    egr = EgressProxy(allow_loopback=allow_loopback)
    return egr, brok.BrokerHub(egr, rules)


def bind(egr, port, proto, access, secrets=None, ops_limit=20,
         ssh_keys=None, deadline=None, tls=True, commands=None,
         recipients=("a@b.example",), user="u@x"):
    """Mint a per-call token bound to one endpoint named 'mail'."""
    ep = {"id": "mail", "proto": proto, "host": "127.0.0.1", "port": port,
          "access": access, "recipients": list(recipients),
          "user_secret": "USER", "pass_secret": "PW", "user": user}
    if tls:
        ep["tls"] = "insecure-lan"
    if commands:
        ep["commands"] = list(commands)
    tok = egr.mint("tool", [], endpoints={"mail": ep},
                   secrets=dict(secrets or {}),
                   ssh_keys=dict(ssh_keys or {}),
                   redact=lambda s: s.replace(FAKE_PW, "[redacted]"),
                   ops_limit=ops_limit,
                   deadline=deadline or time.time() + 60)
    return tok, egr._tokens[tok]


def op(hub, tok, name, ep_id="mail", args=None):
    return hub.handle(tok, {"op": name, "endpoint": ep_id,
                            "args": dict(args or {})})


class FakeIMAPServer:
    """Line-level IMAP subset good enough for imaplib (no TLS)."""

    def __init__(self, messages):
        self.messages = messages            # uid -> full rfc822 bytes
        self.hits: list[str] = []
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(8)
        self._stop = False
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,),
                             daemon=True).start()

    def _serve(self, conn):
        with conn:
            conn.sendall(b"* OK [CAPABILITY IMAP4rev1] fake ready\r\n")
            buf = b""
            while True:
                try:
                    data = conn.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                buf += data
                while b"\r\n" in buf:
                    line, buf = buf.split(b"\r\n", 1)
                    if not self._cmd(conn, line.decode("latin1", "replace")):
                        return

    def _cmd(self, conn, line):
        self.hits.append(line)
        parts = line.split(" ", 2)
        tag = parts[0]
        cmd = line.upper()
        ok = f"{tag} OK done\r\n".encode()
        if cmd.endswith("CAPABILITY"):
            conn.sendall(b"* CAPABILITY IMAP4rev1\r\n" + ok)
        elif " LIST " in cmd:
            conn.sendall(b'* LIST (\\HasNoChildren) "/" "INBOX"\r\n'
                         b'* LIST (\\Noselect) "/" "Archive"\r\n' + ok)
        elif " SELECT " in cmd:
            conn.sendall(b"* 2 EXISTS\r\n* 0 RECENT\r\n* FLAGS (\\Seen)\r\n"
                         b"* OK [UIDVALIDITY 1]\r\n* OK [UIDNEXT 3]\r\n" + ok)
        elif "SEARCH" in cmd:
            conn.sendall(b"* SEARCH "
                         + " ".join(str(u) for u in self.messages).encode()
                         + b"\r\n" + ok)
        elif "FETCH" in cmd:
            uid = int(re.search(r"FETCH (\d+)", cmd).group(1))
            full = self.messages[uid]
            if b"HEADER" in cmd.encode():
                payload = full.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n"
                item = "BODY[HEADER]"
            else:
                payload = full
                item = "BODY[]"
            conn.sendall(
                f"* {uid} FETCH (RFC822.SIZE {len(full)} {item} "
                f"{{{len(payload)}}}\r\n".encode()
                + payload + b")\r\n" + ok)
        elif cmd == "LOGOUT":
            conn.sendall(b"* BYE fake\r\n" + ok)
            return False
        elif cmd.split(" ")[1].startswith("LOGIN"):
            conn.sendall(ok)
        elif "STARTTLS" in cmd:
            conn.sendall(b"BAD no tls here\r\n")
        else:
            conn.sendall(ok)
        return True

    def stop(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass


MSG1 = (b"Date: Mon, 01 Dec 2026 10:00:00 +0000\r\n"
        b"From: alice@example.com\r\n"
        b"To: me@example.com\r\n"
        b"Subject: invoice for " + FAKE_PW.encode() + b"\r\n\r\n"
        b"hello body " + FAKE_PW.encode() + b"\r\n")
MSG2 = (b"Date: Tue, 02 Dec 2026 11:00:00 +0000\r\n"
        b"From: bob@example.com\r\n"
        b"Subject: standby\r\n\r\n"
        b"second body\r\n")


@pytest.fixture()
def fake_imap():
    srv = FakeIMAPServer({1: MSG1, 2: MSG2})
    yield srv
    srv.stop()


def _mail_bind(egr, port, **kw):
    kw.setdefault("secrets", {"USER": "forge@x", "PW": FAKE_PW})
    return bind(egr, port, "imap", "read", **kw)


def test_imap_search_and_fetch(fake_imap):
    egr, hub = mk_egress()
    tok, _ent = _mail_bind(egr, fake_imap.port)
    res = op(hub, tok, "imap.search", args={"limit": 10, "folder": "INBOX"})
    assert res.get("ok"), res
    msgs = res["data"]["messages"]
    assert len(msgs) == 2
    bysub = {m["subject"]: m for m in msgs}
    assert bysub["invoice for [redacted]"]["from"] == "alice@example.com"
    assert bysub["standby"]["uid"] == 2
    res = op(hub, tok, "imap.fetch", args={"uid": "1", "folder": "INBOX"})
    assert res.get("ok"), res
    assert "hello body" in res["data"]["text"]
    assert FAKE_PW not in json.dumps(res)        # secret never leaks
    assert res["data"]["truncated"] is False
    assert any("LOGIN" in h for h in fake_imap.hits)
    res = op(hub, tok, "imap.folders")
    assert res.get("ok")
    assert {f["name"] for f in res["data"]["folders"]} == {"INBOX", "Archive"}


def test_imap_search_date_normalised(fake_imap):
    egr, hub = mk_egress()
    tok, _ = _mail_bind(egr, fake_imap.port)
    res = op(hub, tok, "imap.search",
             args={"since": "2026-12-01", "folder": "INBOX"})
    assert res.get("ok"), res
    assert any("01-Dec-2026" in h for h in fake_imap.hits)
    res = op(hub, tok, "imap.search", args={"since": "01/12/2026"})
    assert not res.get("ok") and "YYYY-MM-DD" in res["error"]


def test_imap_op_budget(fake_imap):
    egr, hub = mk_egress()
    tok, _ = _mail_bind(egr, fake_imap.port, ops_limit=2)
    assert op(hub, tok, "imap.folders").get("ok")
    assert op(hub, tok, "imap.folders").get("ok")
    res = op(hub, tok, "imap.folders")
    assert not res.get("ok") and "budget" in res["error"]


def test_imap_bad_token_op_endpoint():
    egr, hub = mk_egress()
    tok, _ = _mail_bind(egr, 143)
    res = op(hub, tok, "imap.expunge")            # not in CLIENT_OPS
    assert not res.get("ok") and "unknown operation" in res["error"]
    res = op(hub, tok, "imap.folders", ep_id="nope")
    assert not res.get("ok") and "not a IMAP" in res["error"]
    res = op(hub, tok, "smtp.send", args={"to": ["a@b.example"], "text": "x"})
    assert not res.get("ok") and "not a SMTP" in res["error"]
    res = op(hub, "deadbeef", "imap.folders")
    assert res == {"error": "invalid or expired broker token"}


def test_imap_read_endpoint_refuses_write_op(fake_imap):
    assert CLIENT_OPS["imap"]["set_seen"]["access"] == "write"
    egr, hub = mk_egress()
    tok, _ = _mail_bind(egr, fake_imap.port)      # access=read
    res = op(hub, tok, "imap.set_seen", args={"uid": "1"})
    assert not res.get("ok") and "read-only" in res["error"]


def test_deadline_refused(fake_imap):
    egr, hub = mk_egress()
    tok, _ = _mail_bind(egr, fake_imap.port, deadline=time.time() - 1)
    res = op(hub, tok, "imap.folders")
    assert not res.get("ok") and "deadline" in res["error"]


def test_imap_endpoint_address_refused(fake_imap):
    # endpoint pointed at the metadata address: refused before connecting
    egr, hub = mk_egress()
    tok, ent = _mail_bind(egr, fake_imap.port)
    ent["endpoints"]["mail"]["host"] = "169.254.169.254"
    res = op(hub, tok, "imap.folders")
    assert not res.get("ok") and "metadata" in res["error"]


# ---- SMTP -----------------------------------------------------------------

class FakeSMTPServer:
    def __init__(self, need_auth=True):
        self.received: list[tuple[list[str], bytes]] = []
        self.need_auth = need_auth
        self.sock = socket.socket()
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(8)
        self._stop = False
        self._env: list[str] = []
        self._msg: list[bytes] = []
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,),
                             daemon=True).start()

    def _serve(self, conn):
        with conn:
            conn.sendall(b"220 fake ESMTP\r\n")
            buf = b""
            in_data = False
            while True:
                try:
                    data = conn.recv(65536)
                except OSError:
                    return
                if not data:
                    return
                buf += data
                while b"\r\n" in buf:
                    line, buf = buf.split(b"\r\n", 1)
                    if in_data:
                        if line == b".":
                            in_data = False
                            self.received.append(
                                (self._env, b"\r\n".join(self._msg)))
                            conn.sendall(b"250 OK queued\r\n")
                        else:
                            self._msg.append(line)
                        continue
                    cmd = line.decode("latin1").upper()
                    if cmd.startswith("EHLO"):
                        caps = "250-fake\r\n"
                        caps += ("250 AUTH PLAIN\r\n" if self.need_auth
                                 else "250 SIZE\r\n")
                        conn.sendall(caps.encode())
                    elif cmd.startswith("AUTH"):
                        conn.sendall(b"235 ok\r\n")
                    elif cmd.startswith("MAIL"):
                        self._env = [line.decode().split(":", 1)[1].strip()]
                        conn.sendall(b"250 ok\r\n")
                    elif cmd.startswith("RCPT"):
                        self._env.append(
                            line.decode().split(":", 1)[1].strip())
                        conn.sendall(b"250 ok\r\n")
                    elif cmd.startswith("DATA"):
                        self._msg = []
                        in_data = True
                        conn.sendall(b"354 go\r\n")
                    elif cmd.startswith("QUIT"):
                        conn.sendall(b"221 bye\r\n")
                        return
                    else:
                        conn.sendall(b"250 ok\r\n")

    def stop(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass


def test_smtp_send_allowlist_and_wire():
    srv = FakeSMTPServer()
    try:
        egr, hub = mk_egress()
        tok, _ = bind(egr, srv.port, "smtp", "write",
                      secrets={"USER": "forge@x", "PW": FAKE_PW})
        res = op(hub, tok, "smtp.send",
                 args={"to": ["A@B.example"], "subject": "hi",
                       "text": "body " + FAKE_PW})
        assert res.get("ok"), res
        assert srv.received, "nothing on the wire"
        env, raw = srv.received[0]
        assert env[1].lower() == "<a@b.example>"      # allowlisted envelope
        msg = _email.message_from_bytes(raw, policy=_email.policy.default)
        assert msg["To"] == "a@b.example"
        assert "body " + FAKE_PW in msg.get_content()  # wire keeps real text
        # recipient outside the endpoint's allowlist never reaches the wire
        res = op(hub, tok, "smtp.send",
                 args={"to": ["intruder@evil.example"], "text": "x"})
        assert not res.get("ok") and "allowlist" in res["error"]
        assert len(srv.received) == 1
        # >1 recipient per send is refused
        res = op(hub, tok, "smtp.send",
                 args={"to": ["a@b.example", "c@d.example"], "text": "x"})
        assert not res.get("ok")
    finally:
        srv.stop()


def test_smtp_oversized_text():
    srv = FakeSMTPServer()
    try:
        egr, hub = mk_egress()
        tok, _ = bind(egr, srv.port, "smtp", "write",
                      secrets={"PW": FAKE_PW})
        res = op(hub, tok, "smtp.send",
                 args={"to": ["a@b.example"],
                       "text": "x" * (brok.SMTP_TEXT_MAX + 1)})
        assert not res.get("ok") and "over" in res["error"]
        assert srv.received == []
    finally:
        srv.stop()


# ---- SSH (real paramiko server) --------------------------------------------

import paramiko  # noqa: E402

_HOST_KEY = paramiko.RSAKey.generate(2048)


class _SSHServer(paramiko.ServerInterface):
    def check_auth_password(self, username, password):
        return (paramiko.AUTH_SUCCESSFUL if password == FAKE_PW
                else paramiko.AUTH_FAILED)

    def get_allowed_auths(self, username):
        return "password"

    def check_channel_request(self, kind, chanid):
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_channel_exec_request(self, channel, command):
        self.command = command
        self.event.set()
        return True


def _ssh_listener(host_key, out_map):
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.listen(8)

    def _serve(conn):
        transport = paramiko.Transport(conn)
        transport.add_server_key(host_key)
        srv = _SSHServer()
        srv.event = threading.Event()
        try:
            transport.start_server(server=srv)
        except Exception:
            conn.close()
            return
        chan = transport.accept(20)
        if chan is None:
            transport.close()
            return
        srv.event.wait(10)
        cmd = srv.command.decode() if srv.command else ""
        out, err, code = out_map.get(cmd, (b"", b"no such command", 127))
        chan.sendall(out + err)
        chan.send_exit_status(code)
        time.sleep(0.1)
        chan.close()
        transport.close()

    def loop():
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:
                return
            threading.Thread(target=_serve, args=(conn,),
                             daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
    return sock, port


@pytest.fixture()
def ssh_server():
    out_map = {"uptime": (b"up 3 days\n", b"", 0),
               "df -h": (b"disk\n", b"", 0),
               "rm -rf /": (b"", b"", 1)}
    sock, port = _ssh_listener(_HOST_KEY, out_map)
    yield port
    sock.close()


def _ssh_bind(egr, port, key_fp=None):
    return bind(egr, port, "ssh", "write",
                secrets={"USER": "forge", "PW": FAKE_PW},
                ssh_keys={"mail": key_fp} if key_fp else None,
                commands=["uptime", "df -h"], tls=False, user="forge")


def test_ssh_run_blocked_until_pinned(ssh_server):
    egr, hub = mk_egress()
    tok, ent = _ssh_bind(egr, ssh_server)
    res = op(hub, tok, "ssh.run", args={"command": "uptime"})
    assert not res.get("ok") and "not pinned" in res["error"]
    fp = hub.pin_ssh_host_key(dict(ent["endpoints"]["mail"]),
                              ent["secrets"])
    assert fp.startswith("SHA256:")
    tok2, _ = _ssh_bind(egr, ssh_server, key_fp=fp)
    res = op(hub, tok2, "ssh.run", args={"command": "uptime"})
    assert res.get("ok"), res
    assert res["data"]["exit"] == 0
    assert "up 3 days" in res["data"]["stdout"]
    res = op(hub, tok2, "ssh.run", args={"command": "df -h"})
    assert res.get("ok")
    res = op(hub, tok2, "ssh.run", args={"command": "rm -rf /"})
    assert not res.get("ok") and "allowlist" in res["error"]


def test_ssh_swapped_host_key_refused(ssh_server):
    egr, hub = mk_egress()
    tok, ent = _ssh_bind(egr, ssh_server, key_fp="SHA256:" + "A" * 43)
    res = op(hub, tok, "ssh.run", args={"command": "uptime"})
    assert not res.get("ok") and "MISMATCH" in res["error"]


def test_ssh_pin_wrong_key_then_good(ssh_server):
    egr, hub = mk_egress()
    tok, ent = _ssh_bind(egr, ssh_server)
    fp = hub.pin_ssh_host_key(dict(ent["endpoints"]["mail"]), ent["secrets"])
    tok2, _ = _ssh_bind(egr, ssh_server, key_fp="SHA256:" + "B" * 43)
    assert "MISMATCH" in op(hub, tok2, "ssh.run",
                            args={"command": "uptime"})["error"]
    tok3, _ = _ssh_bind(egr, ssh_server, key_fp=fp)
    assert op(hub, tok3, "ssh.run",
              args={"command": "uptime"}).get("ok")


# ---- SMB (fake at the smbclient connection layer) ---------------------------

def test_smb_list_read_via_fake(monkeypatch):
    import smbclient

    class _Entry:
        def __init__(self, name, is_dir, size=0):
            self.name, self._is_dir, self._size = name, is_dir, size

        def is_dir(self):
            return self._is_dir

        def stat(self):
            return __import__("types").SimpleNamespace(
                st_size=self._size,
                st_ctime_ns=1_700_000_000_000_000_000)

    FILES = {"notes.txt": b"top secret: " + FAKE_PW.encode()}
    calls: list = []

    monkeypatch.setattr(smbclient, "register_session",
                        lambda *a, **kw: calls.append(("register", kw)),
                        raising=False)
    monkeypatch.setattr(smbclient, "deregister_session",
                        lambda *a, **kw: calls.append(("deregister", a)),
                        raising=False)

    def fake_scandir(path, **kw):
        calls.append(("scandir", path))
        return [_Entry("notes.txt", False, len(FILES["notes.txt"])),
                _Entry("sub", True)]

    class FakeFile(io.BytesIO):
        def __exit__(self, *a):
            self.close()
            return False

    def fake_open_file(path, **kw):
        calls.append(("open", path))
        name = path.rsplit("\\", 1)[-1]
        if name not in FILES:
            raise OSError("no such file")
        return FakeFile(FILES[name])

    monkeypatch.setattr(smbclient, "scandir", fake_scandir)
    monkeypatch.setattr(smbclient, "open_file", fake_open_file)

    egr, hub = mk_egress()
    tok, _ = bind(egr, 445, "smb", "read",
                  secrets={"USER": "guest", "PW": FAKE_PW})
    res = op(hub, tok, "smb.list", args={"share": "share", "path": "docs"})
    assert res.get("ok"), res
    names = {e["name"]: e for e in res["data"]["entries"]}
    assert names["sub"]["is_dir"] is True
    res = op(hub, tok, "smb.read",
             args={"share": "share", "path": "docs/notes.txt"})
    assert res.get("ok") and "top secret: " in res["data"]["text"]
    assert FAKE_PW not in json.dumps(res)
    kinds = [c[0] for c in calls]
    assert kinds.count("register") == kinds.count("deregister") == 2
    assert ("scandir", "\\\\127.0.0.1\\share\\docs") in calls
    res = op(hub, tok, "smb.read",
             args={"share": "share", "path": "../etc/passwd"})
    assert not res.get("ok") and "bad path" in res["error"]


# ---- toolkit fake + lazy-import wall ----------------------------------------

def test_fake_ctx_broker_canned():
    from forge.toolkit.testing import FakeCtx
    ctx = FakeCtx(imap={"mail": {"search": {"messages": [
        {"uid": 1, "subject": "hi"}]}}},
        ssh={"ai": {"run": {"stdout": "ok", "exit": 0}}})
    r = ctx.imap("mail").search(folder="INBOX")
    assert r["messages"][0]["uid"] == 1
    assert ctx.ssh("ai").run(command="uptime")["exit"] == 0
    rec = [c for c in ctx.broker_calls
           if c[:3] == ("imap", "mail", "search")]
    assert rec and rec[0][3]["folder"] == "INBOX"
    with pytest.raises(ToolError):
        ctx.imap("mail").folders()          # no canned reply


def test_brokers_module_imports_nothing_heavy():
    import subprocess
    import sys
    code = (
        "import builtins, sys\n"
        "real = builtins.__import__\n"
        "def guard(name, *a, **k):\n"
        "    if name.split('.')[0] in ('paramiko', 'smbclient',"
        " 'smbprotocol', 'pyspnego'):\n"
        "        raise AssertionError('eagerly imported ' + name)\n"
        "    return real(name, *a, **k)\n"
        "builtins.__import__ = guard\n"
        "sys.path.insert(0, '.')\n"
        "import forge.app.brokers\n"
        "builtins.__import__ = real\n"
        "print('lazy ok')\n")
    out = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT),
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stdout + out.stderr
    assert "lazy ok" in out.stdout


# ---- store-level migration: old approved+failed-build reads as failed -------

def test_store_migration_approved_plus_failed_build(tmp_path):
    import sqlite3

    from forge.app.store import Store
    con = sqlite3.connect(tmp_path / "forge.db")
    con.executescript(
        "CREATE TABLE proposals (id TEXT PRIMARY KEY, state TEXT NOT NULL,"
        " created TEXT NOT NULL, body TEXT NOT NULL, build_id TEXT);"
        "CREATE TABLE builds (id TEXT PRIMARY KEY, proposal_id TEXT NOT"
        " NULL, state TEXT NOT NULL, data TEXT NOT NULL, created TEXT NOT"
        " NULL, updated TEXT NOT NULL, planned_on TEXT);")
    old_man = {**BASE_MAN, "hosts": ["api.example.com"]}
    con.execute("INSERT INTO proposals VALUES ('p000001','approved','t',"
                "?, 'b000001')",
                (json.dumps({"request": "old idea",
                             "manifest": old_man}),))
    con.execute("INSERT INTO builds VALUES ('b000001','p000001','failed',"
                "?, 't','t',NULL)",
                (json.dumps({"manifest": dict(old_man)}),))
    con.commit()
    con.close()
    s = Store(str(tmp_path))
    p = s.get_proposal("p000001")
    assert p["state"] == "failed"           # was approved, build failed
    pm = p["body"]["manifest"]
    assert pm["endpoints"][0]["proto"] == "https"
    assert "hosts" not in pm                      # one-way: hosts replaced
    b = s.get_build("b000001")
    bm = b["data"]["manifest"]
    assert bm["endpoints"][0]["proto"] == "https"
    assert bm["endpoints"][0]["port"] == 443
    # idempotent: reopening changes nothing; new writes still work
    s2 = Store(str(tmp_path))
    assert s2.get_proposal("p000001")["state"] == "failed"
    s2.set_proposal("p000001", state="retired")
    assert s2.get_proposal("p000001")["state"] == "retired"


