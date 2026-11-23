#!/usr/bin/env python3
"""Regenerator: apply the riko-ops build-time changes to a checkout of the
pinned OPNSenseMCP commit, then `git diff` produces the patch file:

    git clone https://github.com/vespo92/OPNSenseMCP.git src
    cd src && git checkout c2313b49076aa82f49f295079e5d1ee86b381e34
    OPN_SRC=$PWD python generate_upstream_patch.py   # edits the checkout in place
    git -C src diff > ../patches/opnsense-25.7-readonly-ops.patch

Every edit asserts its anchor matches exactly once, so drift against the
pin fails loudly instead of silently."""
import pathlib, sys

import os
# checkout of the pinned commit (default: cwd)
ROOT = pathlib.Path(os.environ.get('OPN_SRC') or '.').resolve()

def edit(rel, old, new, count=1):
    p = ROOT / rel
    s = p.read_text()
    n = s.count(old)
    assert n == count, f"{rel}: anchor found {n}x (want {count}): {old[:80]!r}"
    p.write_text(s.replace(old, new))
    print(f"ok: {rel}")

# ---------------- src/api/client.ts ----------------
edit('src/api/client.ts', '''/**
 * OPNsense API Client with comprehensive functionality and error handling
 */
export class OPNSenseAPIClient {''', '''/**
 * Query keys an OPNsense UI grid-search endpoint accepts. A POST whose body
 * is limited to these keys is a READ of the grid (pagination / sort /
 * filter phrase) and changes nothing on the firewall.
 */
export const READ_ONLY_SEARCH_PARAM_KEYS: readonly string[] = [
  'current',
  'rowCount',
  'sort',
  'searchPhrase'
];

/**
 * True when `path` (relative to /api) addresses a UI grid-search action —
 * i.e. its final path segment, after resolving '.'/'..' and stripping any
 * query string or fragment, starts with `search` (camelCase `searchLease`
 * or normalised snake_case `search_lease`) — and the POST body, when given,
 * only carries grid-query keys. This is what OPNSENSE_READ_ONLY mode may
 * safely let through: OPNsense implements its grid searches as POSTs even
 * though they are pure reads.
 */
export function isReadOnlySearchPost(path: string, data?: unknown): boolean {
  if (typeof path !== 'string' || path.length === 0) {
    return false;
  }
  const qsIndex = path.search(/[?#]/);
  const clean = qsIndex >= 0 ? path.slice(0, qsIndex) : path;
  const resolved: string[] = [];
  for (const segment of clean.split('/')) {
    if (segment === '' || segment === '.') {
      continue;
    }
    if (segment === '..') {
      resolved.pop();
    } else {
      resolved.push(segment);
    }
  }
  const last = resolved.length > 0 ? resolved[resolved.length - 1] : '';
  if (!last.startsWith('search')) {
    return false;
  }
  if (data !== undefined && data !== null) {
    if (typeof data !== 'object' || Array.isArray(data)) {
      return false;
    }
    for (const key of Object.keys(data as Record<string, unknown>)) {
      if (!READ_ONLY_SEARCH_PARAM_KEYS.includes(key)) {
        return false;
      }
    }
  }
  return true;
}

/**
 * Normalise an API path to the snake_case spelling OPNsense's own access
 * control lists are defined with. Current OPNsense releases route both
 * spellings, but the per-permission ACLs match the LITERAL URL and are
 * snake_case (get_arp, search_item, get_routes, ...): a camelCase call is
 * accepted by the router yet denied with 403 by the ACL even for a
 * correctly privileged API user. UUID-shaped segments, segments containing
 * a '-' (names/uuids/params) and segments without a camelCase boundary
 * (already snake_case or all-lowercase) are returned untouched; any query
 * string / fragment is preserved verbatim.
 */
export function normalizeApiPath(path: string): string {
  if (typeof path !== 'string' || path.length === 0) {
    return path;
  }
  const qsIndex = path.search(/[?#]/);
  const clean = qsIndex >= 0 ? path.slice(0, qsIndex) : path;
  const suffix = qsIndex >= 0 ? path.slice(qsIndex) : '';
  const normalised = clean
    .split('/')
    .map((segment) => {
      if (!segment || segment.includes('-')) {
        return segment; // uuid-shaped / parameter / already-dashed
      }
      if (!/[a-z0-9][A-Z]/.test(segment)) {
        return segment; // no camelCase boundary: already snake_case or lowercase
      }
      return segment.replace(/([a-z0-9])([A-Z])/g, '$1_$2').toLowerCase();
    })
    .join('/');
  return normalised + suffix;
}

/**
 * OPNsense API Client with comprehensive functionality and error handling
 */
export class OPNSenseAPIClient {''')

