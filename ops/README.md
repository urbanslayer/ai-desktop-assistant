# riko-ops — homelab MCP gateway (docs/HOMELAB.md Part A)

One authenticated HTTPS surface for three homelab MCP backends. riko-ops
spawns each backend as a stdio child, holds one `ClientSession` per backend,
and re-exposes it at `POST /mcp/<name>` (Streamable HTTP) with a read-only
tool allowlist applied. Riko (hub/desktop) never talks to the backends
directly and never sees any credential.

```
riko ──bearer──> riko-ops :8004
                  ├── /mcp/linux     → linux-mcp-server (stdio child, SSH by alias)
                  ├── /mcp/proxmox   → proxmox-mcp-plus (stdio child, PVEAuditor token)
                  ├── /mcp/opnsense  → vespo92 OPNSenseMCP (stdio child, API-only)
                  └── /admin/*       (config, status, ssh-key, test)
```

## Run

```bash
cd ops
cp .env.example .env         # set RIKO_OPS_KEY — required, app refuses to start without it
docker compose up -d --build
curl -s -H "Authorization: Bearer $RIKO_OPS_KEY" localhost:8004/admin/status
```

Everything except `GET /health` needs `Authorization: Bearer $RIKO_OPS_KEY`.
State lives in the `riko-ops-data` volume at `/data` (`config.json` 0600,
`ssh/` keypair + known_hosts).

## Admin API

| Route | Notes |
| --- | --- |
| `GET /health` | open (no auth), for the container healthcheck |
| `GET /admin/status` | per backend: `configured, enabled, state (off\|starting\|ready\|error), error, tools, allowed` |
| `GET /admin/config` | config with secrets masked as `{"set": true\|false}` |
| `PUT /admin/config` | body = partial config; **deep-merge**; secret absent = unchanged, `""` = clear; validated (400 + reason); atomic write to `/data/config.json` 0600; restarts **only** the backends whose section changed; answers `{"config": <masked>, "restarted": [names]}` |
| `GET /admin/ssh-key` | `{"public_key": "ssh-ed25519 …", "fingerprint": "SHA256:…"}` — ed25519 keypair generated on first start; the **private key never leaves `/data/ssh/`** |
| `POST /admin/test/<name>` | forces a (re)start of that backend and waits; `linux` accepts `{"host": "<alias>"}` and performs one read-only `get_system_information` call, answering only `ok`/`error` |

Config example (TEST-NET values):

```json
{
  "linux":    {"enabled": true, "hosts": [{"alias": "eve", "host": "192.0.2.10", "user": "user", "port": 22}]},
  "proxmox":  {"enabled": true, "url": "https://pve.example.com:8006", "token_id": "user@pve!riko", "token_secret": "…", "verify_tls": true},
  "opnsense": {"enabled": true, "url": "https://192.0.2.1", "api_key": "…", "api_secret": "…", "verify_tls": false}
}
```

## Tool policy

Allowed = backend base allowlist ∪ per-backend `extra_allow`, minus `deny`.
`tools/list` is filtered; `tools/call` refuses anything else with the MCP
error **`tool not allowed by riko-ops policy`**. Tool descriptions and
`annotations.readOnlyHint` pass through untouched, so Riko still sees which
tools are read-only. The `/mcp/<name>` endpoints are **tools-only**:
resources and prompts are not proxied (not even `tools/list`-invisible
ones), so nothing can bypass the allowlist by reading a backend resource.

| backend | base allowlist |
| --- | --- |
| `linux` | the backend's own `readOnlyHint`-annotated tools (`linux-mcp-server` 1.8.0 ships `auth_policy` + read-only annotations, and `LINUX_MCP_HOST_MODE=remote-only` kills the localhost surface) |
| `proxmox` | `readOnlyHint`-annotated tools; the same effective list is also pushed into the child via `MCP_TOOL_ALLOWLIST`, and `command_policy.mode=deny_all` + `high_risk_mode=enforce` disable command execution in the backend itself |
| `opnsense` | **curated explicit list** (see below) — the backend annotates nothing |

Every `tools/call` writes one audit line (stdout):
`[audit] backend=… tool=… args_keys=[…] result=ok|error ms=…` — keys only,
never argument values.

## Pinned backends (installed at image build time)

| backend | pin | how |
| --- | --- | --- |
| linux-mcp-server | `1.8.0` (PyPI) | venv `/opt/backends/linux` |
| proxmox-mcp-plus | `0.7.2` (PyPI) | venv `/opt/backends/proxmox` |
| OPNSenseMCP (vespo92) | git `c2313b49076aa82f49f295079e5d1ee86b381e34` (main, 2026-11), **build-time patched** (`ops/patches/`, see below) | cloned, `git apply`, `tsc`-built in a `node:22` stage into `/opt/opnsense-mcp`; guard + path normaliser unit-tested in the build |

