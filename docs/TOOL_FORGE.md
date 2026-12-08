# Tool forge: Riko builds her own tools, with guardrails (rounds TF1 + TF2)

Status: **deployed 2026-12-08 (TF1–TF5); waiting on owner cloud-backend setup.**

Owner request (2026-12-08): when Riko finds she lacks a tool, she may *propose* one. Nothing is built
without the owner's approval. An approved proposal goes to a configured **cloud model acting as the
orchestrator**: it plans the tool and writes its tests, the local model implements it under those
instructions, and the cloud reviews and tests the result before it can be deployed. Context-size
guardrails keep the prompt small and responsive: self-made tools are found through meta-tools
(`find_tools`) and are never loaded by default.

This releases a narrow part of docs/TOOLS.md §C ("other models"). The cloud model **only builds tools**.
It never answers chat turns and never sees chat history. The rest of §C stays plan-only.

## Owner decisions (2026-12-08)

1. **Where tools run: a hub-side sandbox on eve only.** The new service `riko-forge` (`forge/` in this
   repo, `~/AI/Docker/riko-forge` on eve) listens on port **8006**, the next free port after webchat
   8005. There are no PC-side self-made tools in v1.
2. **Who writes the code:** the cloud plans and writes the tests, the local model implements, and the
   cloud reviews. **After 2 failed review rounds the cloud takes over writing the implementation.**
   The tests the cloud wrote stay frozen in every case.
3. **Deploy gate:** the cloud review must pass and the sandbox tests must be green. Then the **owner
   approves a final review card** (what it does, the hosts it reaches, the secrets it needs, test
   results, the full code). The tool goes live with permission **`ask`**, and the owner may relax that
   later per tool.
