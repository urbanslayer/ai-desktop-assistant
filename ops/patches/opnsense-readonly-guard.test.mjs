// Build-time unit test for the riko-ops build patch of vespo92/OPNSenseMCP
// (applied in ops/Dockerfile stage 1, run after `npm run build`).
//
// Checks the two exported helpers the patch adds to src/api/client.ts:
//   - isReadOnlySearchPost(): the OPNSENSE_READ_ONLY allowance for OPNsense's
//     read-only grid-search POSTs (searchLease / search_item / searchRule /
//     searchArp ...), including tricky paths (query strings, '..' segments,
//     'setSearch', non-search bodies).
//   - normalizeApiPath(): camelCase -> snake_case normalisation of API path
//     segments so requests match the snake_case ACL patterns of current
//     OPNsense releases (UUIDs, already-snake segments, params untouched).
//
// Also drives the built OPNSenseAPIClient end-to-end: in read-only mode a
// search POST must reach the network (stub) while a set*/apply* POST is
// still rejected before any request is sent.
//
// Usage (inside the build stage or the runtime image):
//   node /tmp/test-readonly-guard.mjs [http://stub-host:port]

const dist = process.env.OPN_MCP_DIST || '/opt/opnsense-mcp/dist';
const { isReadOnlySearchPost, normalizeApiPath, OPNSenseAPIClient, OPNSenseAPIError } =
  await import(`${dist}/api/client.js`);

let failures = 0;
function check(name, ok) {
  if (ok) {
    console.log(`ok  - ${name}`);
  } else {
    failures++;
    console.error(`FAIL- ${name}`);
  }
}

const SEARCH_BODY = { current: 1, rowCount: 100, sort: {}, searchPhrase: '' };

// --- grid-search POSTs allowed by the guard (real allowlist-tool paths) ---
for (const p of [
  '/dhcpv4/leases/searchLease',
  '/interfaces/vlan_settings/searchItem',
  '/firewall/filter/searchRule',
  '/diagnostics/interface/searchArp',
  '/dhcpv4/settings/searchStaticMap',
  '/unbound/settings/searchHostOverride',
  // normalised (snake_case) spellings, as sent after normalizeApiPath():
  '/dhcpv4/leases/search_lease',
  '/interfaces/vlan_settings/search_item',
  '/firewall/filter/search_rule',
  '/diagnostics/interface/search_arp'
]) {
  check(`allowed: POST ${p}`, isReadOnlySearchPost(p, SEARCH_BODY) === true);
}

// --- tricky-but-allowed ---
check('allowed: query string', isReadOnlySearchPost('/dhcpv4/leases/searchLease?rnd=1&x=2', SEARCH_BODY) === true);
check('allowed: .. resolves to search target', isReadOnlySearchPost('/x/set/../searchFoo', {}) === true);
check('allowed: bare search', isReadOnlySearchPost('/a/b/search', SEARCH_BODY) === true);
check('allowed: no body', isReadOnlySearchPost('/a/searchLease') === true);

// --- must stay blocked ---
for (const p of [
  '/x/searchFoo/../set',            // resolves to set -> blocked
  '/interfaces/settings/set/lan',
  '/core/service/restart',
  '/firewall/filter/apply',
  '/routing/settings/set',
  '/a/b/setSearch',                 // ends with Search but does not start with search
  '/a/b/SearchLease',               // wrong case
  '/firewall/filter/getRule/550e8400-e29b-41d4-a716-446655440000',
  '/x/apply/../searchFoo/../set',   // resolves to set -> blocked
  '/x/set?path=/searchLease'        // query mentions search, target is set
]) {
  check(`blocked: POST ${p}`, isReadOnlySearchPost(p, SEARCH_BODY) === false);
}

// --- body must be search-params only ---
check('blocked: body with extra key', isReadOnlySearchPost('/a/searchLease', { ...SEARCH_BODY, evil: 'x' }) === false);
check('blocked: non-object body', isReadOnlySearchPost('/a/searchLease', 'x') === false);

// --- normalizeApiPath ---
const np = [
  ['/dhcpv4/leases/searchLease', '/dhcpv4/leases/search_lease'],
  ['/interfaces/vlan_settings/searchItem', '/interfaces/vlan_settings/search_item'],
  ['/firewall/filter/searchRule', '/firewall/filter/search_rule'],
  ['/diagnostics/interface/getArp', '/diagnostics/interface/get_arp'],
  ['/diagnostics/interface/getInterfaceStatistics', '/diagnostics/interface/get_interface_statistics'],
  ['/diagnostics/interface/getInterfaceNames', '/diagnostics/interface/get_interface_names'],
  ['/diagnostics/interface/getRoutes', '/diagnostics/interface/get_routes'],
  ['/firewall/filter/getRule/550e8400-e29b-41d4-a716-446655440000',
    '/firewall/filter/get_rule/550e8400-e29b-41d4-a716-446655440000'],
  ['/diagnostics/interface/search_arp', '/diagnostics/interface/search_arp'],   // already snake
  ['/core/system/status', '/core/system/status'],                                // untouched
  ['/dhcpv4/leases/searchLease?rnd=1', '/dhcpv4/leases/search_lease?rnd=1'],    // query preserved
  ['/interfaces/vlan_settings/getItem/550e8400-e29b-41d4-a716-446655440000',
    '/interfaces/vlan_settings/get_item/550e8400-e29b-41d4-a716-446655440000'],
  ['/interfaces/overview/export', '/interfaces/overview/export'],
  ['/interfaces/settings/set/up-link', '/interfaces/settings/set/up-link']      // dashed param untouched
];
for (const [input, want] of np) {
  const got = normalizeApiPath(input);
  check(`normalise: ${input} -> ${want}`, got === want);
}

// --- end-to-end through the real client (guard + interceptor) ---
if (process.argv[2]) {
  const stub = process.argv[2];
  const client = new OPNSenseAPIClient({
    host: stub, apiKey: 'k', apiSecret: 's', verifySsl: false, readOnly: true
  });
  try {
    const r = await client.post('/dhcpv4/leases/searchLease', SEARCH_BODY);
    check('client e2e: search POST reaches stub', Array.isArray(r?.rows) && r.rows.length > 0);
  } catch (e) {
    check(`client e2e: search POST reaches stub (${e.message})`, false);
  }
  try {
    await client.post('/interfaces/settings/set/lan', { interface: { enable: '1' } });
    check('client e2e: set POST blocked', false);
  } catch (e) {
    check('client e2e: set POST blocked by read-only guard',
      e instanceof OPNSenseAPIError && /read-only mode/.test(e.message));
  }
  try {
    const r = await client.get('/diagnostics/interface/getArp');
    check('client e2e: camel GET reaches stub as snake (ACL-accepted)', r !== undefined);
  } catch (e) {
    check(`client e2e: camel GET normalised (got: ${e.message})`, false);
  }
}

if (failures > 0) {
  console.error(`\n${failures} check(s) FAILED`);
  process.exit(1);
}
console.log('\nAll read-only guard / path-normaliser checks passed');