### The OPNsense build patch (`ops/patches/opnsense-25.7-readonly-ops.patch`)

Live testing against the owner's OPNsense (25.7+) on 2026-11-23 showed the
pinned build's read-only mode does not actually work there. Three fixes, all
applied by `git apply` in the Dockerfile stage 1 (the pinned commit itself is
unchanged; `ops/patches/opnsense-readonly-guard.test.mjs` runs in the build;
the patch is regenerated from the pin by `ops/patches/generate_upstream_patch.py`):

1. **Read-only grid-search POSTs are allowed.** OPNsense implements its UI
   grid searches (`searchLease`, `searchItem`, `searchRule`, `searchArp`, …)
   as **POSTs that are pure reads** (body: only `current`/`rowCount`/`sort`/
   `searchPhrase`). The upstream `OPNSENSE_READ_ONLY` guard blocks every
   non-GET, so every search tool failed. `guardMutation` now lets a POST
   through only when the final path segment (after resolving `..` and
   stripping query strings) starts with `search` **and** the body carries
   only those grid keys — `setSearch`, `/x/searchFoo/../set`, non-search
   `set*/apply*` paths and search paths with foreign body keys stay blocked.
2. **API paths are normalised to snake_case.** OPNsense's per-permission ACLs
   match the **literal URL** and are defined snake_case
   (`api/diagnostics/interface/get_arp*`, `search_arp*`, `get_routes*`, …),
   while vespo92 calls camelCase (`getArp`): the router accepts both, the ACL
   does not, so a correctly privileged API user 403s on camelCase. Every
   request path now passes through `normalizeApiPath()` at the single axios
   choke point (camelCase action segments → snake_case; UUID-shaped,
   hyphenated and already-snake segments untouched; query strings preserved).
3. **No more fabricated empty/all-clear results.** Several tools swallowed
   API errors, which made Riko say "no leases" / "routing is fine" when the
   API simply couldn't be read. Patched to raise instead: `listLeases`
   (→ `list_dhcp_leases`, `find_device_*`, `get_guest_devices`,
   `get_devices_by_interface`), firewall `rule.list/get` (→ `list_firewall_rules`,
   `get_firewall_rule`, `find_firewall_rules`), `listOverview` + 
   `getInterfaceConfig` (→ `interface_list_overview`, `interface_get_config`),
   `getAllSettings` (→ `system_get_settings`), Monit `getStatus` (→
   `monit_status`), and the routing-table/NAT checks inside
   `routing_diagnostics` (an unreadable check now appears as a warning — the
   all-clear only prints when the data was actually read).
   `get_interfaces` returned `{}` on 25.7+ (VLAN-form widget options; the old
   `/interfaces/overview/list` endpoint is removed) — patched to use the
   server's existing 25.7+ interface-overview fallback
   (`/diagnostics/interface/get_interface_names|statistics|config`).

### Why the OPNsense backend is a git pin and not npm `0.11.0`

The published `opnsense-mcp-server@0.11.0` README advertises
`OPNSENSE_READ_ONLY`, but the **published dist does not contain the code**:
`grep OPNSENSE_READ_ONLY` over `dist/index.js`, `dist/server-v2.js`,
`dist/api/client.js` from the npm tarball → **0 matches**. Building the repo
at the pinned commit (same version string 0.11.0) and driving it over stdio
shows the flag is real there: with `OPNSENSE_READ_ONLY=true` the child serves
**74** tools instead of **145**, and all `cli_*`, all `ssh_*`, the NAT-over-SSH
`nat_*` tools, `configure`, `create_backup`/`restore_backup` are gone from
`tools/list`.

Additionally the read-only flag alone is not enough (some visible tools still
mutate, e.g. `configure`, `create_backup`, `list_backups`, `nat_*`,
`dhcp_leases_reload`), so riko-ops applies its own curated allowlist on top:
`ops/app/opnsense_tools.py` — 40 read-only tools, **one source-evidence
comment per entry** (each name was checked in the pinned commit's `src/` for
its whole code path; the grid-search POSTs are query-only reads and are
called out per entry; all entries were re-checked after the build patch and
none fabricates an empty/all-clear result on API errors anymore, so none had
to be removed). Denied by construction: everything `cli_`/`ssh_`/`nat_`/
`create|delete|update|apply|restore|reload|…` — enforced by
`ops/tests/test_opnsense_tools.py` (deny-prefix assertions + a snapshot of
the pinned 74-tool list). No SSH credentials are ever passed to this backend.