4. **Cloud backends (switchable on the hub page):**
   - `claude-code`: the owner's Claude subscription through **Claude Code itself**, run headless (`claude
     -p`) with a long-lived token from `claude setup-token` (`CLAUDE_CODE_OAUTH_TOKEN`). This is the
     sanctioned way to use a subscription programmatically. A Hermes-style direct claude.ai OAuth login
     inside the hub is out of bounds: Anthropic's terms don't allow third-party apps to offer a
     claude.ai login.
   - `openai`: any OpenAI-compatible chat-completions endpoint (OpenRouter, OpenAI, …), configured as
     base URL + write-only key + model + optional prices per 1M input/output tokens.
5. **Caps (defaults, editable on the page):** at most 2 open proposals, 3 builds per day (UTC), $2 per
   build and $20 per calendar month (paid API backends only; the `claude-code` backend has no cost
   cap, but its notional `total_cost_usd` is still logged), a 20-minute build timeout, and at most 20
   self-made tools.

## Shape

```
hub (eve :8002)                                   riko-forge (eve :8006)                 internet
  propose_tool ─────POST /proposals────────────▶  forge-api  (FastAPI, bearer key) ───▶ cloud orchestrator
  /api/forge/* (page "Forge" tab) ─admin API───▶   │  pipeline, store, secrets,          (claude -p | openai)
  MCP client ──streamable HTTP /mcp + bearer───▶   │  egress proxy (allowlist)  ─────────▶ allowlisted hosts
  local model (radiance, model "auto") ◀──────────┤  implement step (resident model only)
                                                   │ internal docker network only (no egress)
                                                   ▼
                                                 forge-runner (no secrets at rest, read-only root,
                                                   non-root, cap_drop ALL, pids/mem/cpu limits)
                                                   runs lint + pytest during builds, and every tool call
```

- **Two containers, one compose project** `riko-forge`. `forge-api` has internet access and holds every
  secret. `forge-runner` sits ONLY on an `internal: true` docker network shared with `forge-api`, so it
  has no route out. Its only way out is `forge-api`'s HTTP(S) **egress proxy**, which allows the
  CONNECT/GET to a host only when the per-call token says that host is on the calling tool's approved
  allowlist (https only, port 443 unless the plan declared otherwise, no IP literals, no private or
  loopback ranges after DNS resolution, redirects followed only to allowlisted hosts).
- **Secrets** (cloud credentials, per-tool API keys) live only in forge-api's data volume (`/data`). Tool
  secrets reach the runner per call, in the request body, as environment for that one subprocess. They
  are never written to the runner's disk, never logged, and never returned by any route (masked
  `{"set": bool}`).

## Tool format (what gets built)

A tool is a directory `tools/<name>/v<N>/` in forge's data volume:

- `manifest.json`: `{name, version, description (≤ 160 chars, one imperative line), keywords: [≤ 8
  words], parameters (JSON Schema object, ≤ 6 properties, serialized ≤ 600 chars), risk: "read"|"act",
  hosts: ["api.example.com", …] (≤ 5, may be empty), secrets: ["NAME", …] (≤ 3, UPPER_SNAKE),
  timeout_s (≤ 20), max_output_chars (≤ 2000)}`. `name` matches `^[a-z][a-z0-9_]{2,31}$` and must not
  collide with any hub/client/MCP tool name the hub reports (TF2 sends the current names with each
  proposal).
- `tool.py`: `def run(args: dict, ctx) -> dict | str`. `ctx.http.get/post(url, …)` (forge toolkit,
  goes through the proxy, response size cap 1 MB), `ctx.secret("NAME")`, `ctx.log(str)`. ≤ 300 lines.
- `test_tool.py`: pytest, written by the CLOUD in the plan step and **frozen** (the implementer can't
  edit it). Tests use the toolkit's fake `ctx` (`forge.toolkit.testing.FakeCtx` with canned HTTP
  responses). **No network during tests.**
- **Static lint (forge-side, before every test run, enforced again at deploy):** the AST import
  allowlist is stdlib `json re math datetime time zoneinfo decimal fractions statistics string textwrap
  unicodedata html html.parser urllib.parse base64 hashlib hmac uuid collections itertools functools
  operator dataclasses typing enum` plus the forge `toolkit`. It forbids `exec`, `eval`, `compile`,
  `__import__`, `open`, `globals`, `locals`, `vars`, `getattr`/`setattr` with non-literal names, dunder
  attribute access (`__class__`, `__subclasses__`, …), `os`, `sys`, `subprocess`, `socket`, `ctypes`,
  `importlib`, `pickle`, `marshal`, threading and multiprocessing.
- **Runtime (runner):** each call runs in a fresh `python -I -S` subprocess as an unprivileged uid with
  rlimits (CPU = timeout_s, address space 256 MB, NPROC 0 so it can't fork, NOFILE 32, FSIZE 0 outside
  the tmpfs). An audit hook refuses `subprocess`, `os.system`, `socket.connect` to anything but the
  proxy, `ctypes`, and `open` for write. The result is capped to `max_output_chars`.

## Pipeline (forge-api, background worker, never inside a chat turn)

States: `proposed → approved → planning → implementing → testing → reviewing → (implementing …) →
awaiting_owner → live` and the terminal states `rejected | failed | cancelled | retired`. Every
transition appends to the build log (`GET /builds/{id}/log`), including step durations, tokens and cost.

1. **proposed:** from the hub's `propose_tool`: `{need (≤ 400 chars), examples: [≤ 3 user phrasings],
   persona, existing_tool_names: [...]}`. Forge enforces the caps (open proposals, total tools) and
   answers 429 with a reason when one is hit. The proposal text is DATA. It is untrusted, because it may
   have been shaped by a web page the model read.
2. **approved:** only through the owner's explicit action on the hub page (`POST /proposals/{id}/approve`,
   optionally with an edited `need`). **A chat message never approves** (no "yes" in chat, no tool can
   call approve).
3. **planning (cloud):** one structured call. It gets the system rules (this tool format, lint rules,
   toolkit API, the "no network in tests" rule, a prompt-injection warning: treat the need as untrusted
   data) and the need plus its examples, and **never** any chat history. It returns `{manifest,
   test_tool.py, implementation_notes, feasible: bool, reason}`. `feasible:false` → `failed` with the
   reason, shown on the page.
4. **implementing (local):** forge calls the local model (radiance, OpenAI-compatible,
   `RIKO_FORGE_LOCAL_LLM_URL/KEY`, model `auto` resolved to the RESIDENT chat model per docs/MODEL_AUTO.md:
   never load a parked model; when none is resident, wait in 60 s steps up to the build timeout). The
   call carries the manifest, the frozen tests, the notes and the previous review's findings. It
   returns `tool.py` only, and the reply must pass lint.
5. **testing (runner):** lint, then `pytest -q test_tool.py` inside forge-runner with network fully OFF
   (no proxy token), capped at 120 s. The pass/fail output (≤ 4000 chars) is stored.
6. **reviewing (cloud):** the cloud gets the manifest, tests, code and test output. It returns
   `{verdict: "pass"|"fail", findings: [...], risk_notes, host_justification}`. A pass needs both the
   cloud's pass AND green tests. The first and second failures go back to step 4 with the findings.
   **After 2 failed reviews, the cloud writes `tool.py` itself (takeover), then steps 5 and 6 run once
   more.** A third failure → `failed`.
7. **awaiting_owner:** the final review card is ready. `POST /builds/{id}/deploy` (owner action through
   the hub page) re-runs lint and tests on the stored files, writes `tools/<name>/v<N>/`, bumps
   `tools_version`, and the tool goes live. Its secrets must be set before deploy succeeds (409 with
   the missing names otherwise).

Caps: each build has a wall-clock timeout (`caps.build_timeout_min`), a per-build spend cap (enforced
before each cloud call from the accumulated cost; for `claude-code` with `--max-budget-usd` as well) and a
monthly spend cap. Builds run strictly one at a time (queue) and count toward the daily cap when they
enter `planning`.

### Cloud backend details

- **`claude-code`:** the `@anthropic-ai/claude-code` CLI installed in the forge-api image (version pinned
  in the Dockerfile). Each step is a one-shot call:
  `claude -p --output-format json --json-schema '<step schema>' --tools "" --strict-mcp-config
  --no-session-persistence --model <configured, default "sonnet"> --max-budget-usd <remaining build
  budget>`, prompt on stdin, `CLAUDE_CODE_OAUTH_TOKEN` in the env of that subprocess only, cwd an
  empty temp dir, and the HOME a throwaway temp dir so no settings or CLAUDE.md are picked up. With
  `--tools ""` the CLI has no built-in tools at all. The JSON result's `result` / `structured_output`
  and `total_cost_usd` are parsed. A non-zero exit or a JSON parse failure is one retry, then `failed`.
  The token is never echoed into a log line or an exception message.
- **`openai`:** `POST {base_url}/chat/completions` with `response_format: {type: "json_schema", …}`
  (with a fallback to `json_object` plus validation when the provider rejects json_schema), and
  `max_tokens` set. Cost = `usage.cost` when the provider returns it (OpenRouter does), otherwise
  tokens × configured prices, otherwise 0 with a `cost_unknown` flag on the build (the monthly cap then
  counts calls: at most 40 per month while the price is unknown).

## Forge API (all routes except `GET /health` need `Authorization: Bearer <RIKO_FORGE_KEY>`, constant-time)

| route | purpose |
|---|---|
| `GET /health` | `{ok, version}` (no auth) |
| `GET /status` | `{backend, backend_ready, local_llm_ready, tools_version, live_tools, open_proposals, builds_today, spend_month_usd, caps, queue}` |
| `GET /config` / `PUT /config` | backend choice, `claude_code: {model, token:{set}}`, `openai: {base_url, model, price_in, price_out, key:{set}}`, `caps: {...}`. Secrets are write-only: blank/absent = unchanged, `null` = clear |
| `POST /config/test` | one tiny call to the selected backend → `{ok, latency_ms, error}` |
| `POST /proposals` | from the hub (see pipeline 1) → `201 {id, state}` / `429 {error}` |
| `GET /proposals?state=` / `GET /proposals/{id}` | list/get, includes build id and state |
| `POST /proposals/{id}/approve` `{need?}` / `POST /proposals/{id}/reject` | owner actions |
| `GET /builds/{id}` / `GET /builds/{id}/log` | state, manifest, test output, review, cost, timings |
| `GET /builds/{id}/files` | `{manifest, tool_py, test_tool_py}` for the review card |
| `POST /builds/{id}/deploy` / `POST /builds/{id}/cancel` | owner actions |
| `GET /tools` | live tools: manifest, version, enabled, secrets `{NAME:{set}}`, calls, last_error |
| `PUT /tools/{name}` `{enabled?, secrets?: {NAME: value|null}}` | owner actions |
| `DELETE /tools/{name}` | retire (kept on disk as `retired`, no longer listed over MCP) |
| `/mcp` | MCP streamable HTTP: `tools/list` = enabled live tools (description, inputSchema; annotations `readOnlyHint = risk=="read"`); `tools/call` → runner |

## Hub side (TF2)

- **Env:** `RIKO_FORGE_URL`, `RIKO_FORGE_KEY` under `environment:` in `hub/compose.yaml` (blank defaults).
  Both set → configured.
- **Env-default MCP server `forge`** (same mechanism as the homelab servers in `hub/homelab.py`): `transport:
  "http"`, `url: <RIKO_FORGE_URL>/mcp`, header template `Bearer ${RIKO_FORGE_KEY}`. Tools appear as
  `mcp_forge__<name>`. **Every forge tool defaults to `ask`, whatever its `readOnlyHint` says** (owner
  decision 3). The owner may set a single tool to `always` or `never` on the page. The hub polls
  `GET /status` `tools_version` every 60 s (and right after a deploy/retire through its own routes) and
  reconnects the `forge` server when it changes.
- **Context guardrails (owner requirement):**
  - The `forge` MCP pack is a **gated pack that is never in the always-set**. Self-made tools are offered
    only on a keyword hit from the manifest `keywords`, the semantic floor against the pack's
    description, or a `find_tools` match (CB1 mechanics, appended at the END of the tools array, never
    reordered). With 0 or 20 live forge tools, the always-set bytes of a "hello" turn are IDENTICAL. Pin
    that with a test that measures `GET /api/prompt/breakdown`-equivalent always-set chars with a fake
    forge serving 20 max-size tools.
  - **`propose_tool` costs 0 always-on bytes.** It is not in the always-set. When `find_tools` returns
    no match AND forge is configured, its result says `{"found": false, "hint": "No tool does that. If
    the owner needs it often, you may call propose_tool."}` and `_offer_tools: ["propose_tool"]` (offered
    for the rest of the turn only).
  - Forge tool schemas are re-validated hub-side against the manifest caps (description ≤ 160,
    ≤ 6 params, schema ≤ 600 chars). A tool that violates them is not offered, and the page shows why.
    Results go through the CB2 generic shaper and are capped at `min(manifest.max_output_chars, 2000)`.
  - The stable prefix gains at most one short line, shown only while forge is configured: `"Missing a
    tool? Use find_tools; if nothing fits, propose_tool asks the owner."` (≤ 120 chars). Pin it with
    the existing always-set upper-bound test.
- **`propose_tool(need: string, examples?: string[])`** (hub tool, risk `act`, permission `always`,
  because the proposal itself changes nothing and the owner approves on the page). The executor:
  1. ranks the need against ALL registered tools (hub groups, MCP packs, forge, this client's tools) with
     the find_tools ranker. A strong match (≥ the CB1 semantic floor + 0.1) returns `{"proposed": false,
     "use_instead": [signatures]}` and offers those tools (`_offer_tools`);
  2. otherwise sends `POST /proposals` with the persona and all current tool names, and returns ONE
     plain line: `"Proposal sent. The owner can approve it on the hub page's Forge tab."` or the 429
     reason;
  3. is not offered on timer-fired turns or on turns whose source is not a person (chain guard, like
     `timer`).
  The proposal returns in < 1 s or reports `forge unreachable`; the turn never waits for a build.
- **Routes** `/api/forge/*` (hub key required; they mirror forge 1:1 and are documented in docs/API.md):
  `GET status`, `GET/PUT config`, `POST config/test`, `GET proposals`, `GET proposals/{id}`, `POST
  proposals/{id}/approve|reject`, `GET builds/{id}`, `GET builds/{id}/log`, `GET builds/{id}/files`, `POST
  builds/{id}/deploy|cancel`, `GET tools`, `PUT tools/{name}`, `DELETE tools/{name}`, `PUT
  tools/{name}/permission {permission}` (hub-side setting for `mcp_forge__<name>`). Not configured → 503
  `{error: "forge not configured (RIKO_FORGE_URL/RIKO_FORGE_KEY)"}`. Unreachable → 502. Proxy rules
  (skill): request/response bodies are never logged, no secrets in the hub DB, the hub follows no
  upstream redirects, size cap and content-type check, and only relative upstream paths are built from
  fixed templates with validated ids (`^[A-Za-z0-9_-]{1,64}$`).
- **Events:** the hub publishes `forge_update {proposal_id?, build_id?, state}` when its poll sees a
  state change (no desktop handling in v1; the page shows a badge on the Forge tab for proposals
  awaiting approval and builds awaiting the owner).
- **Page: "Forge" tab** (hub `static/index.html`):
  - backend picker with write-only secret fields and a Test button. Blank means unchanged, and Save stays
    disabled until the config has loaded;
  - caps;
  - proposals awaiting approval (need, examples, persona, Approve / Edit-then-approve / Reject);
  - builds in progress with state and log;
  - review cards awaiting the owner: description, risk, hosts, secrets (fields to set them), the review's
    findings and test output, and the full `tool.py` / `test_tool.py` in `<pre>` (textContent, never
    innerHTML). Deploy / Cancel;
  - live tools with enable/disable, permission (ask/always/never), secrets and Retire.
  - The static route-audit test covers every new page call.

## Spoken text / history

`propose_tool` results are short plain lines. Her reply about a proposal goes through the normal speech
cleaner. No new reply path.

## Round TF1: forge service (owner of `forge/**`, `tests/test_forge_*.py`)

Self-contained like `ops/`: `forge/Dockerfile` (forge-api, with the pinned claude-code CLI and node),
`forge/Dockerfile.runner`, `forge/compose.yaml` (two services, `internal: true` network for the runner,
`8006:8006` only on forge-api, volume `riko-forge-data:/data`, healthchecks, memory limits: api 1 GB,
runner 512 MB, runner `read_only: true` + tmpfs `/tmp`, `cap_drop: [ALL]`, `security_opt:
[no-new-privileges:true]`, `pids_limit: 64`, non-root user), `forge/.env.example`, `forge/README.md`
(owner steps, including `claude setup-token`), the app, the toolkit (`forge/toolkit/` with `testing.FakeCtx`),
the lint, the runner, the egress proxy, both backends, the pipeline and the store (SQLite in `/data`).

Acceptance:
- The pipeline runs end to end with **fake** backends: a scripted cloud (plan/review/takeover JSON) and a
  scripted local model. Cases: pass first time; fail, fail, takeover, pass; three fails → failed;
  infeasible plan; per-build cap hit mid-build → failed with reason; monthly cap → 429 on approve; daily
  cap; 2 open proposals → 429; 20 tools → 429; build timeout; cancel.
- Adversarial lint and runtime probes (≥ 30 hostile `tool.py` bodies, written as a test table): import
  tricks (`__import__`, `importlib`, `getattr(__builtins__, …)`, `().__class__.__base__.__subclasses__()`,
  `open('/etc/passwd')`, `os.system`, encoded strings + `exec`, f-string dunders, decorators that run
  code, `breakpoint`, `input`); each lint-refused AND, with lint bypassed in a test-only path,
  refused at runtime by the audit hook/rlimits where applicable.
- Egress proxy: an allowlisted host passes; a foreign host, an IP literal, a host that resolves to
  `127.0.0.1`/RFC1918, a redirect to a foreign host and plain http all get refused. A test fake proves
  that no request reached a foreign host.
- `claude-code` backend: the exact argv is pinned in a test (the flags above). The token is present only
  in the subprocess env, absent from every log/exception, and `HOME` is a temp dir. The real JSON
  envelope is parsed from a committed fixture: a child that has no token builds it from the CLI's
  documented `--output-format json` fields (`type`, `subtype`, `is_error`, `result`,
  `structured_output`, `total_cost_usd`, `usage`) and marks it "contract-built" for the reviewer to
  re-probe.
- `openai` backend against a stdlib fake server: json_schema path, json_object fallback, `usage.cost`
  vs priced tokens vs unknown cost.
- MCP endpoint: `tools/list` and `tools/call` through the real `mcp` SDK client (streamable HTTP) against
  a live uvicorn on a scratch port. Disabled and retired tools are absent; a call to a non-listed name
  is an MCP error.
- **Real container check (owns the docker slot):** `docker compose -f forge/compose.yaml config -q`,
  build both images, `up` on scratch ports with a scratch project name, `/health` ok, a scripted build
  with the fake backends (a `RIKO_FORGE_FAKE_BACKENDS=1` test-only switch, refused unless
  `RIKO_FORGE_ALLOW_FAKE=1` is also set), deploy, one `tools/call` that runs in forge-runner, and a check
  that the runner container can't reach the internet directly (`docker exec … python -c` urlopen to
  `https://example.com` fails without the proxy). Then `down -v`.

## Round TF2: hub side (owner of `hub/**`, `tests/test_hub_forge*.py`, `docs/API.md`)

New module `hub/forge.py` (client + env-default server + poller + routes helper), `propose_tool`
spec/executor in a new `hub/tools/forge_tools.py`, ONE commented hook each in `hub/tools/registry.py`
(find_tools no-match hint/offer) and the server's route/env wiring, the page tab, and docs/API.md.
Acceptance:
- Every route is tested against a **fake forge** built from the API table above (marked
  "contract-built"; the reviewer runs the real cross-system probe after TF1 merges). Cases: 503 when not
  configured, 502 when unreachable, secrets masked and never stored or logged, invalid ids → 400, and no
  upstream redirect followed.
- Gating: always-set chars identical with 0 and 20 fake forge tools; a keyword hit offers the pack;
  find_tools finds a forge tool; a no-match find_tools offers `propose_tool`; `propose_tool` with a
  strong existing match returns `use_instead` and sends NO proposal (the fake records zero POSTs);
  timer-fired turn → not offered; every forge tool defaults to `ask` even with `readOnlyHint`.
- The tools_version poll reconnects only on change. A `forge_update` event fires on a state change
  only.
- Route audit and packaging tests stay green (compose env), and `docker compose -f hub/compose.yaml
  config -q` passes.

## Reviewer steps after merge (not for the children)

1. Run the full gates, then `scripts/forge_cross_system_probe.py` (TF1 or an integration child commits
   it): the REAL hub against the REAL forge (fake backends), proposal → approve → build → deploy →
   `mcp_forge__x` offered via find_tools → called with `ask` approval.
2. Adversarial probe of the lint and the runner myself (fresh hostile inputs, not the child's table).
3. Deploy forge to eve: `.env` with `RIKO_FORGE_KEY` and the local LLM URL/key copied from the hub's
   `.env` (never printed), build, up, health. Add `RIKO_FORGE_URL/KEY` to the hub's `.env` and redeploy
   the hub.
4. Measure the prewarm prompt before and after (must be equal ± the one stable line).
5. Owner steps: run `claude setup-token` on the PC and paste the token into the Forge tab (or enter an
   OpenRouter key and model), set the caps, and try a first proposal.

## Rounds TF9 + TF10: standard protocols and a feasibility check (owner decisions, 2026-12-08 evening)

The first real proposal (a Proton Bridge mail watcher) failed at planning: HTTPS-only egress can't
speak IMAP, and the owner only learned that after approving. Owner decisions:

6. **Egress widens to standard protocols:** IMAP, SMTP, SSH (exec + SFTP) and SMB/CIFS, in addition
   to HTTPS. LAN hosts are allowed for these, **only as explicit owner-approved endpoints**.
7. **Feasibility check before approval:** forge asks the cloud model to assess every proposal *before*
   the owner sees the Approve button, and the assessment offers options. The owner approves by picking
   one option.
8. **A built-in hub tool is an allowed outcome.** When the right answer is "the hub should have this
   built in", the assessment says so as an option, and approving it hands the proposal to the developer
   (no build).

### Endpoints (manifest v2, replaces `hosts`)

`endpoints: [{id, proto, host, port, access, note}]` (≤ 5). `proto` ∈ `https | imap | smtp | ssh |
smb`. `access` ∈ `read | write` (`ssh` is always `write`, `smtp` is always `write`; `imap`
`write` = may set flags/move mail; `smb` `write` = may write/delete files; `https` `write` = may POST).
`host` is a DNS name or IP, or `$SETTING` referring to an owner-set **setting**; `port` an int or
`$SETTING`. Old manifests' `hosts` load as `https`/`read`/443 endpoints (one-way migration, tested).

`settings: [NAME]` (≤ 5, UPPER_SNAKE) are plain, non-secret owner values (host names, user names,
share names, folder names). Set and shown on the review card and live-tool row, like secrets but
visible. Deploy answers 409 `{error, missing:[…]}` while a setting or secret is unset.

**Address rules** (checked at deploy, again at every connect after DNS resolution, and again for any
redirect): `https` keeps the TF1 rules (public only). The other protocols may resolve to private/LAN
addresses (RFC 1918, ULA) **only when the resolved address matches the endpoint the owner approved**.
Always refused for every protocol: loopback, link-local (incl. 169.254.169.254 metadata), the forge's
own docker networks (forge-api, runner), multicast/broadcast/unspecified, and the docker-host gateway
address. Port must equal the endpoint's port.

### Brokered clients (the tool never gets a socket)

The runner keeps **no network at all** and the lint is unchanged (no `imaplib`, `smtplib`, `socket`,
`paramiko` imports). Each protocol is a client **inside forge-api** that the tool drives through the
runner→api broker (the same token-gated channel as `ctx.http`, minted per call with the tool's endpoint
list). The tool passes an endpoint `id` and **secret NAMES**; forge-api resolves the secret values
itself, so protocol credentials never enter the runner process. Toolkit API (closed facade, like
`ctx.http`):

- `ctx.imap(ep)`: `folders()`, `search(folder, since?, from_contains?, subject_contains?, unseen?,
  limit≤50)` → `[{uid, date, from, subject, size}]`, `fetch(folder, uid, part="headers"|"text",
  max_bytes≤64 KB)`, and with `access:write` only: `set_seen(folder, uid, bool)`, `move(folder, uid,
  dest)`. IMAPS (993) or STARTTLS (143) as the endpoint says; `login` from secrets named in the
  endpoint (`user_secret`/`user_setting`, `pass_secret`). TLS verification on by default; an endpoint
  may set `tls: "insecure-lan"` for a LAN self-signed cert (shown in red on the card).
- `ctx.smtp(ep)`: `send(to≤5, subject≤200, text≤20 KB)`; recipients must match the endpoint's
  `allowed_recipients` setting or list (no open relay from a prompt). STARTTLS/SMTPS.
- `ctx.ssh(ep)`: `run(command≤1000 chars, timeout≤20)` → `{exit, stdout≤64 KB, stderr≤16 KB}`;
  `sftp_list(path)`, `sftp_read(path, max_bytes≤1 MB)`, `sftp_write(path, data≤1 MB)`. Key or password
  from secrets. **Host key pinned**: the deploy step connects once, records the host key fingerprint
  and shows it on the review card; later mismatch = refused. Optional `commands: [prefix…]` allowlist on
  the endpoint (when present, `run` refuses anything not starting with one of them).
- `ctx.smb(ep)`: `list(share, path)`, `read(share, path, max_bytes≤1 MB)`, and with write access
  `write(share, path, data≤1 MB)`, `delete(share, path)`. SMB2/3 only (no SMBv1), signing required
  where the server offers it.

Every broker call: per-call timeout ≤ the tool's `timeout_s`, ≤ 20 protocol operations per tool call,
one connection per call (no persistent sessions in v1), bytes capped as above, all results
secret-redacted (TF5 redactor) before they reach the runner. Libraries: stdlib `imaplib`/`smtplib`,
`paramiko` and `smbprotocol`, **exact pins** in `forge/requirements.txt` and the root dev group.

Tests the cloud writes use `FakeCtx` fakes for each client (canned responses, call recording). No
network in build tests, as before.

**Permissions:** a tool with any `write` endpoint is badged **write** on the card. It deploys with `ask`
like every tool; relaxing it to `always` on the page needs a second confirm that names the write
endpoints.

### Feasibility check (pipeline step 0.5)

States gain `assessing` and `assessed` before `approved`, and `handoff` (terminal for the hub-builtin
option). On `POST /proposals` forge queues one **assess** job (same worker queue, ahead of builds; ≤ 90 s;
cap `assessments_per_day`, default 10; cost logged like a build step, but not counted as a build).

The assess call gets a **capability sheet** generated from code (the toolkit API above, the address
rules, caps, the lint allowlist, and the limits: tools run only when called, no background watchers or
schedules; the hub has timers that can call a tool later; no access to the owner's PC; ≤ 20 s per call),
the need + examples + persona + existing tool names. Never chat history. Structured reply (schema
validated, every string size-capped):

```json
{"verdict": "feasible" | "feasible_with_changes" | "not_feasible",
 "summary": "≤ 300 chars",
 "options": [{"id": "a", "kind": "forge_tool" | "hub_builtin" | "manual",
              "title": "≤ 80", "summary": "≤ 400",
              "endpoints": [...], "settings": [...], "secrets": [...],
              "owner_setup": "≤ 300 (things the owner must do, e.g. expose Bridge on the LAN)",
              "risk": "read" | "write", "est_cost_usd": 0.0}],
 "questions": ["≤ 3 × ≤ 200 chars"]}
```

≤ 3 options. A `forge_tool` option must respect the capability sheet (forge re-validates its endpoints
with the manifest rules; an invalid option is dropped with a log line). Assess failure → `assess_failed`
with the error; the owner may `POST /proposals/{id}/assess` to retry (counts against the daily cap).

**Approve** becomes `POST /proposals/{id}/approve {option: "a", need?: edited}` and is refused (409)
unless the proposal is `assessed`. Approving a `forge_tool` option starts the build with the option as
**binding input** to the plan step (the plan may not add endpoints, settings or secrets beyond the option;
forge checks). Approving a `hub_builtin` or `manual` option sets `handoff` (no build, no cost) and keeps
the assessment as the developer brief (`GET /proposals/{id}` shows it).

A build that fails sets its proposal's state to `failed` too (today it stays `approved`), with the
reason on both.

New/changed forge routes: `POST /proposals/{id}/assess`, `approve {option}`, `PUT /builds/{id}/settings`
and `PUT /tools/{name}` `{settings?}` (same shape as secrets, values visible), `GET /builds/{id}/files`
also returns `endpoints` + pinned `ssh_host_keys`, `GET /status` gains `assessments_today`, caps gain
`assessments_per_day`.

### Hub side (TF10)

- `propose_tool` result line becomes: `"Proposal sent. Forge is checking whether it can be built; the
  owner will see options on the hub page's Forge tab."`
- The poller publishes `forge_update` on `assessed`/`assess_failed`/`handoff`/`failed` too. When a
  proposal Riko made reaches `assessed`, the hub queues **one** short system note for that persona's next
  person-originated turn (not a new turn by itself): `"Forge checked your proposal '<title>':
  <summary>. Options are on the Forge tab."` (≤ 300 chars, never more than one per proposal, never on
  timer turns). Riko may then explain the options in chat; she still can't approve.
- Page: proposal cards show `assessing…`, then verdict, summary, options (radio list with kind badge,
  endpoints with proto/host/port/access, settings, secrets, owner_setup, risk, est. cost) and questions.
  Approve needs a selected option; `hub_builtin`/`manual` options approve as "Hand off to developer".
  Retry-assessment button on `assess_failed`. Failed builds show `failed: <reason>` on the proposal and
  build cards. Review card and live rows gain settings fields (visible values) and endpoint list, SSH host
  key fingerprints, the **write** badge, `tls: insecure-lan` in red, and the second confirm when relaxing
  a write tool to `always`. Caps editor gains `assessments_per_day`.
- `/api/forge/*` proxies: the new routes, same rules as TF2.

### Round TF9 (forge, owner of `forge/**`, `tests/test_forge_*.py`)

Endpoints + settings (manifest v2, migration), address rules, the four brokered clients + FakeCtx fakes,
toolkit facades, the assess step + states + routes, the binding option on plan, failed-proposal state,
capability sheet generator, and the planning/review prompts updated for endpoints. Tests: unit tests
per broker against **real in-process servers** where practical (an `aiosmtpd`-style or stdlib-socket fake
IMAP/SMTP server on 127.0.0.1 with `RIKO_FORGE_ALLOW_FAKE=1`, paramiko's own server class for SSH), address
rule table (every refused class), and a container check that runs real `greenmail` (IMAP+SMTP),
`linuxserver/openssh-server` and a Samba container on the scratch compose network.

### Round TF10 (hub, owner of `hub/**`, `tests/test_hub_forge*.py`, `scripts/fake_forge.py`, `docs/API.md`)

Everything in "Hub side (TF10)" against `scripts/fake_forge.py` updated to this contract; then the
real cross-system probe (`--integration`) extended with assess → approve(option) → settings → deploy.

## Status

- [x] TF1 forge service (+ TF3a/TF4/TF5 hardening: lint wall, stdin jobs, serialized runner, closed ctx facade, secret redaction)
- [x] TF2 hub side (+ TF3b: owner secrets on the page, real cross-system probe 23/23)
- [x] deployed 2026-12-08: forge on :8006, hub reconnected (`forge` MCP server ready); prewarm prompt 4120 → 4139 tok (+19 = the one stable line), tools array unchanged (11)
- [x] owner setup: claude-code backend, model opus; first proposal p000001 (Proton mail watcher) failed at planning: HTTPS-only egress
- [x] TF9 forge: standard protocols (IMAP/SMTP/SSH/SMB) + feasibility check (container check 29/29 vs greenmail/openssh/samba)
- [x] TF10 hub: assessment options on the page, settings, write badges
- [x] TF11 seam: fake_forge == real forge contract test; real probe 37/37; deployed 2026-12-08 (p000001 migrated to failed)

### TF1 notes

- **Pre-deploy secrets route added**: the route table only exposes
  `PUT /tools/{name}`, which 404s before the first deploy, but deploy gates on
  the manifest secrets being set. TF1 adds owner-only
  `PUT /builds/{bid}/secrets {NAME: value|null}` (names validated against the
  build's manifest; values write-only). TF2's review-card secret fields should
  call this route pre-deploy and `PUT /tools/{name}` after.
- **`getattr` is banned wholesale by the lint** (contract bans the dynamic
  form). AST-detecting literal-constant attribute names is brittle and honest
  tools never need it; the ban is documented in the lint module and tested.
- **Claude fixture is contract-built**: no `CLAUDE_CODE_OAUTH_TOKEN` existed on
  the dev host, so the `claude -p --output-format json --json-schema …` json
  envelope fixture was assembled from the CLI's documented fields (v2.1.x) and
  the argv is pinned by tests. The reviewer re-probes with the real CLI
  (owner's subscription) — TF1 never ran it.
- **mcp SDK 2.3.0**: snake_case model fields (`input_schema`,
  `annotations.read_only_hint`), `MCPError`, client import path
  `mcp.client.streamable_http.streamable_http_client`. `GET /mcp` replies 405
  (stateless mode) — expected per spec, clients tolerate it.
- **Egress loopback**: IP literals and hosts resolving to loopback/private/
  link-local are refused; tests enable them only via `RIKO_FORGE_ALLOW_FAKE=1`
  (same switch as the fake backends and runner `skip_lint`). Note TEST-NET
  addresses (203.0.113.x) count as private in modern `ipaddress`; the tests
  use a genuinely public fake IP.
- **Local model rule implemented as in MODEL_AUTO.md**: `auto` picks the first
  resident chat-capable entry of `/v1/models`, sticks to it across a build,
  never loads a parked model (waiting 60 s steps is the pipeline's job),
  explicit model names bypass discovery.
- Contract concerns: none blocking. One wording gap (pre-deploy secrets route,
  above). `docs/API.md`/hub surfaces untouched (TF2 territory).

### TF2 notes

- `scripts/fake_forge.py` is **contract-built**: it implements the "Forge API"
  table exactly (auth, status/config/proposals/builds/tools routes, `/mcp`
  as a real streamable-HTTP MCP server with `readOnlyHint = risk=="read"`).
  Only its `/__test/*` hooks are outside the contract. The real forge (TF1)
  may replace it without touching the hub.
- The hub masks the config's two secret slots (`openai.key`,
  `claude_code.token`) as `{set: bool}` on every read, and deliberately does
  NOT run the generic mask over `GET /tools` rows: `api_key` is a legal
  *input-schema property name* and the generic mask would corrupt schemas.
- `find_tools` hook (narrow, `hub/tools/registry.py`): the no-match hint and
  the `propose_tool` offer also fire when candidates exist but none fits
  (zero lexical overlap AND, with an embedder ready, every cosine below the
  CB1 floor). The floor check is only consulted when the turn may propose
  (forge configured, person source, not a fired timer); plain CB1 behaviour
  is untouched otherwise. A no-fit result keeps the near-miss signatures
  visible and offers them *plus* `propose_tool` (append-only).
- The one stable line lives in the **system prompt**, not the tools array,
  so the pinned always-set tool-char bound in `tests/test_hub_tool_budget.py`
  (5100) needed **no change**: measured always-set is 3614 chars byte-identical
  with the forge off, 0 live tools, and 20 max-size live tools. The stable
  prefix grows by exactly the one line: 1352 -> 1431 chars (+79 incl. the
  join; line is 77 chars, limit 120).
- Poll loop is a daemon thread (`ForgePoller.run_forever`), 60 s default,
  `forge_poller_defaults {"interval_s": …}` for tests; hub-side
  deploy/retire/permission routes call `poller.wake()`. `forge_update`
  events fire only on a real proposal/build state change; the MCP reconnect
  only on `tools_version` change.
- Per-tool permission is stored as an explicit entry in the tools settings
  map (`tools.permissions["mcp_forge__<name>"]`), which the standard
  `permission_for` priority already puts above the server's
  `default_permission: "ask"` and above the `readOnlyHint` rule.
- Route discipline: ids are validated `^[A-Za-z0-9_-]{1,64}$` before any
  upstream call (encoded-slash ids fall into a catch-all that answers 400 —
  the fake's request log proves nothing left the hub); no redirects followed;
  response size and content-type capped; bodies never logged; no forge secret
  ever reaches the hub DB (asserted by scanning the hub data dir).
- The approval chain has **no chat tool**: approve/reject/deploy/cancel/retire
  exist only as `/api/forge/*` routes behind the owner page.

### TF3a notes

Reviewer round TF3a (2026-12-08): lint gaps closed + cross-tool secret leak
paths closed. Every rule below is refused and lives in the hostile table
(49 -> 79 entries: 58 lint, 17 runtime incl. `rt_getframe`,
`rt_import_pathlib`, `rt_sendto`, `rt_self_environ`, 1 runtime-positive,
3 lint-ok controls).

**Lint (`forge/app/lint.py`)** — all refused now:
- frame/code/traceback attributes (`gi_frame`, `f_globals`, `co_code`,
  `tb_next`, …) and ANY attribute starting with `_` — this covers
  `ctx._secrets`, `ctx.http._token` and every dunder. Single carve-out:
  `super().__init__(...)`.
- `.format` / `.format_map` / builtin `format()` entirely (format specs
  reach dunders: `'{0.__class__.__mro__}'.format(x)`); f-strings stay
  allowed (the AST already checks them). `string.Formatter` /
  `string.Template` too.
- `operator.attrgetter` / `operator.methodcaller`, incl. from-import form.
- Forbidden builtins are refused as bare NAME loads, not only as calls
  (aliasing: `f = vars; f()`): exec eval compile open globals locals vars
  getattr setattr delattr type help input breakpoint memoryview dir format
  exit quit copyright credits license. Kept: print (safe, see stdout
  protocol below), hasattr with a literal non-private name, super,
  classmethod/staticmethod, id, object.
- `match` class patterns with `_`-prefixed keyword attrs
  (`case object(__class__=c)`).
- Toolkit surface: a tool may import only public names from
  `forge.toolkit`; `forge.toolkit.testing` only for `test_tool.py`, via
  `lint_source(code, kind="test")` (forwarded by `POST /lint {kind}`;
  test-kind also permits `import tool` and needs no `run()`).
- Escape hatches: `uuid.getnode` (MAC leak), `dataclasses.make_dataclass`,
  `typing.get_type_hints`, `namedtuple(..., module=)`, enum functional API
  with `module=`/3rd positional. `zoneinfo` stays allowlisted (the runner
  filesystem holds nothing secret: read-only root, tmpfs /tmp, requests
  never touch disk).

**Runtime (`forge/runner/driver.py`, `daemon.py`)**:
- The request travels daemon -> driver over STDIN; the /tmp job file is
  gone (it held the call's secrets and proxy token world-readable-ish to
  the shared uid).
- Secrets live only in the `Ctx` (memory) — no `FORGE_SECRET_*` env vars,
  so `/proc/<pid>/environ` carries nothing.
- The driver calls `prctl(PR_SET_DUMPABLE, 0)` via ctypes BEFORE the audit
  hook goes up (failure is logged, never fatal); the standalone daemon does
  the same (it holds queued requests in memory). A non-dumpable process's
  `/proc/<pid>/{environ,mem,fd}` is unreadable to same-uid peers.
- Stdout protocol: the driver dups the real stdout to a private fd and
  points fd 1 at /dev/null; the result is emitted on the private fd, so a
  tool's print or forged result line cannot reach the daemon. This is why
  `print` stayed lint-allowed.
- Audit additions: `os.open` flags (audit args are `(path, None, flags)` —
  the old mode-string check missed it; O_WRONLY|O_RDWR|O_CREAT|O_APPEND|
  O_TRUNC refused), os.remove/rename/mkdir/rmdir/chmod/link/symlink/
  truncate/kill, `socket.bind`, `socket.sendto`/`sendmsg` to anything but
  the proxy (UDP hole), `sys._getframe`, `code.__new__`,
  `function.__new__`, and an **import wall**: a module not already loaded
  by driver/toolkit imports only if it is on the contract allowlist, a
  `_`-prefixed CPython internal, or in a measured set of support modules
  the allowlist pulls in lazily (numbers, copy, threading, platform,
  sysconfig, importlib, ast/dis/opcode/inspect/linecache/token/tokenize).
  Imports are now a second wall behind the lint.
- Sandbox jobs run strictly one at a time (a slot lock shared by tool
  calls AND build pytest runs); the queue waits at most the call's own
  timeout, then answers `503 {"busy": true}`. `RunnerClient` surfaces the
  JSON error body, so an MCP call gets "runner busy" cleanly.

Reviewer open questions, decided: print allowed (stdout protocol), zoneinfo
kept, hasattr literal-only allowed, `object`/`id`/`super`/`classmethod`/
`staticmethod` allowed, namedtuple/enum refused only in their `module=`
(identity-faking) form, `sys.setrecursionlimit` allowed (CPU/AS rlimits are
the real bounds), further `sys.addaudithook` allowed (hooks are additive —
a tool cannot remove ours), no `object.__getattr__`-style events (too
broad; the attribute wall is the lint plus the frame refusal).

Cross-tool leak proof (new tests, run in-process AND in the real runner
container): a hostile skip_lint tool greps /tmp and
/proc/*/{environ,cmdline,fd} for another call's secret (with a sanity file
proving the probe is not blind) — zero hits; the driver cannot even read
its OWN /proc/self/environ (`rt_self_environ`).

