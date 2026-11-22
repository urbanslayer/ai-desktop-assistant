"""Explicit read-only allowlist for the OPNsense backend (vespo92/OPNSenseMCP).

The server (pinned commit c2313b49076aa82f49f295079e5d1ee86b381e34) lists 145
tools and annotates none of them read-only, so the annotation-based filter
cannot be used here. This is the curated list demanded by docs/HOMELAB.md:
built from the real ``tools/list`` of the pinned build with
``OPNSENSE_READ_ONLY=true`` (74 visible), then cut down to tools whose whole
reachable code path is read-only — verified name by name in the source of the
pinned commit (each entry's comment records the API call / code path).

"GET" below means ``this.client.get(<path>)`` in ``src/``. A handful of
read-only paths go through OPNsense's UI *grid-search* endpoints (POST
``searchArp``/``searchLease``/``searchItem``); those carry only query
parameters and change nothing on the firewall — they are called out per entry.

Denying on top of this list (and asserted by ops/tests/test_opnsense_tools.py):
every ``cli_*`` (CLI executor) tool, every ``ssh_*`` tool, all NAT-over-SSH
``nat_*`` tools (they read/write /conf/config.xml over SSH — no SSH credentials
are ever configured), ``configure``/``create_backup``/``restore_backup``/
``list_backups`` (backup plugin), ``macro_delete``/``macro_import``/
``macro_generate_tool``/``macro_start_recording``/``macro_stop_recording``/
``macro_play`` and everything create/update/delete/apply/reload/restore.
"""

# name -> evidence (source of pinned commit c2313b4, Nov 2026)
OPNSENSE_READONLY_TOOLS: dict[str, str] = {
    # --- connection / system -------------------------------------------------
    "test_connection": "GET /core/firmware/info only (src/api/client.ts testConnection)",
    "system_get_settings": "GET loop over settings endpoints (src/resources/system/settings.ts getAllSettings)",
    # --- interfaces / VLAN ---------------------------------------------------
    "get_interfaces": "GET /interfaces/vlan_settings/get (src/resources/vlan.ts getAvailableInterfaces)",
    "get_vlan": "vlan.list() -> GET vlan_settings/get (+ POST searchItem grid read); local filter by tag",
    "list_vlans": "vlan.list(): GET /interfaces/vlan_settings/get + POST /interfaces/vlan_settings/searchItem (grid search, query-only)",
    "interface_get_config": "GET /interfaces/settings/get|/interfaces/<n>/get|vlan_settings/getItem (src/resources/network/interfaces.ts)",
    "interface_list_overview": "GET /interfaces/overview/list (diagnostics fallback also GET; interfaces.ts listOverview)",
    # --- ARP / devices -------------------------------------------------------
    "list_arp_entries": "GET /diagnostics/interface/getArp; fallback POST searchArp is a query-only grid search (arp.ts list)",
    "find_arp_by_ip": "arp.list() + local filter (arp.ts findByIp)",
    "find_arp_by_mac": "arp.list() + local filter (arp.ts findByMac)",
    "find_arp_by_hostname": "arp.list() + local filter (arp.ts findByHostname)",
    "find_arp_by_interface": "arp.list() + local filter (arp.ts findByInterface)",
    "get_arp_stats": "arp.list() aggregation (arp.ts getStats)",
    "find_devices_on_vlan": "arp.list() + local VLAN-interface filter (arp.ts findOnVlan)",
    # --- DHCP leases ----------------------------------------------------------
    "list_dhcp_leases": "POST /dhcpv4/leases/searchLease (query-only grid search) + GET /dhcpv4/leases (leases.ts listLeases)",
    "find_device_by_mac": "leases.listLeases() + arp read, local filter (leases.ts findByMac)",
    "find_device_by_name": "leases.listLeases() + arp read, local filter (leases.ts findByHostname)",
    "get_guest_devices": "leases.listLeases() local filter (leases.ts getGuestLeases)",
    "get_devices_by_interface": "leases per-interface list (leases.ts getLeasesByInterface)",
    # --- firewall rules --------------------------------------------------------
    "list_firewall_rules": "GET /firewall/filter/get (rule.ts list/getAllRules); legacy path GET ruleStats + POST searchRule (query-only)",
    "get_firewall_rule": "GET /firewall/filter/getRule/<uuid> (rule.ts get)",
    "find_firewall_rules": "rule.list() + local description filter (rule.ts findByDescription)",
    "routing_diagnostics": "read-only aggregation: interfaces list/get config, system_get_settings, GET /diagnostics/interface/getRoutes, GET /firewall/nat/get (src/resources/diagnostics/routing.ts runDiagnostics; applyAllChanges is NOT reachable from it)",
    # --- DNS / unbound blocklist ----------------------------------------------
    "list_dns_blocklist": "GET /unbound/settings/get (src/resources/services/dns/blocklist.ts list)",
    "search_dns_blocklist": "list() + local pattern filter (blocklist.ts searchBlocklist)",
    "list_available_dnsbl": "GET /unbound/settings/get (blocklist.ts getAvailableDnsblLists)",
    # --- HAProxy (settings reads only) -----------------------------------------
    "haproxy_backend_list": "GET /haproxy/settings/searchBackends (services/haproxy/index.ts listBackends)",
    "haproxy_backend_get": "GET /haproxy/settings/getBackend/<uuid> (+ searchAcls/Servers GETs)",
    "haproxy_frontend_list": "GET /haproxy/settings/searchFrontends (listFrontends)",
    "haproxy_frontend_get": "GET /haproxy/settings/getFrontend/<uuid> (+ GETs)",
    "haproxy_stats": "GET /haproxy/statistics/counters (index.ts getStats)",
    "haproxy_backend_health": "haproxy.getStats() -> GET /haproxy/statistics/counters (getBackendHealth)",
    "haproxy_certificate_list": "GET /trust/cert/search (listCertificates)",
    # --- monit / acme settings reads -------------------------------------------
    "monit_get_settings": "GET /monit/settings/get (services/monitoring/monit.ts)",
    "monit_status": "GET /monit/status/get + GET /monit/service/status (monit.ts getStatus)",
    "acme_get_settings": "GET /acmeclient/settings/get (services/acme/client.ts getOverview)",
    # --- local-only reads (no firewall API/CLI/SSH at all) ----------------------
    "iac_list_resource_types": "static registry listing, no API call (src/index.ts listResourceTypes)",
    "macro_list": "local macro store read (src/macro/recorder.ts listMacros -> storage.ts fs read)",
    "macro_export": "local macro store read (storage.ts exportAll reads JSON files)",
    "macro_analyze": "local analysis of a stored macro (src/macro/analyzer.ts)",
}

OPNSENSE_ALLOWLIST: frozenset[str] = frozenset(OPNSENSE_READONLY_TOOLS)

# Categories that must stay denied (asserted by tests): name prefixes.
DENY_NAME_PREFIXES = ("cli_", "ssh_", "nat_", "create_", "delete_", "update_",
                      "add_", "remove_", "apply_", "restore_", "reload_",
                      "configure", "set_", "start_", "stop_", "restart_",
                      "renew_", "revoke_", "import_", "block_", "enable_")
