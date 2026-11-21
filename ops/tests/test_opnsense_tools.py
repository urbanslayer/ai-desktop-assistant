"""Snapshot guard: the curated OPNsense allowlist must stay a subset of the
REAL tools/list of the pinned build (commit c2313b49076aa82f49f295079e5d1ee86b381e34,
OPNSENSE_READ_ONLY=true — captured 2026-11-21). If the pin changes and the
backend adds/renames tools, this test fails and the list must be re-audited."""
from __future__ import annotations

from ops.app.opnsense_tools import OPNSENSE_ALLOWLIST

# tools/list under OPNSENSE_READ_ONLY=true (74 tools; full mode has 145)
PINNED_RO_TOOLS = frozenset({
    "acme_get_settings",
    "cli_apply_changes",
    "cli_check_nfs",
    "cli_execute",
    "cli_fix_dmz_routing",
    "cli_fix_interface_blocking",
    "cli_reload_firewall",
    "cli_show_routing",
    "configure",
    "create_backup",
    "find_arp_by_hostname",
    "find_arp_by_interface",
    "find_arp_by_ip",
    "find_arp_by_mac",
    "find_device_by_mac",
    "find_device_by_name",
    "find_devices_on_vlan",
    "find_firewall_rules",
    "get_arp_stats",
    "get_devices_by_interface",
    "get_firewall_rule",
    "get_guest_devices",
    "get_interfaces",
    "get_vlan",
    "haproxy_backend_get",
    "haproxy_backend_health",
    "haproxy_backend_list",
    "haproxy_certificate_list",
    "haproxy_frontend_get",
    "haproxy_frontend_list",
    "haproxy_stats",
    "iac_list_resource_types",
    "iac_plan_deployment",
    "interface_get_config",
    "interface_list_overview",
    "list_arp_entries",
    "list_available_dnsbl",
    "list_backups",
    "list_dhcp_leases",
    "list_dns_blocklist",
    "list_firewall_rules",
    "list_vlans",
    "macro_analyze",
    "macro_delete",
    "macro_export",
    "macro_generate_tool",
    "macro_import",
    "macro_list",
    "macro_start_recording",
    "macro_stop_recording",
    "monit_get_settings",
    "monit_status",
    "nat_analyze_config",
    "nat_get_mode",
    "nat_list_outbound",
    "nat_list_port_forwards",
    "routing_diagnostics",
    "search_dns_blocklist",
    "ssh_backup_config",
    "ssh_batch_execute",
    "ssh_check_nfs_connectivity",
    "ssh_enable_intervlan_routing",
    "ssh_execute",
    "ssh_fix_dmz_routing",
    "ssh_fix_interface_blocking",
    "ssh_quick_dmz_fix",
    "ssh_reload_firewall",
    "ssh_restore_config",
    "ssh_show_pf_rules",
    "ssh_show_routing",
    "ssh_system_status",
    "ssh_test_vlan_connectivity",
    "system_get_settings",
    "test_connection",
})


def test_allowlist_subset_of_pinned_tool_list():
    unknown = sorted(OPNSENSE_ALLOWLIST - PINNED_RO_TOOLS)
    assert not unknown, f"allowlist names not in the pinned tool list: {unknown}"


def test_pinned_snapshot_size():
    assert len(PINNED_RO_TOOLS) == 74
