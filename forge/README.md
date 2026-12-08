# riko-forge

Riko builds her own tools, with guardrails. Full contract:
[`../docs/TOOL_FORGE.md`](../docs/TOOL_FORGE.md).

Two containers, one compose project:

| service | port | role |
|---|---|---|
| `forge-api` | 8006 (published) | admin API, `/mcp` (streamable HTTP), build pipeline, egress proxy, all secrets (in `/data`) |
| `forge-runner` | none | sandbox: lint + frozen pytest during builds, every live tool call in a fresh `python -I -S` subprocess; internal network only, read-only root, tmpfs `/tmp`, `cap_drop: ALL`, `no-new-privileges`, `pids_limit: 64`, 512 MB, non-root |

The runner has no route to the internet. Tools reach the network only through
`ctx.http`, which calls forge-api's egress proxy with a per-call token bound
to that tool's manifest host allowlist (https/443, no IP literals, no
loopback/private/link-local targets, redirects only onto allowlisted hosts,
1 MB response cap).

## Owner setup (eve)

1. `cp .env.example .env` and set `RIKO_FORGE_KEY` (long random) plus the
   radiance `RIKO_FORGE_LOCAL_LLM_URL/KEY` (copy from the hub's `.env`).
2. `docker compose up -d --build` (image pins `@anthropic-ai/claude-code`;
   bump deliberately after the argv/envelope tests).
3. On the hub page's **Forge** tab pick the cloud backend:
   * `claude-code`: run `claude setup-token` on the PC once and paste the
     `CLAUDE_CODE_OAUTH_TOKEN` into the page (write-only; stored only in the
     `/data` volume; it enters just the env of each `claude -p` subprocess);
   * `openai`: base URL + key + model (+ optional $/1M token prices — with
     prices unknown the monthly cap counts calls instead of dollars).
4. Set the caps, approve a first proposal, deploy it when the review card is
   green (deploy re-runs lint+tests and refuses while required secrets are
   unset).

## Tests / scratch runs

```bash
uv run pytest -q tests/test_forge_lint.py       # adversarial lint table
uv run pytest -q tests/test_forge_runtime.py    # lint bypassed -> runtime walls
uv run pytest -q tests/test_forge_*.py          # whole forge suite
```

The real-container check (reviewer gate) runs the compose file with a scratch
project name and a scratch host port in 18000–18999:

```bash
RIKO_FORGE_HOST_PORT=18006 RIKO_FORGE_ALLOW_FAKE=1 RIKO_FORGE_FAKE_BACKENDS=1 \
  docker compose -p forge-scratch -f forge/compose.yaml up -d --build
```

Heavy runs on the dev machine are serialised with `flock $TMPDIR/riko-heavy.lock`.

## Env

`RIKO_FORGE_KEY` (required), `RIKO_FORGE_PORT` (8006), `RIKO_FORGE_DATA`
(`/data`), `RIKO_FORGE_RUNNER_URL` (`http://forge-runner:8100`),
`RIKO_FORGE_EGRESS_URL` (`http://forge-api:8006` for the runner),
`RIKO_FORGE_LOCAL_LLM_URL/_KEY/_MODEL` (model `auto` = resident only),
test-only `RIKO_FORGE_FAKE_BACKENDS` (honoured only when
`RIKO_FORGE_ALLOW_FAKE=1` is set too).
