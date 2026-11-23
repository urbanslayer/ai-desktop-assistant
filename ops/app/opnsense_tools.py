"""Explicit read-only allowlist for the OPNsense backend (vespo92/OPNSenseMCP).

The server (pinned commit c2313b49076aa82f49f295079e5d1ee86b381e34) lists 145
tools and annotates none of them read-only, so the annotation-based filter
cannot be used here. This is the curated list demanded by docs/HOMELAB.md:
built from the real ``tools/list`` of the pinned build with
``OPNSENSE_READ_ONLY=true`` (74 visible), then cut down to tools whose whole
reachable code path is read-only — verified name by name in the source of the
pinned commit (each entry's comment records the API call / code path).

Everything below is judged against the BUILD-PATCHED source
(ops/patches/opnsense-25.7-readonly-ops.patch, applied in ops/Dockerfile):
 - OPNSENSE_READ_ONLY now allows POSTs that address a UI *grid-search*
   action (final path segment starts with ``search`` / ``search_``) with a
   body limited to the grid query params (current/rowCount/sort/
   searchPhrase) — OPNsense implements these pure reads as POSTs, so the
   upstream blanket non-GET block broke every search tool (leases, VLANs,
   ARP, firewall rules). All non-search non-GET requests stay blocked.
 - Every request path is normalised camelCase -> snake_case at the client's
   single axios choke point (``normalizeApiPath``). Current OPNsense ACLs
   match the LITERAL URL and are snake_case (``get_arp``, ``search_item``,
   ``get_routes``, ...); camelCase calls pass the router but the ACL 403s
   even a correctly privileged API user. "GET/POST /path" below keeps the
   source's camelCase spelling; on the wire it goes out snake_case.
 - Tools that used to swallow API errors into an empty list/object or an
   all-clear now surface them (leases.listLeases, firewall rule list/get,
   interface overview/config, system settings, monit status, and the
   routing-table/NAT checks inside routing_diagnostics), so Riko never hears
   "no leases" / "routing is fine" when the API simply could not be read.
   No tool in this list fabricates empty/all-clear results on failure
   anymore, so none needed removal; failures show as MCP errors.

Denying on top of this list (and asserted by ops/tests/test_opnsense_tools.py):
every ``cli_*`` (CLI executor) tool, every ``ssh_*`` tool, all NAT-over-SSH
``nat_*`` tools (they read/write /conf/config.xml over SSH — no SSH credentials
are ever configured), ``configure``/``create_backup``/``restore_backup``/
``list_backups`` (backup plugin), ``macro_delete``/``macro_import``/
``macro_generate_tool``/``macro_start_recording``/``macro_stop_recording``/
``macro_play`` and everything create/update/delete/apply/reload/restore.
"""