edit('src/api/client.ts', '''    if (this.readOnly) {
      const message = `Blocked ${method} ${path}: client is in read-only mode (OPNSENSE_READ_ONLY). No request was sent.`;
      logger.warn('[API Read-Only] ' + message, { method, path, data });
      this.recordCall(method, path, undefined, data, undefined, 0, {
        code: 'READ_ONLY_MODE',
        message
      });
      throw new OPNSenseAPIError(message, 403);
    }''', '''    if (this.readOnly) {
      // riko-ops patch: OPNsense's UI grid-search endpoints (searchLease /
      // search_item / searchRule / searchArp / ...) are POSTs but pure reads
      // — they only carry the grid query params. Without this allowance,
      // OPNSENSE_READ_ONLY mode breaks every search-based read tool.
      if (method === 'POST' && isReadOnlySearchPost(normalizeApiPath(path), data)) {
        logger.debug('[API Read-Only] Allowing read-only grid-search POST ' + path, { data });
      } else {
      const message = `Blocked ${method} ${path}: client is in read-only mode (OPNSENSE_READ_ONLY). No request was sent.`;
      logger.warn('[API Read-Only] ' + message, { method, path, data });
      this.recordCall(method, path, undefined, data, undefined, 0, {
        code: 'READ_ONLY_MODE',
        message
      });
      throw new OPNSenseAPIError(message, 403);
      }
    }''')

edit('src/api/client.ts', '''    this.axios.interceptors.request.use(
      (config) => {
        if (this.debugMode) {''', '''    this.axios.interceptors.request.use(
      (config) => {
        // riko-ops patch: single request choke point. Newer OPNsense ACLs
        // match the literal URL and use snake_case action segments, so every
        // request goes out with normalised paths (the router accepts both).
        if (typeof config.url === 'string') {
          config.url = normalizeApiPath(config.url);
        }
        if (this.debugMode) {''')

# ---------------- src/index.ts : get_interfaces handler ----------------
edit('src/index.ts', '''        case 'get_interfaces': {
          await this.ensureInitialized();
          const interfaces = await this.vlanResource!.getAvailableInterfaces();''', '''        case 'get_interfaces': {
          await this.ensureInitialized();
          // riko-ops patch: the old VLAN-form "available interfaces" read
          // returns {} on OPNsense 25.7+ (and /interfaces/overview/list is
          // gone). Use the interface overview with the diagnostics-endpoint
          // fallback instead.
          const interfaces = await this.interfaceConfigResource!.listOverview();''')

# ---------------- src/resources/services/dhcp/leases.ts ----------------
edit('src/resources/services/dhcp/leases.ts', '''      logger.error('Failed to list DHCP leases:', error instanceof Error ? error.message : 'Unknown error');
      return [];
    }
  }''', '''      // riko-ops patch: surface the failure instead of pretending the lease
      // list is empty — callers must not see "no leases" for an API error.
      logger.error('Failed to list DHCP leases:', error instanceof Error ? error.message : 'Unknown error');
      throw new Error(
        `Failed to list DHCP leases: ${error instanceof Error ? error.message : String(error)}`
      );
    }
  }''')

# ---------------- src/resources/firewall/rule.ts : list() + get() ----------------
edit('src/resources/firewall/rule.ts', '''      // Return cached rules as last resort
      if (this.rulesCache.size > 0) {
        logger.info('Returning cached rules due to API error');
        return Array.from(this.rulesCache.values());
      }
    }''', '''      // riko-ops patch: an API error must surface as an error, not as an
      // empty (or stale-cached) rule list.
      throw new Error(
        `Failed to list firewall rules: ${error instanceof Error ? error.message : String(error)}`
      );
    }''')

