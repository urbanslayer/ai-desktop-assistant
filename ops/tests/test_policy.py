"""Allowlist engine: readOnlyHint filtering, extra_allow, deny, opnsense
curated list + its deny-by-default categories."""
from __future__ import annotations

import pytest
from mcp.types import Tool, ToolAnnotations

from ops.app import opnsense_tools as OT
from ops.app.backends import allowed_tools, effective_allowlist, tool_read_only


def mk(name: str, ro: bool | None) -> Tool:
    return Tool(name=name, input_schema={"type": "object"},
                annotations=ToolAnnotations(read_only_hint=ro) if ro is not None else None)


TOOLS = [mk("get_a", True), mk("get_b", True), mk("delete_c", False),
         mk("no_annots", None), mk("extra_ok", False)]


def test_tool_read_only_helper():
    assert tool_read_only(mk("x", True))
    assert not tool_read_only(mk("x", False))
    assert not tool_read_only(mk("x", None))


def test_linux_annotation_filter_plus_extra_and_deny():
    sec = {"allow_readonly_annotated": True, "extra_allow": ["extra_ok"],
           "deny": ["get_b"]}
    allow = effective_allowlist("linux", sec, TOOLS)
    assert allow == {"get_a", "extra_ok"}
    names = [t.name for t in allowed_tools("linux", sec, TOOLS)]
    assert names == ["get_a", "extra_ok"]  # order of backend list preserved


def test_annotation_filter_can_be_disabled():
    sec = {"allow_readonly_annotated": False, "extra_allow": ["get_a"], "deny": []}
    assert effective_allowlist("proxmox", sec, TOOLS) == {"get_a"}


def test_opnsense_uses_curated_list_not_annotations():
    # even a readOnlyHint-annotated fake tool is NOT auto-allowed; the curated
    # list decides (and names irrelevant to this tool list are filtered out by
    # allowed_tools).
    sec = {"allow_readonly_annotated": True, "extra_allow": [], "deny": []}
    tools = [mk("list_arp_entries", False), mk("get_a", True)]
    allow = effective_allowlist("opnsense", sec, tools)
    assert "get_a" not in allow
    assert [t.name for t in allowed_tools("opnsense", sec, tools)] == ["list_arp_entries"]


def test_opnsense_extra_allow_and_deny_compose():
    sec = {"allow_readonly_annotated": True, "extra_allow": ["get_a"],
           "deny": ["list_arp_entries"]}
    allow = effective_allowlist("opnsense", sec, TOOLS)
    assert "get_a" in allow and "list_arp_entries" not in allow


def test_opnsense_deny_categories_absent_from_allowlist():
    """Every denied-by-default category must really be denied: no allowlist
    entry may match a deny-by-default prefix, and the famous dangerous tools
    must be missing."""
    for name in OT.OPNSENSE_ALLOWLIST:
        for prefix in OT.DENY_NAME_PREFIXES:
            assert not name.startswith(prefix), (name, prefix)
    for bad in ("cli_execute", "ssh_execute", "ssh_system_update",
                "nat_add_port_forward", "nat_list_port_forwards",
                "configure", "create_backup", "restore_backup",
                "firewall_create_rule", "firewall_delete_rule",
                "interface_apply_changes", "routing_apply_changes",
                "dhcp_leases_reload", "unbound_block_domain",
                "haproxy_read_diagnostics"):
        assert bad not in OT.OPNSENSE_ALLOWLIST, bad


def test_opnsense_allowlist_is_small_and_documented():
    assert 10 < len(OT.OPNSENSE_ALLOWLIST) < 60
    for name, evidence in OT.OPNSENSE_READONLY_TOOLS.items():
        assert len(evidence) > 20, f"missing source evidence for {name}"
