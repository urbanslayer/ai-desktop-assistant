# Homelab control (BACKLOG item 11): contract

Owner request (2026-11-18, started 2026-11-21): Riko checks on, and later helps manage, the home servers:
"is the NAS up?", "why is eve slow?", "what's the firewall blocking?", "restart the Jellyfin container".
Research and candidate probes: `docs/BACKLOG.md` item 11.

## Owner decisions (2026-11-21)

1. **Build it now** as one overnight run; the accounts/API keys arrive later and are entered by the owner
   on the hub web page, in a **separate "Homelab" tab**.
2. **riko-ops runs on eve**, not Nemu. Nemu was preferred "if that won't cause a problem", and it would:
   at check time it had 1.4 GiB RAM available of 15 GiB, its 18 GiB swap was 100 % used, 4 cores, root disk 81 %
   full, 25 containers. Eve had 14 GiB available of 62 GiB, swap almost unused, 16 cores, disk 45 %. riko-ops needs
   no GPU. Port **8004** (next free after riko-motion 8003). Compose project `~/AI/Docker/riko-ops`.
3. **OPNsense: `vespo92/OPNSenseMCP`** (owner OK'd it).
4. **Home Assistant stays as it is** (its own MCP server in the hub, untouched by this work).
5. **Remote host commands go through Riko's own `run_command` policy** (docs/COMMANDS.md) with a
   `host` target, not through `tufantunc/ssh-mcp`. ssh-mcp was code-reviewed anyway (section *ssh-mcp
   review*), and the review is the record of why it isn't used.
6. Other recommendations from the research are accepted: `linux-mcp-server` for read-only Linux
   diagnostics, `ProxmoxMCP-Plus` for Proxmox.

## Shape

```
hub (eve :8002) ──MCP streamable HTTP + bearer──▶ riko-ops (eve :8004) ──stdio──▶ linux-mcp-server  ──ssh──▶ hosts
      │                                                │                ├─stdio──▶ proxmox-mcp-plus  ──https─▶ PVE API
      │  /api/homelab/* (page tab)  ──admin API──────▶ │                └─stdio──▶ opnsense-mcp      ──https─▶ OPNsense API
desktop (owner PC) run_command(host=…) ──ssh (owner keys, BatchMode)──▶ hosts       (approval rules on the PC)
```

- **Read-only status** goes through riko-ops (works from any client, phone included, since it's hub-side).
- **Actions on hosts** go through the desktop's `run_command` with a `host` (asks, shows host + command).
- Secrets (Proxmox token, OPNsense key/secret, riko-ops's SSH private key) live **only in riko-ops's data
  volume**. The hub page is a UI for them: the hub forwards writes to riko-ops and never stores, logs or
  returns them.

## Part A: riko-ops service (`ops/` in this repo → `~/AI/Docker/riko-ops` on eve)

Self-contained dir like `motion/`: `ops/Dockerfile`, `ops/compose.yaml`, `ops/README.md`, Python app,
`ops/tests/` (also collected by the repo's pytest run, or a `tests/test_ops_*.py` wrapper).

### Gateway

One Python process (FastAPI/Starlette + the official `mcp` SDK). For each **configured and enabled**
backend it spawns the stdio MCP server as a child process, holds a client session to it, and re-exposes it
as an MCP **streamable HTTP** endpoint at `/mcp/<name>` (`name` ∈ `linux`, `proxmox`, `opnsense`).

- **Auth:** every route except `GET /health` requires `Authorization: Bearer <RIKO_OPS_KEY>`
  (env, from `ops/.env`; constant-time compare). Missing key in env = refuse to start.
- **Isolation:** a backend that crashes, hangs on start or fails `initialize` is marked `error` with a short
  message, retried with backoff, and never affects the other backends or the admin API.
- **Read-only enforcement at the gateway (defence in depth, on top of read-only accounts at the target):**
  each backend has an effective tool allowlist. `tools/list` returns only allowed tools; `tools/call` on
  anything else returns an MCP error `tool not allowed by riko-ops policy`. Allowed = in the backend's
  `allow` list, OR (`allow_readonly_annotated: true` AND the tool has `readOnlyHint: true` AND it's not in
  `deny`). Defaults:
  - `linux`: all `readOnlyHint` tools (linux-mcp-server marks all of its tools read-only).
  - `proxmox`: `readOnlyHint` tools only, plus ProxmoxMCP-Plus's own config `high_risk_mode: enforce`,
    command execution `deny_all`, and `MCP_TOOL_ALLOWLIST` set to the same list.
  - `opnsense`: vespo92 annotates nothing, so an explicit curated **read-only allowlist** of
    get/list/status/search tools (child writes it from the real `list_tools` of the pinned build, each
    name checked against the source to be a GET-only call). `cli_execute`, SSH/NAT-over-SSH tools and
    every create/update/delete/apply/reload/backup-restore tool are denied.
  The owner can later widen a backend's allowlist from the tab (field `extra_allow`, names only); widened
  tools are not `readOnlyHint` so the hub asks before each call.
- Tool annotations and descriptions pass through unchanged (the hub uses `readOnlyHint` for its
  `always`/`ask` default).
- Every `tools/call` writes one audit line to the container log: time, backend, tool, argument KEYS (not
  values), ok/error, ms. No secrets, no result bodies.

### Backends (pinned)

| name | package | pin | target account (owner creates) |
|---|---|---|---|
| `linux` | `linux-mcp-server` (PyPI, rhel-lightspeed) | `==1.8.0` | a dedicated non-root user without sudo on each host, with riko-ops's public key in `authorized_keys` |
| `proxmox` | `proxmox-mcp-plus` (PyPI, RekklesNA) | `==0.7.2` | API token of `riko@pve` (PVE realm), **PVEAuditor** on `/` granted to the user AND the privilege-separated token |
| `opnsense` | `vespo92/OPNSenseMCP` | npm `opnsense-mcp-server@0.11.0`, OR a pinned `main` commit if that commit really contains the `OPNSENSE_READ_ONLY` mode (verify by building it and listing tools with it set; if it works, use it as an extra layer) | API key/secret of a user in a group with read-only (`GET`-only / dashboard+diagnostics view) privileges; **no SSH credentials are ever configured** |

All installed at image build time (no `uvx`/`npx` downloads at runtime). Linux host aliases: riko-ops
writes an `ssh_config` in its data dir (`Host <alias>` / `HostName` / `User` / `Port` / `IdentityFile
/data/ssh/id_ed25519` / `IdentitiesOnly yes` / `StrictHostKeyChecking accept-new` /
`UserKnownHostsFile /data/ssh/known_hosts`) and points linux-mcp-server at it, so Riko passes the
owner's names ("eve", "nemu") as `host`. How linux-mcp-server picks up SSH config/user/key is read
from its source/README, not guessed.

### Data and the admin API

`/data` is a named volume. `/data/config.json` (mode 0600) holds the backend settings; `/data/ssh/`
holds an **ed25519 keypair generated on first start** (private key never leaves the volume).

- `GET /health` (no auth) → `{ok: true, version}`.
- `GET /admin/status` → `{backends: {linux|proxmox|opnsense: {configured, enabled, state:
  "off"|"starting"|"ready"|"error", error, tools: N, allowed: N}}}`.
- `GET /admin/config` → the config with every secret replaced by `{"set": true|false}`; non-secrets as is.
- `PUT /admin/config` → partial update (deep-merge; a secret field absent = unchanged, `""` = clear).
  validated (host aliases `^[a-z0-9][a-z0-9-]{0,31}$`, hostnames/IPs, ports, URLs https or http),
  persists atomically, restarts only the backends whose settings changed, returns the masked config
  in a `{"config": …, "restarted": [names]}` envelope (the hub unwraps it).
- `GET /admin/ssh-key` → `{public_key, fingerprint}`.
- `POST /admin/test/<name>` → (re)connect that backend and return `{state, tools, error}`; for `linux`
  with `{"host": alias}` runs one read-only `get_system_information`-class call through the backend and
  returns ok/error only (no output).

Config shape:

```json
{
  "linux":    {"enabled": true, "hosts": [{"alias": "nas", "host": "192.0.2.20", "user": "riko-ops", "port": 22}],
               "extra_allow": []},
  "proxmox":  {"enabled": true, "url": "https://192.0.2.30:8006", "token_id": "riko@pve!riko-ops",
               "token_secret": "<secret>", "verify_tls": false, "extra_allow": []},
  "opnsense": {"enabled": true, "url": "https://192.0.2.1", "api_key": "<secret>", "api_secret": "<secret>",
               "verify_tls": false, "extra_allow": []}
}
```

A backend is `configured` when its required fields are set (linux: ≥1 host; proxmox: url + token id +
secret; opnsense: url + key + secret).

### Deployment

`ops/compose.yaml`: service `riko-ops`, `ports: "8004:8004"`, `env_file: .env` (`RIKO_OPS_KEY`), volume
`riko-ops-data:/data`, `restart: unless-stopped`, healthcheck on `/health`, memory limit 1 GB. No GPU.

## Part B: hub side

### Env and built-in MCP servers

- `hub/compose.yaml` `environment:` gains `RIKO_OPS_URL` and `RIKO_OPS_KEY` (blank defaults).
- When both are set, the hub adds **env-default MCP servers** (same semantics as the built-in
  `homeassistant` server: editable/disable-able on the page, reset brings them back; a saved server of the
  same name wins) named `linux`, `proxmox`, `opnsense`: `transport: "http"`,
  `url: <RIKO_OPS_URL>/mcp/<name>`, `headers: {"Authorization": "Bearer ${RIKO_OPS_KEY}"}` (template,
  expanded at connect time). Only backends that riko-ops's `/admin/status` reports `configured &&
  enabled` are added; the list is refreshed on hub start, after a Homelab-tab save, and on reconnect.
  Tools appear as `mcp_linux__…`, `mcp_proxmox__…`, `mcp_opnsense__…`.
- Permissions: `readOnlyHint` tools default to `always`, everything else `ask` (existing MCP rule; check
  it holds for these servers). Home Assistant's server and its settings are untouched.

### Routes (all require the hub key; docs/API.md documents them)

- `GET /api/homelab/status` → `{configured: bool (RIKO_OPS_URL+KEY set), reachable: bool, error,
  backends: …riko-ops status…, mcp: {name: hub-side MCP connection state + tool count}}`.
- `GET /api/homelab/config` → riko-ops masked config (secrets as `{"set": bool}`).
- `PUT /api/homelab/config` → forwarded to riko-ops; then refresh the env-default servers and reconnect
  the changed ones; returns the masked config + status.
- `GET /api/homelab/ssh-key` → riko-ops public key + fingerprint.
- `POST /api/homelab/test/{name}` → forwarded.
- riko-ops unreachable → `502 {error: "riko-ops unreachable"}`; not configured → `503 {error: "homelab
  not configured (RIKO_OPS_URL/RIKO_OPS_KEY)"}`. Request/response bodies of these routes are never logged
  and secrets never stored in the hub DB.

### Page: "Homelab" tab

A new top-level tab button `Homelab` (after Animations, before Settings). Follows the settings-page rules
(blank secret = keep, keys write-only, Save disabled until loaded, only changed fields sent):

- Status strip: riko-ops reachable / not configured, and per backend a badge (off / ready N tools /
  error message) with a "Test" button.
- **Linux hosts:** editable table alias / host / user / port, add/remove rows; per row "Test". Shows
  riko-ops's **SSH public key** with a Copy button and the exact owner steps (create a non-root user
  without sudo, add the key to its `authorized_keys`).
- **Proxmox:** URL, token ID, token secret (write-only), verify TLS, enabled; steps: create user
  `riko@pve` (Proxmox VE realm, not PAM), role **PVEAuditor** on `/` for the user AND for its privilege-separated API token (the token gets the intersection).
- **OPNsense:** URL, API key + secret (write-only), verify TLS, enabled; steps: a user in a group with
  read-only privileges only, create its API key; never enter SSH details.
- Advanced (collapsed): `extra_allow` per backend, with the warning that widened tools ask each time.
- Remote commands note: actions on hosts (restarts etc.) go through the desktop app's `run_command`
  with hosts from `commands.hosts` in `character_config.local.yaml`, each asking first.

### Prompt and speech

- When any homelab server is ready, the hub prompt gets one short block: what each server is for, the
  host aliases (from riko-ops config, names only, no addresses), "answer in plain spoken words: '<host> is
  at 92 % memory', never tables, raw JSON or IP addresses aloud", and "for actions on a host use
  `run_command` with `host`, which asks the owner".
- Results already go through the speech cleaner (no new cleaner rules unless a test shows raw JSON/IPs
  are spoken).

## Part C: desktop side, `run_command(host=…)`

Extends docs/COMMANDS.md (that doc gets a "Remote hosts" section).

- Config: `commands.hosts` in `character_config.yaml` (tracked: empty list + a commented
  `192.0.2.x` example) and the owner's real list in `character_config.local.yaml`:
  `{alias, ssh: "user@host" | ssh_config alias, port?, identity_file?, auto_read_only: bool (default true)}`.
- Tool: `run_command(command, cwd?, timeout?, host?)`; `host` must be a configured alias (unknown → error
  listing the aliases). The tool description lists the aliases (names only). No `host` = the PC, exactly
  as today.
- **Same `decide()`** on the command text, with remote context: every refusal applies unchanged (sudo/su,
  power, compositor/session, disk destroyers, wrappers, shell-string segments, too-complex). The
  allowlist auto-runs only when the host has `auto_read_only: true`; "under `$HOME`/`/etc`" file-size and
  path rules that can't be checked remotely make those commands ASK instead of auto-run. `docker ps|images|
  logs --tail N (N ≤ 500)|stats --no-stream|compose ls|compose ps` auto-run remotely;
  `docker inspect <name>` (any form, incl. `container|image|volume|network inspect`) ASKS — its output
  prints the container's environment (`Config.Env`), which routinely holds plain passwords and API
  tokens the redactor can't recognize; `docker compose config` ASKS (it prints the resolved
  environment/secrets). `docker restart|start|stop <name>` and `systemctl restart|start|stop <unit>`
  ASK. Everything else asks.
  `~`, `$HOME` and relative paths mean the REMOTE user's home: the `rm -r/-f` on `~`/home refusal and the
  secret-path rules (`~/.ssh`, `.env`, `/etc/shadow`, …) apply to them as written, and the PC's own home
  path is never substituted. The remote `cwd` defaults to the remote home (no local existence check).
- Approval bubble shows **host alias + exact command**.
- Execution: `ssh -T -o BatchMode=yes -o ConnectTimeout=8 -o ClearAllForwardings=yes -o
  ForwardAgent=no -o ForwardX11=no -o RequestTTY=no -o PermitLocalCommand=no [-p port] [-i identity
  -o IdentitiesOnly=yes] <ssh target> -- <remote string>`, stdin `/dev/null`, argv (no local shell). The
  remote string is `shlex.join(argv)` for single-argv commands and the exact approved string for
  shell-syntax commands. Same timeout/output cap/redaction/audit (`[cmd] … @<alias>`), same lock, same
  env scrub (so keys must be file keys: `identity_file` or the user's ssh config).
- Recipes gain host-aware entries ("is <host> up / how loaded is <host>" → `uptime` on that host,
  "restart the <name> container on <host>" → `docker restart <name>` with `asks: true`).
- Tests: never a real ssh; exact-argv tests for the ssh invocation (check flags against `ssh -G` /
  `man ssh_config` names), refusals with `host`, unknown host, approval text, recipes honesty.

## ssh-mcp review (tufantunc/ssh-mcp 2.27.1)

Reviewed 2026-11-21 at tag `v2.27.1` (commit `69cb01f`, released the same day), ~18k lines of TypeScript.
Built locally and probed the real `classifyCommand()` and `PolicyEngine.evaluate()` with the compiled-in
defaults (profile role `operator`, group `prod`, `approvalPolicy: ask-destructive`).

**What is good.** Serious, actively hardened code: a real shell grammar (POSIX + Windows dialects, the
worse reading wins), wrapper/broker unwrapping for elevation (`timeout 5 sudo id` → privileged),
`curl … | bash`, `base64 -d | sh`, interpreter `-c`/`-e` one-liners and `find -delete` → destructive,
denylisted absolute-path deletes, re-evaluation after config reloads, per-call audit store, TOFU host
keys, bearer auth with failure rate-limiting on the HTTP transport, `sudo -S` password kept away from the
command's stdin (a fixed advisory), many published GHSAs fixed. Refuses to run until a config exists.

**Why it isn't used for Riko (decision 5 stands).**

1. **The classifier is a denylist, and its default class runs without approval.** Anything not recognised
   as destructive/privileged is `safe` (`classifier.ts` last line), and `run-command` only asks for
   `destructive`/`privileged` under the default `ask-destructive`. With the default rules an operator
   profile **allowed without approval**: `rm -rf ~`, `env X=1 bash -c 'rm -rf ~'`, `echo hi > ~/.bashrc`,
   `crontab -r`, `systemctl stop sshd`, `apt-get remove -y openssh-server`, `docker compose down -v`,
   `docker rm -f <c>`, `docker run -v /:/host … chroot /host` (root via the docker group), `zfs destroy`,
   `pct destroy 101`, `nc -e /bin/sh …`. `rm -rf /home/ops` was denied but `rm -rf ~` (the same
   directory) allowed. Riko's `decide()` is an allowlist: all of those ask, and the two `rm -rf ~`
   forms refuse.
2. **Approval depends on MCP elicitation**, which the hub's MCP client doesn't implement, so every
   `require-approval` would fail as `APPROVAL_UNAVAILABLE`, and the ask would never reach the owner's
   approval bubble on the desktop. Its acceptance check also treats an `accept` without the `confirm`
   field as approval (`content?.confirm !== false`; the field isn't `required` in the schema).
3. **One policy for PC and servers.** `run_command(host=…)` reuses the adversarially tested
   `riko/commands/policy.py`, the same approval bubble, the same audit line and redaction.

`ask-all` would close point 1 but turns every `ls` into an ask through an approval path the hub can't
show (point 2). If it is ever reconsidered: `approvalPolicy = "ask-all"` or role `viewer` only, a
non-root user without docker-group membership, and elicitation support in the hub first.

## Status

- 2026-11-21: contract written; Parts A+B dispatched (overnight), Part C after.
- 2026-11-22: **Part C implemented** (branch `homelab-cmd`): `run_command(host=…)` per the
  contract above — same `decide()` with remote-home rules, host-aware recipes, exact ssh argv
  (options verified against `ssh -G`, OpenSSH 10.6), `@<alias>` audit line; docs/COMMANDS.md
  gained the *Remote hosts* section; hosts are configured in `commands.hosts`
  (`character_config.local.yaml` on the owner's PC).
- 2026-11-22: **All three parts merged and deployed.** riko-ops runs on eve (`~/AI/Docker/riko-ops`,
  :8004, healthy, ~50 MB RAM; key only in its `.env`); the hub has `RIKO_OPS_URL/KEY` and shows the
  **Homelab** tab. Review fixes: exact gateway pins (`mcp==2.3.0`), no MCP resource/prompt proxying,
  hub discovery retries until riko-ops is up (15 s doubling to 10 min, then every 10 min), a PUT now
  reconnects the backends riko-ops restarted, and remote `docker inspect` / `compose config` ask (they
  print container env secrets). The cross-system probe (`scripts/homelab_cross_system_probe.py`: real
  riko-ops image + throwaway sshd + real scratch hub + one real chat) passed 22/22: she answered uptime
  and memory for the test host through `mcp_linux__*` with no address spoken, and a deny edit removed
  the tool from the hub. Live hub: all three backends `off` (no credentials yet), Home Assistant
  unchanged (ready, 21 tools).
- Waiting on the owner: the accounts and keys (see *Owner steps*).

## Owner steps (to switch it on)

1. **Linux hosts:** on each host, create a non-root user without sudo (and outside the `docker` group,
   unless container status matters to you: that group is root-equivalent), and add the public key from
   the Homelab tab to its `~/.ssh/authorized_keys`. Then add the row (alias / address / user / port) on
   the tab and press Test.
2. **Proxmox:** Datacenter → Permissions → Users: add user `riko` in realm **Proxmox VE authentication
   server** (`riko@pve`, not Linux PAM: no shell account on the node, nothing to keep in sync across
   cluster nodes, and the token is the only credential used). Permissions → Add → User Permission: path
   `/`, user `riko@pve`, role **PVEAuditor**. API Tokens → Add: user `riko@pve`, a token ID (e.g.
   `riko-ops`), privilege separation on; then Permissions → Add → API Token Permission: path `/`, that
   token, role **PVEAuditor**. Both grants are needed: a privilege-separated token gets the INTERSECTION
   of its own and the user's permissions. Enter the URL, token ID (`riko@pve!riko-ops`) and secret, then
   press Test.
3. **OPNsense:** System → Access → Groups: create a group with read-only privileges (dashboard,
   diagnostics and status pages only), add a user to it, and create an API key for that user. Enter the
   URL, key and secret, then press Test. Never give it SSH details.
4. **Remote commands from the desktop app:** restart `uv run desktop.py`. The hosts `eve` and `nemu` are
   already in `character_config.local.yaml` (`commands.hosts`) with your own keys. Read-only commands
   run without asking; restarts and everything else pop the approval bubble.