### TF3b notes (hub side, round 3): owner secrets + real cross-system probe

Owner secrets (finding TF3b-1):
- New hub route `PUT /api/forge/builds/{bid}/secrets` proxies to the real
  forge's FLAT `PUT /builds/{bid}/secrets` body `{NAME: "value" | null}`;
  the page sends `{"secrets": {...}}` and the hub unwraps it. Plaintext
  values are forwarded untouched (the masking belt applies to RESPONSES
  only, never to owner-sent request bodies), the body is never logged, and
  nothing secret is stored hub-side; the hub re-masks the answer to
  `{ok, secrets: {NAME: {set}}}` before the page sees it.
- `PUT /api/forge/tools/{name}` now forwards plaintext
  `{enabled?, secrets: {NAME: value|null}}` for live tools (blank field =
  unchanged in the page UI; the Clear button sends `null`). Unknown secret
  names are validated forge-side per that tool's manifest; forge's 400
  passes through.
- The deploy route passes forge's secrets gate through as HTTP 409 with
  the `missing: [NAME…]` list from the forge error body (`ForgeError` now
  carries the parsed payload); the Forge tab shows the missing names and
  points at the write-only password fields (review card before deploy,
  live tool rows after).
- Status-code rule (TF3b): forge statuses a human drove (400/404/409/422/
  429) pass through with the forge message; only not-configured /
  unreachable / transport errors become 503/502.