**Live status against the owner's OPNsense (25.7+, 2026-11-23, before the
privilege fixes):** `/core/system/status`, `/interfaces/overview/export`,
`/interfaces/vlan_settings/*` and `/dhcpv4/leases/search_lease` answer 200;
`/diagnostics/interface/*`, `/firewall/*`, `/unbound/*`, `/monit/*`,
`/routing/settings/get`, `/trust/cert/search` and `/core/firmware/info`
return 403 until the owner grants the matching (snake_case-ACL) privileges;
`/interfaces/overview/list`, `/core/service/status`, `/interfaces/settings/get`,
`/firewall/settings/get`, `/firewall/nat/get`, `/system/settings/get` are gone
in this version, and `/haproxy/*` + `/acmeclient/*` 404 because those plugins
are not installed — the affected tools return honest errors in those states,
never empty lists or an all-clear. Verification: `ops/tests/stub_opnsense.py`
(snake_case-only stub API — camelCase requests get 403, mirroring the ACL)
driven end-to-end through the gateway against the built image
(`ops/tests/test_opnsense_stub_e2e.py`, needs docker + the built image).

## How the linux backend gets its SSH config

Read from `linux_mcp_server` 1.8.0 source: it connects with
`asyncssh.connect(host, known_hosts=…, …)` **without** a `config=` argument,
and asyncssh then falls back to the OpenSSH client config at
`$HOME/.ssh/config` for everything not passed explicitly. So riko-ops:

1. generates an ed25519 keypair on first start into `/data/ssh/id_ed25519`
   (0600; private key never returned by the API),
2. renders `/data/ssh_config` **and** `/data/sshhome/.ssh/config` with one
   `Host <alias>` block per configured host — `HostName`, `User`, `Port`,
   `IdentityFile /data/ssh/id_ed25519`, `IdentitiesOnly yes`,
   `UserKnownHostsFile /data/ssh/known_hosts`,
3. launches the child with `HOME=/data/sshhome` and
   `LINUX_MCP_KNOWN_HOSTS_PATH=/data/ssh/known_hosts` (the server always
   passes `known_hosts=` explicitly), deliberately **not** setting
   `LINUX_MCP_USER` / `LINUX_MCP_SSH_KEY_PATH` (those env values would
   override the per-alias config), and `LINUX_MCP_HOST_MODE=remote-only`.

**Host key pinning (found by reading + running the pinned deps):** the
asyncssh that `linux-mcp-server==1.8.0` resolves in the image has **no
`StrictHostKeyChecking`/`accept-new` support at all** — an unknown host key
is a hard failure (`Host key is not trusted`). ssh_config still supplies
HostName/User/Port/IdentityFile via asyncssh's config fallback, but host
trust is handled by riko-ops itself: before (re)starting the linux backend
the supervisor runs `ssh-keyscan` for every configured alias whose
`host[:port]` is not yet in `/data/ssh/known_hosts` and appends the result
(0600, audit-visible, admin-editable). That is trust-on-first-use into a
pinned file — stricter than `accept-new`, since a later key change fails
loudly until the admin edits `known_hosts`. Disable with
`RIKO_OPS_SSH_KEYSCAN=0`.

Operationally: put `GET /admin/ssh-key`'s `public_key` into the target
hosts' `authorized_keys`; config `hosts[].alias` is the only host identifier
Riko ever passes (`host=` in `run_command`).

## Failure isolation

Per backend an independent supervisor task: init/list/call timeouts, a ping
watchdog (hang detection), kill + backoff retry (2s → 60s). A crashed or
wedged backend shows `state=error` (+short reason, secrets scrubbed) in
`/admin/status` and only degrades its own `/mcp/<name>` endpoint; the others
keep serving.

## Tests

```bash
uv run pytest -q ops/tests          # or via tests/test_ops_part_a.py wrapper
```

Offline (fake stdio MCP backend included at `ops/tests/fake_backend.py`):
auth, masking, deep-merge/clear, validation, 0600, allowlist filtering +
call refusal, crash/hang isolation, restart-only-changed, ssh_config
generation, known_hosts TOFU pinning, plus `docker compose config -q`
(skipped without docker).

## Real-container verification

`docker build` + run on a scratch port with TEST-NET config for all three
backends, plus a throwaway `linuxserver/openssh-server` container on a
private network whose `authorized_keys` holds only `/admin/ssh-key`'s public
key. Observed (see also the OPNsense evidence above): `/admin/status` →
linux ready 23 tools / 22 allowed, proxmox ready 65/31, opnsense ready
74/40; through `/mcp/<name>` with the real mcp client SDK, `tools/list`
returns only the filtered sets and denied tools fail with *tool not allowed
by riko-ops policy*; `get_system_information` against the sshd container
returned live facts (hostname/os/kernel) end-to-end — keypair, ssh_config
alias, TOFU known_hosts pinning and read-only policy all working through
the gateway; audit lines log backend/tool/argument-keys/ok-error/ms only.