edit('src/resources/firewall/rule.ts', '''    } catch (error) {
      logger.warn(`Could not get rule ${uuid}:`, error);
    }''', '''    } catch (error) {
      // riko-ops patch: an API error must not be fabricated as "rule not
      // found" — let it surface.
      throw new Error(
        `Failed to get firewall rule ${uuid}: ${error instanceof Error ? error.message : String(error)}`
      );
    }''')

# ---------------- src/resources/network/interfaces.ts : listOverview ----------------
edit('src/resources/network/interfaces.ts', '''    // Fallback: Use diagnostics endpoints (OPNsense 25.7+)
    try {
      return await this.listOverviewFromDiagnostics();
    } catch (error) {
      if (this.debugMode) {
        logger.debug('[InterfaceConfig] Diagnostics fallback failed:', error);
      }
    }

    return [];
  }''', '''    // Fallback: Use diagnostics endpoints (OPNsense 25.7+).
    // riko-ops patch: a failed fallback surfaces as an error here instead of
    // collapsing into an empty interface list.
    return await this.listOverviewFromDiagnostics();
  }''')

edit('src/resources/network/interfaces.ts', '''    // Get interface names
    let interfaceNames: Record<string, string> = {};''', '''    // riko-ops patch: count per-source API failures so a completely failed
    // discovery surfaces as an error instead of an empty list.
    let apiFailures = 0;

    // Get interface names
    let interfaceNames: Record<string, string> = {};''')

edit('src/resources/network/interfaces.ts', '''      if (this.debugMode) {
        logger.debug('[InterfaceConfig] getInterfaceNames failed:', error);
      }''', '''      apiFailures++;
      if (this.debugMode) {
        logger.debug('[InterfaceConfig] getInterfaceNames failed:', error);
      }''')

edit('src/resources/network/interfaces.ts', '''      if (this.debugMode) {
        logger.debug('[InterfaceConfig] getInterfaceStatistics failed:', error);
      }''', '''      apiFailures++;
      if (this.debugMode) {
        logger.debug('[InterfaceConfig] getInterfaceStatistics failed:', error);
      }''')

edit('src/resources/network/interfaces.ts', '''      if (this.debugMode) {
        logger.debug('[InterfaceConfig] getInterfaceConfig failed:', error);
      }''', '''      apiFailures++;
      if (this.debugMode) {
        logger.debug('[InterfaceConfig] getInterfaceConfig failed:', error);
      }''')

edit('src/resources/network/interfaces.ts', '''    if (this.debugMode) {
      logger.debug(`[InterfaceConfig] Diagnostics fallback found ${interfaces.length} interfaces`);
    }

    return interfaces;
  }''', '''    if (this.debugMode) {
      logger.debug(`[InterfaceConfig] Diagnostics fallback found ${interfaces.length} interfaces`);
    }

    if (interfaces.length === 0 && apiFailures > 0) {
      throw new Error(
        `Interface discovery failed: all ${apiFailures} diagnostics endpoint(s) returned errors (check API privileges)`
      );
    }

    return interfaces;
  }''')

# ---------------- src/resources/network/interfaces.ts : getInterfaceConfig ----------------
edit('src/resources/network/interfaces.ts', '''    try {
      // Try multiple endpoints
      const endpoints = [
        `/interfaces/settings/get/${interfaceName}`,
        `/interfaces/${interfaceName}/get`,
        `/interfaces/vlan_settings/getItem/${interfaceName}`
      ];''', '''    // Try multiple endpoints
    const endpoints = [
      `/interfaces/settings/get/${interfaceName}`,
      `/interfaces/${interfaceName}/get`,
      `/interfaces/vlan_settings/getItem/${interfaceName}`
    ];
    // riko-ops patch: if every endpoint call errors (privileges/version),
    // surface that instead of fabricating "interface not found".
    let apiFailures = 0;

    try {''')