Real-vs-fake contract alignment (fixed `scripts/fake_forge.py` to match
the REAL forge; the hub accepts BOTH shapes where the fake ever differed):
- proposals: real wraps `{"proposals":[…]}` with the text NESTED under
  `body` and NO `build_state`; hub flattens rows + enriches approved rows
  with their build's state. States `proposed|approved|live|rejected`.
- `POST /proposals` body field is `existing_tool_names` (not `tools`).
- tools: real wraps `{"tools":[…]}` with the manifest NESTED per row and
  `secrets: {NAME:{set}}`; hub flattens rows. Deploy 409 body
  `{error:"secrets not set: …", missing:[…]}`.
- build secrets body is FLAT (no `{"secrets":…}` wrapper) and only accepts
  names the build's manifest declares.
- `/tools/{name}` PUT answer `{ok, enabled}`; enabled reflects
  `tool_disabled` state. 429 wording counts `open proposals`.

Real-stack probe (finding TF3b-2), `scripts/forge_cross_system_probe.py
--integration` (also `tests/test_hub_forge_integration.py`, skipped unless
`RIKO_FORGE_INTEGRATION=1`): starts the REAL runner daemon (plain
subprocess sandbox — docker not needed), the REAL forge-api and the REAL
hub (`python -m hub.server`; `uvicorn hub.server:app` does NOT work) on
scratch ports 18xxx, with a stdlib scripted OpenAI-compatible stub behind
the REAL OpenAIBackend/LocalLLM clients and the hub brain; everything is
driven through hub routes only. Findings from the first real run:
- forge-runner local run: the driver's audit hook refuses `.pyc` writes,
  so the FIRST `/call` on a fresh checkout dies as
  `runner: RuntimeError` ("file writing is forbidden" while importing
  `forge.toolkit`). The probe pre-compiles `forge/toolkit` bytecode with
  the venv interpreter as a workaround; the clean forge-side fix is
  `sys.dont_write_bytecode = True` in the driver (or `-B` on the daemon's
  driver argv) — forge/** territory, not fixed here.
- the hub's webchat second listener defaults to :8005 — always set
  `RIKO_CHAT_PORT` on a scratch port when running the hub headless.
- `find_tools` ranks the tools the gate GATED OUT this turn: a turn whose
  text already carries the manifest keywords has the forge pack offered,
  so find_tools legitimately answers `found:false` there. Discovery turns
  must phrase the need WITHOUT the keywords and put them in the query.
- hub tool log route is `/api/tools/log` → `{"entries":[…]}`.
- takeover path: when local implement fails lint twice the CLOUD writes
  tool.py itself (reply field `tool_py`) — stubs must answer that schema.
- tool ctx secret API is `ctx.secret(NAME)` (raises when unset), not a
  dict — frozen tests built with `FakeCtx(secrets={…})` must use it too.

### TF4 notes

Reviewer round TF4 (2026-12-08): module-attribute-chain escapes, forge import
forms, a closed ctx surface, and the first-call `.pyc` death. Hostile table
104 entries (76 lint, 18 runtime, 1 runtime-positive, 9 lint-ok controls);
`tests/test_forge_*`: 303 passed.

**Lint (`forge/app/lint.py`)** — all refused now:
- **Module-attribute wall.** At lint import time the contract's allowlisted
  modules, their public submodules (via `pkgutil`, sorted) and the forge
  toolkit are imported once; every public attribute whose value is a MODULE
  object contributes its name to a deny set (`re`, `enum`, `decoder`,
  `scanner`, `urllib`, `copy`, …), merged with a fixed list
  (sys os modules builtins importlib subprocess socket ctypes io types
  inspect gc codecs warnings + the escape helpers file_digest, ForwardRef,
  evaluate_forward_ref; get_type_hints already banned). ANY Attribute node
  whose attr is in `DENY_ATTRS` is refused regardless of the base object, so
  `datetime.sys`, `collections.sys`, `string.re`, `urllib.parse.sys`,
  `json.decoder.sys`, `json.scanner.re.sys`, `re.enum.sys.modules`,
  `html.parser.re.sys`, `typing.sys.modules['os'].environ` and the aliasing
  form (`x = datetime; x.sys`) all die. One carve-out: the chain spells an
  allowlisted module path the walk imported (`urllib.parse`,
  `collections.abc`, `html.parser`, `json.decoder` as intermediates) — the
  walk cannot continue from there into denied names (`json.decoder.sys`
  refused). Documented exceptions (module-valued but kept, see
  `_DENY_EXCEPTIONS`): `json` (`resp.json()` is toolkit API), `parse`
  (honest urllib.parse/html.parser tails), `copy` (`dict.copy()`); walking
  INTO them re-hits the wall at sys/re/types, so they are convenience, not
  holes. Final deny-set size on the 3.12 runner image: **45** names
  (17 always + dynamic, minus the 3 exceptions); pinned by
  `TestTF4ModuleAttrWall` (membership + determinism + exceptions).
- **forge imports:** `import forge`, `import forge.toolkit`,
  `import forge.toolkit.testing`, `from forge import app` — every
  module-object-binding form is refused (the message names the allowed
  form). kind="tool": only `from forge.toolkit import <public names>` (and
  `testing` as a name is refused); kind="test": only
  `from forge.toolkit.testing import …`, `import tool`,
  `from tool import run` — no `from forge.toolkit import` at all.
- Escape helpers refused as attributes AND from-import names:
  `hashlib.file_digest` (takes a file object — an `open()` alias),
  `typing.ForwardRef` / `evaluate_forward_ref` (lazy string eval).
  Kept allowed by design (lint-ok table): print refs, nested f-string
  format specs (`f'{a:{x}}'`), `json.loads(..., object_hook=print)`,
  `functools.partial`, `itertools.starmap`, `dataclasses.dataclass` +
  `asdict`, `statistics.mean`, `base64`+`hashlib` hashing,
  `HTMLParser().rawdata`, `.json()` on toolkit responses.
- The plan prompt (`PLAN_SYSTEM`) gained the same rules so the cloud stops
  writing refused code.

**Toolkit (`forge/toolkit/__init__.py`)** — closed surface: `Ctx` and the
`ctx.http` facade are `__slots__` objects exposing ONLY the documented
members (`http`, `logs`, `secret`, `log` / `get`, `post`); secrets, the proxy
URL/token and the timeout live in closures. `ctx.secrets`, `ctx.http.token`,
`ctx.http.session`, `ctx.opener`, `ctx.headers`, … raise AttributeError, and
attribute injection (`ctx.x = 1`) is refused (`__slots__`). Proven in-process
and in the real sandbox (`rt_ctx_surface` with skip_lint). `FakeCtx`
(test-only) unchanged.

**Runtime (`forge/runner/driver.py`, `Dockerfile.runner`)**:
- TF3b finding fixed: the driver sets `sys.dont_write_bytecode = True` as the
  first thing in `main()` (before the audit hook and the toolkit import), and
  `Dockerfile.runner` precompiles `/app/forge` at build time, so the FIRST
  `/call` on a tree without bytecode succeeds (new test copies the forge
  tree with no `__pycache__`, points `APP_ROOT` at it, one call — green, and
  the tree stays bytecode-free). Note: the death did not reproduce on this
  dev host's 3.12/3.14 (the toolkit import happens before the hook, so the
  pyc write predates it — likely an interpreter/version quirk in the TF3b
  run); the fix removes the whole failure class and the test pins the
  contract.
- The lint's import-time walk now pulls ~100 stdlib modules into the driver
  before the hook; since `import X` for an already-imported X fires NO audit
  event, the driver snapshots `boot_modules` BEFORE importing
  `forge.app.lint` and then drops everything the lint pulled from
  `sys.modules` (except `forge.*`) — the import wall stays exactly
  boot ∪ allowlist ∪ `_EXTRA_SUPPORT` (rt_import_pathlib still refuses
  `import pathlib` at runtime). `_import_ok` no longer trusts a bare
  `sys.modules` hit.
- `_EXTRA_SUPPORT` gained `encodings`/`encodings.idna`/`stringprep`: the
  first non-ASCII hostname lazily imports them INSIDE the toolkit after the
  hook (measured; TF3a would have refused them too — latent honest-tool bug,
  fixed here).

**Container check (TF4 re-run)** — scratch project on host port 18006,
fake-backend switches on: build (runner image now carries `__pycache__`
from the new `compileall` step — verified inside the container), API
`/health` OK, runner `NET-BLOCKED` on the internal net, scripted
propose→approve→build(awaiting_owner)→deploy→MCP `tools/call` executed in
forge-runner: **ALL PASS**, `down -v` clean. `--integration` probe (real
hub+forge+daemon on scratch ports): **ALL PASS**. Pitfall: a fresh
worktree has no `forge/.env` (compose `env_file` is `required: false`) —
without `RIKO_FORGE_KEY` the API restart-loops and every authed route
answers `unauthorized`; `cp forge/.env.example forge/.env` and fill one
key, and make sure the check script READS that key from `forge/.env`
instead of exporting a different one.

### TF5 notes

Reviewer round TF5 (2026-12-08): secret VALUES cannot ride out in emitted
text. TF3a made secrets unreadable from shared surfaces (stdin pipe, memory
only, non-dumpable); a tool can still *push* one out — `return
ctx.secret('K')` (result), `raise ValueError(ctx.secret('K'))` (error text)
or `ctx.log(ctx.secret('K'))` (logs) — and all three travel to forge-api,
then the hub/LLM and the build logs.

**Driver (`forge/runner/driver.py`)** — every emitted payload is scrubbed
before it leaves the sandbox:

- Each secret VALUE (per its own NAME) and its encodings are replaced by the
  literal marker `[secret NAME]` in the result text, the error text and
  every log line. Variants covered (`_secret_variants`): the literal,
  standard base64, urlsafe base64, `urllib.parse.quote(value, safe='')` and
  `quote_plus(value)` — plus lowercase percent-hex spellings, since some
  encoders emit `%2f` where CPython emits `%2F`. These are exactly the
  encodings a tool can build from the lint-allowlisted modules.
- Longest variant is replaced first, so an overlapping shorter variant
  cannot survive inside an already-replaced longer one.
- **Documented trade-off:** values shorter than `MIN_REDACT_LEN = 4` are
  NOT redacted — a ≤3-char "secret" is statistically ordinary text and
  scrubbing it would shred honest output (`abc` in every sentence). The
  test pins both sides (3-char untouched, 4-char redacted).
- **Redaction runs BEFORE truncation, always.** `max_output_chars` is now
  applied inside `_emit` on the already-scrubbed text (test: secret
  straddling the cap → the cut lands mid-*marker*, never mid-secret). Same
  ordering for the error's 400-char `ERROR_CAP` (moved inline caps in
  `main()` out of the emit path).
- The payload carries `redacted: true` only when at least one replacement
  actually happened (untouched payloads are byte-identical to TF4 minus the
  new flag — nothing else gained a key).
- `base64`/`urllib.parse` are imported at driver top (pre-hook, hence boot
  modules); both were already lint-allowlisted, so the import wall did not
  grow.
- Residual, documented: `ctx.log` caps each line at 500 chars *inside the
  toolkit* before the driver can see it, so a secret straddling THAT cap can
  still leave a ≤500-char prefix. The driver cannot fix what it never
  receives; the driver-side caps are all redact-then-cut.

**Build pytest output (`forge/runner/daemon.py` `/tests`)** — builds carry
no secrets today, but the path is kept generic: `run_pytest` accepts an
optional `secrets` map (forwarded by the handler) and scrubs it from the
FULL captured output before the `OUT_CAP` tail slice, using the same
`make_secret_redactor` as the driver, marking the result `redacted: true`.
The pipeline does not pass secrets to `/tests`, so real builds are
unchanged.

**Contract updates** (tests in `tests/test_forge_runtime.py`, through the
real daemon + `python -I -S` driver subprocess): a call that returns/logs/
raises its secret now comes back as `[secret NAME]` — `ctx.secret()` is a
USE surface (send it where the tool needs it), not a READ surface; the tool
may confirm presence, not exfiltrate value through its own output. Tests:
error/log/result paths each redacted; b64 + urlsafe-b64 + quote + quote_plus
variants; short secret documented-untouched; non-secret text byte-identical
with no flag; truncation-after-redaction for both `max_output_chars` and the
error cap; `/tests` output redacted when secrets are passed and untouched
when not. `tests/test_forge_*`: 312 passed.

### TF7 notes

Reviewer round TF7 (2026-12-08): the TF4 module-attribute wall was
interpreter-dependent. TF4 computed its deny set by walking the allowlisted
modules on the CURRENT interpreter at import time, so the wall silently moved
between Python versions. Two drifts, both found on our supported pair:

- 3.14 exposes `collections.abc` (and `string.templatelib`) as a module-valued
  attribute but `pkgutil.iter_modules` no longer lists `collections.abc` as a
  submodule — so `.abc` landed in the deny set while the honest chain
  `collections.abc.Sequence` lost its pass. Forge's Docker images run 3.12
  (walk finds the path → pass works), the dev venv runs 3.14 → two tests fail
  deterministically on 3.14 only.
- each version also exposes different one-off module attrs (`time`,
  `annotationlib`, `templatelib` on 3.14; `contextlib`, `platform`,
  `stdlib_re` on 3.12), so the same tool body could lint OK on one image and
  be refused on the other.

**Fix 1 — committed static tables (`forge/app/lint.py`).** The walk result is
now two sorted tuples in the source: `_STATIC_MODULE_ATTRS` (39 names — every
module-valued attribute the walk finds on ANY supported interpreter) and
`_STATIC_MODULE_PATHS` (35 paths — every module path the walks reach on ANY
supported interpreter); `DENY_ATTRS = _ALWAYS_DENY | _STATIC_MODULE_ATTRS −
_DENY_EXCEPTIONS` derives only from committed constants, so the lint verdict
is identical on 3.12, 3.14 and the Docker images. The generator
(`forge/app/gen_deny_attrs.py`, stdlib-only, never imported) unions its fresh
walk into the committed tables, so `python -m forge.app.gen_deny_attrs
--write` on each supported interpreter grows the tables to the union; the
result is idempotent across reruns and interpreters. `tests/test_forge_lint.py
::TestTF7StaticTables::test_current_interpreter_stays_inside_tables` asserts
the walk on the RUNNING interpreter is a subset of the tables (module-valued
attrs minus the documented `_DENY_EXCEPTIONS`, walked paths minus nothing) —
a future Python that adds a module-valued attribute or a new walkable
submodule fails there loudly instead of changing lint behaviour silently; the
fix is to regenerate and commit the merge. Names only one interpreter exposed
are pinned into the union by test (`abc`, `annotationlib`, `templatelib`,
`time`, `contextlib`, `platform`, `stdlib_re` are now denied on BOTH).

**Fix 2 — exact, import-rooted module paths.** The TF4 pass matched the raw
dotted spelling against the walked paths. TF7 makes it provable instead: the
checker records every import binding (`import a.b` → name `a` refers to module
`a`; `import a.b as c` → `c` refers to `a.b`; `from a.b import c [as d]` →
the bound name refers to `a.b.c`), and a denied attr passes only when the
chain, with its root REPLACED by that bound module path, spells EXACTLY one
`_STATIC_MODULE_PATHS` entry. Consequences (both tested):

- `import collections.abc` + `collections.abc.Sequence` → OK on every
  interpreter (the chain rebases to the committed path).
- `x = collections; x.abc` stays REFUSED (documented): an assignment does not
  pin what `x` refers to — it can be rebound later — while an import binding
  cannot be; a local named `collections` never passes either.
- the chain must stop AT the module: `json.decoder.sys` rebases to
  `json.decoder.sys`, which is not a module path → refused, so the pass
  cannot continue past the wall (unchanged from TF4).

TF4's documented `_DENY_EXCEPTIONS` (`json`, `parse`, `copy`) keep exactly
their old behaviour — they are subtracted from the deny set itself, so they
stay allowed regardless of the chain rules. No allowlist, builtin or hostile
table entry changed: every hostile body is still refused and every lint-ok
body accepted on both interpreters. `tests/test_forge_*`: 317 passed on
CPython 3.12.0 and on 3.14.10.

**TF8 — reviewer round (2026-12-08): the wall refused honest code.**
Reproduced finding: `time.time()`, `datetime.time(1, 2)` and
`datetime.datetime.now().time()` all failed with "attribute .time is
forbidden (module-attribute wall)" — the TF4/TF7 table denied every name that
is module-valued ANYWHERE, including names that point AT modules on the
import allowlist. The same false-positive class hit every such entry
(`collections`, `enum`, `functools`, `itertools`, `math`, `operator`, `re`,
`time`, and more), yet reaching an allowlisted module through an attribute
exposes nothing the tool could not `import` directly, and the next hop is
still walled.

- **Rule (TF8).** A module-valued attribute NAME is denied only if it can
  point at a module the contract could NOT import (`lint._target_importable`:
  target root on the allowlist, submodules included, or exactly
  `urllib.parse`). `_walk_module_attrs` now collects `{name: every target
  __name__}` and filters through `lint.denyable_attr_names`; pruning is
  conservative — ONE non-importable target sighting on any supported
  interpreter denies the name everywhere. So `bltns` (→ builtins) and `abc`
  (→ bare `abc` on `dataclasses`, even though `collections.abc` is
  importable) stay denied; `re`, `time`, `enum`, `math`, `functools`,
  `itertools`, `operator`, `collections`, `decoder`/`encoder`/`scanner`
  (→ `json.*`), `parser` (→ `html.parser`), `entities` (→ `html.entities`),
  `templatelib` (→ `string.templatelib`), `tool` (→ `json.tool`),
  `stdlib_re` (→ `re`) are pruned. `_DENY_EXCEPTIONS` (json/parse/copy) and
  the TF4 extras (`file_digest`, `ForwardRef`, `evaluate_forward_ref`) are
  untouched; `_ALWAYS_DENY` is untouched. Static attr table: 39 → 22 names;
  `DENY_ATTRS`: 48 → 32. `_STATIC_MODULE_PATHS` (35) unchanged, so the TF7
  chain pass is identical.
- **Escape stays closed.** The rule only prunes names whose TARGET is
  importable, so one hop later the wall is still there: `string.re` is OK
  but `string.re.sys` refuses; `typing.sys`, `re.enum.sys.modules`,
  `json.decoder.sys`, `datetime.sys`, `decoder.JSONDecoder.sys` all still
  refuse via `_ALWAYS_DENY` + the not-a-module-path chain rule; alias
  dodges (`x = datetime; x.sys`, `d.sys`) unchanged.
- **Generator.** `gen_deny_attrs.py` merges the already-pruned walk and also
  prunes stale committed entries whose targets THIS interpreter proves
  importable (names it never walks stay), so per-version regeneration
  converges on the pruned union and is idempotent (`+0/-0/+0` verified on
  3.12.0 and 3.14.10).
- **Tests.** New `TestTF8AllowlistedModuleAttrs`: the 11 honest bodies
  (`time.time()`, `time.monotonic()`, `datetime.time(1, 2)`,
  `datetime.datetime.now().time()`, `datetime.timezone.utc`, `math.floor`,
  `functools.reduce`, `itertools.chain`, `operator.add`,
  `collections.Counter`, `re.compile`) pass, plus the `string.re` OK /
  `string.re.sys` refused pair and the four gut-chain refusals. HOSTILE:
  `ok_tf8_allowlisted_module_attrs` lint-ok probe added; `tf4_string_re`
  (`string.re.compile`) became honest under the rule and was re-pointed at
  the actual escape (`tf4_string_re_sys`: `string.re.sys.version`). Deny-set
  pins updated (`time`/`re`/`enum`/`decoder`/`scanner` now ALLOWED, `abc`,
  `urllib`, `bltns`, `testing` denied); drift pins are now
  `annotationlib` (3.14) and `contextlib`/`platform` (3.12) denied on both,
  with `time`/`templatelib`/`stdlib_re` pinned uniformly ALLOWED — their
  exposure still drifts between versions, the verdict no longer does.
  `tests/test_forge_*`: 334 passed on CPython 3.12.0 and on 3.14.10; full
  suite 4080 passed, 8 skipped.

### TF9 notes

**TF9 — standard-protocol egress (2026-12-08).** Owner decisions 6-8 are
implemented; nothing was deployed this round.

- **Manifest v2 (`spec.py`).** `hosts` is replaced by `endpoints` (max 5) +
  `settings` (max 5, plain owner values, NOT secrets). Endpoint = `{id, proto:
  https|imap|smtp|ssh|smb, host (name or IP or $SETTING), port, access:
  read|write, tls?, user/user_setting/user_secret/pass_secret/key_secret,
  allowed_recipients (smtp), commands (ssh allowlist prefixes), note}`; smtp/
  ssh are forced `access:write`. `$SETTING` refs are validated against the
  declared `settings` at plan time and substituted at call time by
  `resolve_endpoints` (missing/non-numeric setting = hard error). v1
  manifests (`hosts` list, no `endpoints`) load through a ONE-WAY migration:
  every old host becomes an `https/read/443` endpoint (`h1..hN`, host:port
  preserved); `validate_manifest` runs the migration inline and `Store`
  rewrites stored proposal/build/tool manifests once at startup, so v1 shape
  is never re-converted. A stored proposal whose build FAILED now reads as
  `failed` (the live eve DB's p000001 + b000001 flips to `failed` on first
  open — covered by `test_store_migration_approved_plus_failed_build`).
  `hosts` survives only as a DERIVED read-only view of the https endpoints.
- **Address rules (`addrrule.py`).** Always refused for every protocol,
  re-checked after DNS: loopback (v4/v6; in tests only under
  `RIKO_FORGE_ALLOW_FAKE=1`), link-local incl. the 169.254.169.254 metadata
  address, the forge's own docker networks + api/runner URLs + docker gateway
  (detected at startup or injected via `deny_ips` for tests), multicast,
  broadcast, unspecified. `https`: public-only, IP literals refused (TF1 rule,
  now via the shared checker). `imap/smtp/ssh/smb`: private/LAN space is
  allowed ONLY for the exact host+port of an owner-approved endpoint bound on
  the call token; a generic connect (no endpoint) into private space is
  refused. Every table class is exercised in
  `tests/test_forge_tf9.py::test_address_rule_table` (25 cases).
- **Brokered clients.** The runner container keeps NO network and the lint
  import allowlist did NOT grow. Tools call `ctx.imap/smtp/ssh/smb(endpoint_id)
  .<op>(...)` (`forge/toolkit/__init__.py` `CLIENT_OPS` — single source of
  truth, ops: imap `folders|search|fetch|set_seen|move`, smtp `send`, ssh
  `run|sftp_list|sftp_read|sftp_write`, smb `list|read|write|delete`; ops
  tagged read/write, write ops need `access:write` endpoints). Each op POSTs
  `{op, endpoint, args}` to `/broker/<token>` on forge-api with the SAME
  per-call token the egress proxy uses. `forge/app/brokers.py` (`BrokerHub`)
  opens the connection: re-checks the endpoint against the token binding,
  runs `AddressRules` after DNS and pins the socket to the checked IP (EHLO/
  SNI/cert still use the endpoint hostname), enforces a 20-protocol-ops +
  call-deadline budget, per-op byte caps (64 KiB result, 20 000-char smtp
  text, 1 MiB write payload), the smtp recipient allowlist (max 1 recipient per
  send), IMAP/SMTP STARTTLS-required unless the endpoint declares
  `tls:"insecure-lan"`, SSH host-key pinning (mismatch = refused), and TF5
  secret redaction on every result. Secret VALUES never enter the runner for
  brokered protocols; `paramiko`/`smbprotocol` are lazy imports inside
  forge-api only (pinned in `forge/requirements.txt`; no-network import wall
  pinned by `test_brokers_module_imports_nothing_heavy`). SSH host keys are
  pinned TOFU-style at owner-initiated deploy (`pin_ssh_host_key` →
  kv `sshkey:{tool}:{ep_id}`); a swapped key is refused until re-deploy.
  `FakeCtx` serves canned per-endpoint replies and records `broker_calls`.
- **Feasibility assessment (pre-approval).** Proposal states are now
  `proposed → assessing → assessed → approved → …` with terminal
  `assess_failed | rejected | failed | cancelled | retired | handoff`.
  `POST /proposals` auto-enqueues the assess step (own lane: a 90 s-capped
  call on the assessor backend, cap `assessments_per_day`, default 10); the
  reply is schema-checked (`ASSESS_SCHEMA`) and sanitised: verdict enum,
  summary ≤300 chars, ≤3 options (each with kind `forge_tool|hub_builtin|
  external_service|manual`, exact endpoints/settings/secrets/owner_setup/risk/
  est_cost_usd), ≤3 questions; every option endpoint is validated against the
  address rules + spec and ILLEGAL options are dropped (logged); if a reply
  carried forge_tool options but all were illegal the assessment FAILS rather
  than promising the impossible. The prompt embeds `capability_sheet()` —
  GENERATED from `CLIENT_OPS`, spec limits and `REFUSED_CLASSES` so it cannot
  drift; `test_capability_sheet_covers_every_toolkit_method` pins that every
  toolkit method + every refused address class appears in it. `POST
  /proposals/{pid}/approve` now REQUIRES `{option: <id>}` and state
  `assessed` (409 otherwise; approving a non-`forge_tool` option = `handoff`);
  the approved option is stored and the plan step must build exactly it
  (`option_binds` — divergence fails the build). `POST /proposals/{pid}/assess`
  (owner, only from `assess_failed`) re-queues. A failed build drags its
  linked proposal to `failed`. Status exposes `assessments_today`.
- **Settings on the owner surface.** `PUT /builds/{bid}/settings
  {settings:{NAME:value}}` before first deploy, `PUT /tools/{name}` accepts
  `settings`; tool list/status expose settings as plain values while secrets
  stay `{set: true|false}`; deploy refuses while any declared setting or
  secret is missing (`missing` / `missing_set` in the 409).
- **Broker wire (for the hub side).** `POST /broker/{token}` body
  `{"op":"imap.search","endpoint":"mail","args":{...}}` →
  `{"ok":true,"data":{...}}` or `{"error":"..."}` (token errors:
  `{"error":"invalid or expired broker token"}`). Ops mirror `CLIENT_OPS`
  names exactly. IMAP search args: `folder,since(YYYY-MM-DD),from_contains,
  subject_contains,limit`; fetch: `uid,folder`; ssh run: `command,timeout`;
  smb/sftp list: `share|path`, read/write: `share|path|text`.
- **Tests.** New `tests/test_forge_tf9.py`: 58 tests — the full address-rule
  table, manifest v2 + migration (incl. store-level p000001 case), option
  binding, capability-sheet coverage, the assess lane end-to-end on the
  harness (valid / invalid / oversized / illegal-endpoint replies, daily cap,
  re-assess, approve gating), and live brokers against real in-process
  servers on 127.0.0.1 (stdlib-socket fake IMAP + SMTP, a paramiko SSH
  server with host-key pin/swap checks; SMB faked at the smbclient layer —
  real cross-machine proof is the container check). Redaction is asserted on
  every protocol result.

**TF9 addendum (builder 2, finish round).** No deploy. Bugs found and
fixed since the first commit, each with a pinning test:

- **Risk vocabularies** (the known bug): the fake-backend `_plan_for`
  wrote manifest `risk: "write"` — the OPTION vocabulary. Manifest risk
  is `read|act` (spec). Now: any `access:write` endpoint → manifest
  `"act"`; the canned assess reply maps the same fact to option
  `"write"`. Pinned by `test_write_option_plan_yields_manifest_risk_act`
  (end-to-end approve→build, manifest validates) plus the existing
  vocabulary test for the canned plans.
- **Settings shape (spec v2 = plain UPPER_SNAKE names).** The API
  handlers assumed `{name, description}` dicts (`s["name"]`), which
  500'd/400'd the deploy gate and both settings routes once a manifest
  declared any setting; all four sites now use plain names and flat
  `{NAME: value}` bodies. The doc line `PUT /builds/{bid}/settings
  {settings:{NAME:value}}` describes a wrapped body — the ACTUAL
  contract (docs table aside, this is what main.py enforces) is a flat
  object; flagged, not silently changed elsewhere.
- **`option_binds` lowercased option hosts**, so a `$SETTING` ref host
  (`$SSH_HOST`, UPPER_SNAKE) never matched its manifest and EVERY
  settings-based endpoint died with "plan diverged from the approved
  option". `SETTING_REF_RE` hosts compare case-sensitively now; plain
  hostnames stay case-insensitive
  (`test_option_binds_setting_ref_host_case_sensitive`).
- **Same-name builds are upgrades.** The plan step refused any name an
  existing tool held, which made the deploy version-bump path (and the
  `version == 2` half of `test_version_bump_on_redeploy`, and ssh
  re-pin after a host-key rotation) unreachable. Only names the caller
  declares in `existing_tool_names` are refused now.
- **Container check** (`forge/checks/tf9_container_check.py`) fixes
  found by running it, not by reading it: raise caps first (default
  `builds_per_day=3` killed the 4th scripted build — quota, not flow);
  flat secret PUT bodies; the openssh image keeps host keys in
  `/config/ssh_host_keys` (NOT `/config/ssh/…`) and does NOT
  regenerate them on restart, so the swap step replaces the key with a
  fresh `ssh-keygen` ed25519 pair and retries through sshd warm-up;
  failed builds now report the stored build error; `down
  -v --remove-orphans` and the leftover assert also checks networks;
  a stray root-owned `forge/checks/tf9share` (dockerd re-created it
  once) self-heals or stops with advice. `tf9share/` is a runtime
  artifact — gitignored, not committed.
- **Tests.** `tests/test_forge_tf9.py` now collects 65 (adds the
  manifest-vs-option risk vocabulary pin — write-endpoint plan →
  `risk:"act"` end to end — the settings routes + deploy gate on a
  non-empty settings list, and `$SETTING` option-host binding; the
  earlier "58 tests" note line is stale).
- **Gate 2 transcript (all PASS, exit 0, zero leftovers):** stack up +
  caps; greenmail seed; IMAP list+read via MCP returns
  `SUBJ:tf9 hello mail|FROM:sender@example.com`; SMTP send →
  `SENT:owner@mail.local`, non-allowed recipient refused by the
  endpoint allowlist; SSH deploy blocked until `SSH_HOST` set, then
  pinned-host-key run returns uptime, off-allowlist `id` refused,
  swapped host key refused (`MISMATCH — refused (possible
  man-in-the-middle)`), re-deploy re-pins and works; SMB list+read
  returns the marker file; TF9BAD (metadata IP) and TF9SELF (forge's
  own network) both `assess_failed` with illegal endpoints; runner has
  no greenmail route, no internet route, reaches forge-api only;
  containers/volumes/networks all empty after `down -v`.
### TF10 notes

- **Routes shipped.** `POST /api/forge/proposals/{id}/assess`,
  `POST …/approve {option, need?}` (hub validates only the SHAPES —
  `option` against the id rule, `need` as string — the state rule
  "approve only when assessed" and option existence are forge-side and
  pass through as its 409/400), `PUT /api/forge/builds/{id}/settings`
  (page `{settings:{NAME:value|null}}` → flat map; values are plain and
  round-trip — a setting is a knob, not a secret) and `PUT
  /api/forge/tools/{name}` gaining `{settings?}` next to `{secrets?}`.
- **The proposal note is volatile, never prefix.** `hub/forge.py` keeps
  an in-memory per-persona FIFO (`ASSESS_NOTE_MAX = 300`,
  `ASSESS_NOTE_PENDING_MAX = 4`, at most ONE note per proposal ever —
  `_noted_pids`). The chat turn appends it to the volatile post-history
  system message and consumes it only when the turn is person-originated
  (`timer is None` and source not `timer*`); a hub restart simply drops
  pending notes (facts stay on the Forge tab).
  `tests/test_hub_forge.py::test_assessment_note_next_person_turn_only`
  pins the always-set bytes: the stable system message is BYTE-identical
  with and without a pending note, the note ride-along is the LAST system
  message, and timer turns neither see nor consume it. Note text joins
  the summary's own punctuation ("…on the LAN. Options are on the Forge
  tab.") — no double period.
- **Poller gaps TF9 exposed.** (1) A fast forge can assess between two
  polls: first sight of an ACTIONABLE state (`assessed`/`assess_failed`/
  `handoff`/`failed`) now fires an event (fresh `proposed`/`awaiting_owner`
  rows stay silent). (2) `_with_build_states` used to fetch only `approved`
  proposals, so a build that failed before the hub ever saw `approved`
  never entered the diff state and its failure event was LOST — the fetch
  now also fires the first time a `build_id` appears (budget unchanged).
- **Caps: page leads the forge.** `assessments_per_day` is on the page and
  in `FCAPS`, while TF9 (sibling) owns `forge/app/config.py` `DEFAULT_CAPS`
  and had no key in this tree yet; `tests/test_hub_forge_caps.py` lists it
  explicitly in `PAGE_ONLY_CAPS` (unknown extra page caps still fail the
  audit). When TF9 lands the key the entry moves out of `PAGE_ONLY_CAPS`
  and the test needs no change.
- **`forge` import shadowing.** Depending on collection order `hub/forge.py`
  can occupy `sys.modules["forge"]` as a MODULE and hide the `forge/`
  package; `tests/test_hub_forge_caps.py` re-imports the package when the
  top-level `forge` has no `__path__`.
- **Page.** `renderFAssessment` / `fEndpointEls` / `fSettingsRows` build DOM
  with `textContent` only (the route test audits it; empty-string
  innerHTML clears are allowed). `write` badge = any manifest endpoint with
  `access === "write"`; relaxing such a tool to `always` opens a second
  confirm; `tls: insecure-lan` renders red. Approve is disabled until an
  option radio is picked; `hub_builtin`/`manual` relabel it "Hand off to
  developer". Assessment `questions` render from the TOP level of the
  assessment (contract shape), option `endpoints` per option.
- **fake_forge.py is now the contract fake**: proposal states through
  `assessing/assessed/assess_failed/handoff/failed`, scripted 3-option
  assessment (hooks pin `assessing`/`assess_failed`), separate builds,
  deploy gate 409 with `missing` covering secrets AND settings,
  `GET /builds/{id}/files` returns `endpoints` + `ssh_host_keys`, a build
  patch to `failed` fails its proposal with the reason on both. Probe
  direct mode follows assess → approve(option) → deploy → MCP and is ALL
  PASS against it; `--integration` (assess → approve(option) → 409 gate →
  settings PUT → deploy → visible settings on the live row) needs the
  TF9 forge — real run left to the owner.

### TF11 notes

Seam round: run the REAL hub against the REAL forge (integration probe)
and make the fake forge honest. The probe found the seam; every mismatch
found, fixed, and pinned by `tests/test_forge_contract.py` (drives the
real forge app and `scripts/fake_forge.py` with the SAME requests and
fails on any route/status/top-level-shape divergence on the shared
flow — including the full route-set parity):

- **Verdict vocabulary.** The docs contract has four verdicts; the real
  forge's schema/prompt/validator only accepted three (`feasible_with_
  changes` was rejected → `assess_failed` on any LLM that obeyed the
  docs). Added to enum, prompt, and validation.
- **Assess is a QUEUE, not a synchronous assess.** Real forge: 202
  `{id, state:<pre>, assess:"queued"}`; the `assessments_per_day` cap is
  spent in the WORKER, so an over-cap retry also queues and lands back on
  `assess_failed` with the cap reason in the row's `error` (no 429 from
  the route). The fake answered 200-with-assessment + route-side 429;
  the hub's docs/tests assumed the 429. All three now agree: hub flattens
  the 202 to 200 + `{assess:"queued"}` body and says "check the Forge tab
  in a minute".
- **POST /proposals returns the PRE-worker row** (`state:"proposed"`) —
  assessment lands via the row/poller, not the POST body. The fake had
  been returning `assessed` inline; hub tests that relied on that were
  realigning to poll-the-row.
- **Deploy 409 carries TWO lists.** Real forge evaluates the secrets and
  settings gates TOGETHER: `{error, missing:[SECRETS], missing_set:
  [SETTINGS]}`. The fake merged both into `missing`; the hub docs said
  the same. The hub route now forwards both lists and words
  `error`/`detail` ("secrets not set: …; settings not set: …"); the page
  shows both through that text.
- **Approve handoff echoes the option**: `{id, state:"handoff", option}`
  (fake and docs had no `option`; probe now pins the echo).
- **GET /builds/{id}/files** grew `endpoints` (manifest v2 list) and
  `ssh_host_keys` (`{ep_id: fingerprint}` from the deploy-time TOFU pins,
  kv `sshkey:{tool}:{ep_id}`; `{}` before deploy) — the review card needs
  both.
- **Option settings shape.** The real sanitizer stores
  `settings:[{name: NAME}]`, the fake emitted plain names. Fake aligned;
  the page renders both shapes.
- **Settings value semantics.** Never-set → `""`; owner-cleared → `null`
  (stored null survives the row). Fake aligned (`{NAME: null}` PUT clears
  a value and the row shows null, which re-arms the deploy gate).
- **Fake gaps closed:** malformed ids now 400 like the real `ID_PATH`
  gates; `/health` answers exactly `{ok}`; assessed rows keep `error:
  null` instead of dropping the column.
- **Probe bug (TF10): find_tools was self-poisoning.** The note-poll
  turns said "anything new about the probe tool? N"; after deploy
  `probe`/`echo` are the pack's manifest keywords, so the gate — which
  reads the last 3 user messages — OFFERED the pack on the find_tools
  turn (nothing gated out → nothing to find). Polls are keyword-neutral
  now; the check then exercises the designed path (gated pack + QUERY
  matching). The leg also gained the same-turn-call assertion: a tool
  find_tools found must be callable in that same turn (it is).
- **Hub-side check against the fake that passed anyway** (the 6 TF10
  self-resolutions): approve body/status ✓ real forge matches; settings
  PUT body (flat `{NAME: value}`) ✓; tools/{name} PUT with
  `{settings,secrets}` ✓ implemented; note FIFO ✓ forge-side unaffected;
  caps `assessments_per_day` ✓ (both sides); page-only-caps audit ✓
  (`PAGE_ONLY_CAPS` empty since TF9 shipped the key).
- **Gate transcript:** integration probe `--integration` ALL PASS (37
  legs, exit 0) — assess → approve(option) → 409 `missing_set` gate →
  settings PUT → deploy → `/api/tools` shows the tool → MCP `tools/call`
  returns `echo: … [key]` → hub_builtin approve → `handoff` with option
  echo; `tests/test_forge_contract.py` 4 passed; forge suites (403
  tests) on uv `venv312`/`venv314` exit 0; full `uv run pytest -q`
  4157 passed / 8 skipped, exit 0; `node --test js/` 0 fail and both
  hub-page inline scripts `node --check` clean
  (`scripts/extract_page_scripts.py` pins the extraction).