# name -> evidence (source of pinned commit c2313b4, Nov 2026, as patched by
# ops/patches/opnsense-25.7-readonly-ops.patch)
OPNSENSE_READONLY_TOOLS: dict[str, str] = {
    # --- connection / system -------------------------------------------------
    "test_connection": "GET /core/firmware/info only (src/api/client.ts testConnection); 403 without firmware privilege is reported in the returned status, not hidden",
    "system_get_settings": "GET loop over settings endpoints (src/resources/system/settings.ts getAllSettings); PATCHED to raise when every settings source fails instead of answering {}",
    # --- interfaces / VLAN ---------------------------------------------------
    "get_interfaces": "PATCHED: interfaceConfigResource.listOverview() — /interfaces/overview/list is gone in 25.7+, so it uses the diagnostics fallback (GET /diagnostics/interface/getInterfaceNames|getInterfaceStatistics|getInterfaceConfig, normalised); raises when all fallback sources fail (old path: vlan_settings/get widget options -> {} on 25.7+)",
    "get_vlan": "vlan.list() -> POST /interfaces/vlan_settings/searchItem (grid search, allowed read) + local filter by tag",
    "list_vlans": "vlan.list(): POST /interfaces/vlan_settings/searchItem (grid search, query-only, allowed by the patched read-only guard; works live on 25.7+)",
    "interface_get_config": "GET /interfaces/settings/get|/interfaces/<n>/get|vlan_settings/getItem (src/resources/network/interfaces.ts); PATCHED to raise when all endpoints error instead of fabricating 'not found' (first two are 404 on 25.7+ unless the interface plugin routes them)",
    "interface_list_overview": "PATCHED: same listOverview() as get_interfaces (25.7+ diagnostics fallback); API failures now surface instead of 'Found 0 interface(s)'",
    # --- ARP / devices -------------------------------------------------------
    "list_arp_entries": "GET /diagnostics/interface/getArp (normalised get_arp — the form the ACL matches); fallback POST searchArp is a query-only grid search; both failing raises (arp.ts list) — live: 403 until the firmware/diagnostics privilege is granted",
    "find_arp_by_ip": "arp.list() + local filter (arp.ts findByIp); surfaces list() errors",
    "find_arp_by_mac": "arp.list() + local filter (arp.ts findByMac); surfaces list() errors",
    "find_arp_by_hostname": "arp.list() + local filter (arp.ts findByHostname); surfaces list() errors",
    "find_arp_by_interface": "arp.list() + local filter (arp.ts findByInterface); surfaces list() errors",
    "get_arp_stats": "arp.list() aggregation (arp.ts getStats); surfaces list() errors",
    "find_devices_on_vlan": "arp.list() + local VLAN-interface filter (arp.ts findOnVlan); surfaces list() errors",
    # --- DHCP leases ----------------------------------------------------------
    "list_dhcp_leases": "POST /dhcpv4/leases/searchLease (grid search, allowed read; 200 live on 25.7+); PATCHED listLeases raises when both endpoints fail instead of returning [] (was: silent [] in read-only mode)",
    "find_device_by_mac": "leases.listLeases() + arp read, local filter (leases.ts findByMac); surfaces errors after the listLeases patch",
    "find_device_by_name": "leases.listLeases() + local filter (leases.ts findByHostname); surfaces errors after the listLeases patch",
    "get_guest_devices": "leases.listLeases() local filter (leases.ts getGuestLeases); surfaces errors after the listLeases patch",
    "get_devices_by_interface": "leases per-interface list (leases.ts getLeasesByInterface); surfaces errors after the listLeases patch",
    # --- firewall rules --------------------------------------------------------
    "list_firewall_rules": "GET /firewall/filter/get + legacy GET /firewall/filter_util/ruleStats + POST /firewall/filter/searchRule (query-only); PATCHED: raises when current+legacy both fail instead of empty/stale-cached list (403 live until firewall privileges granted)",
    "get_firewall_rule": "GET /firewall/filter/getRule/<uuid>; PATCHED to rethrow API errors instead of fabricating 'rule not found'",
    "find_firewall_rules": "rule.list() + local description filter (rule.ts findByDescription); surfaces errors after the list() patch",
    "routing_diagnostics": "read-only aggregation (interfaces, system settings, GET /diagnostics/interface/getRoutes, GET /firewall/nat/get); PATCHED so every unreadable check reports a warning ('Unable to check ...') — the fabricated all-clear 'No major routing issues detected' only appears when the data was actually read (25.7+ has no /firewall/nat/get, and system settings endpoints vary: both now show up as warnings)",
    # --- DNS / unbound blocklist ----------------------------------------------
    "list_dns_blocklist": "GET /unbound/settings/get (src/resources/services/dns/blocklist.ts list); raises on error (403 live until unbound privilege granted)",
    "search_dns_blocklist": "list() + local pattern filter (blocklist.ts searchBlocklist); surfaces errors",
    "list_available_dnsbl": "GET /unbound/settings/get (blocklist.ts getAvailableDnsblLists); surfaces errors",
    # --- HAProxy (settings reads only) — honest 404 errors while the os-haproxy
    #     plugin is not installed on this device; they work as-is when it is. ---
    "haproxy_backend_list": "GET /haproxy/settings/searchBackends (services/haproxy/index.ts listBackends); raises on error",
    "haproxy_backend_get": "GET /haproxy/settings/getBackend/<uuid> (+ searchAcls/Servers GETs); raises on error",
    "haproxy_frontend_list": "GET /haproxy/settings/searchFrontends (listFrontends); raises on error",
    "haproxy_frontend_get": "GET /haproxy/settings/getFrontend/<uuid> (+ GETs); raises on error",
    "haproxy_stats": "GET /haproxy/statistics/counters (index.ts getStats); raises on error",
    "haproxy_backend_health": "haproxy.getStats() -> GET /haproxy/statistics/counters (getBackendHealth); raises on error",
    "haproxy_certificate_list": "GET /trust/cert/search (listCertificates) — core cert store, not haproxy-specific; raises on error (403 live until cert privilege granted)",
    # --- monit / acme settings reads -------------------------------------------
    "monit_get_settings": "GET /monit/settings/get (services/monitoring/monit.ts getOverview); raises on error",
    "monit_status": "GET /monit/status/get + GET /monit/service/status (monit.ts getStatus); PATCHED to raise when BOTH endpoints fail instead of claiming 'not running, no services'",
    "acme_get_settings": "GET /acmeclient/settings/get (services/acme/client.ts getOverview); raises on error (404 while the acme-client plugin is absent)",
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