edit('src/resources/network/interfaces.ts', '''        } catch (error) {
          if (this.debugMode) {
            logger.debug(`[InterfaceConfig] ${endpoint} failed:`, error);
          }
        }
      }
    } catch (error) {
      logger.error(`Error getting interface config for ${interfaceName}:`, error);
    }

    return null;''', '''        } catch (error) {
          apiFailures++;
          if (this.debugMode) {
            logger.debug(`[InterfaceConfig] ${endpoint} failed:`, error);
          }
        }
      }
    } catch (error) {
      logger.error(`Error getting interface config for ${interfaceName}:`, error);
    }

    if (apiFailures === endpoints.length) {
      throw new Error(
        `Unable to read interface config for ${interfaceName}: all ${endpoints.length} API endpoint(s) failed (check API privileges / OPNsense version)`
      );
    }

    return null;''')

edit('src/resources/firewall/rule.ts', """    } catch (error) {
      logger.warn('Could not fetch all rules via get endpoint:', error);
    }""", """    } catch (error) {
      // riko-ops patch: the settings API read failed — surface it instead of
      // reporting an empty rule set (list() still falls back to the legacy
      // pf rule reads; if those fail too it raises).
      throw new Error(
        `Failed to read firewall rules: ${error instanceof Error ? error.message : String(error)}`
      );
    }""")

# ---------------- src/resources/diagnostics/routing.ts ----------------
edit('src/resources/diagnostics/routing.ts', '''    } catch (error) {
      logger.debug('Routing: Unable to retrieve routing table via API');
      // This is not critical as routing table might not be available via API
    }''', '''    } catch (error) {
      // riko-ops patch: a failed check must appear in the report — an
      // unreadable routing table is not an all-clear.
      logger.debug('Routing: Unable to retrieve routing table via API');
      issues.push({
        severity: 'warning',
        component: 'Routing',
        issue: 'Unable to check the routing table via API',
        details: { error: String(error) },
        fixAvailable: false
      });
    }''')

edit('src/resources/diagnostics/routing.ts', '''    } catch (error) {
      logger.debug('NAT: Unable to check NAT rules');
      // Not critical - NAT might not be the issue
    }''', '''    } catch (error) {
      // riko-ops patch: a failed check must appear in the report — an
      // unreadable NAT configuration is not an all-clear.
      logger.debug('NAT: Unable to check NAT rules');
      issues.push({
        severity: 'warning',
        component: 'NAT',
        issue: 'Unable to check NAT rules via API',
        details: { error: String(error) },
        fixAvailable: false
      });
    }''')

# ---------------- src/resources/services/monitoring/monit.ts ----------------
edit('src/resources/services/monitoring/monit.ts', '''    const running = serviceResp?.status === 'running';''', '''    // riko-ops patch: both status endpoints failing (missing plugin or
    // missing privileges) is an ERROR, not "monit is down with no services".
    if (!statusResp && !serviceResp) {
      throw new Error(
        'Unable to read Monit status: both status endpoints failed (Monit API unreadable — check plugin and API privileges)'
      );
    }

    const running = serviceResp?.status === 'running';''')

# ---------------- src/resources/system/settings.ts : getAllSettings ----------------
edit('src/resources/system/settings.ts', """  async getAllSettings(): Promise<SystemSettings> {
    const [firewall, routing, general] = await Promise.all([
      this.getFirewallSettings(),
      this.getRoutingSettings(),
      this.getGeneralSettings()
    ]);

    return {""", """  async getAllSettings(): Promise<SystemSettings> {
    const [firewall, routing, general] = await Promise.all([
      this.getFirewallSettings(),
      this.getRoutingSettings(),
      this.getGeneralSettings()
    ]);

    // riko-ops patch: every individual getter degrades to null; if ALL of
    // them failed the answer must be an error, not an empty settings object.
    if (!firewall && !routing && !general) {
      throw new Error(
        'Unable to read system settings: all settings endpoints failed (check API privileges / OPNsense version)'
      );
    }

    return {""")

print('ALL EDITS APPLIED')
