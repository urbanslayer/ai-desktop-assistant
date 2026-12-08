# riko-forge: forge-api (docs/TOOL_FORGE.md). Bearer-authed admin API + MCP
# endpoint + build pipeline + allowlisting egress proxy. Holds every secret
# in /data.
#
# The Claude Code CLI is installed at IMAGE BUILD time, pinned: it is the
# sanctioned way to drive the owner's Claude subscription headlessly
# (`claude -p` + CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`).
# Check the current version with `npm view @anthropic-ai/claude-code version`
# and bump deliberately (argv shape + JSON envelope are pinned by tests).

# ---- stage 1: node runtime + the pinned claude-code CLI --------------------
FROM node:22-bookworm-slim AS claude-build
ARG CLAUDE_CODE_VERSION=2.1.337
RUN npm install -g --no-audit --no-fund "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && claude --version

# ---- stage 2: runtime --------------------------------------------------------
FROM python:3.12-slim-bookworm

# curl for the healthcheck only
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# node + npm-installed CLIs (claude) from stage 1 — whole bin dir, the npm
# shim must keep resolving `node` (no apt nodejs dance)
COPY --from=claude-build /usr/local/bin /usr/local/bin
COPY --from=claude-build /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN claude --version

RUN python -m venv /opt/riko-forge
COPY requirements.txt /app/forge/requirements.txt
RUN /opt/riko-forge/bin/pip install --no-cache-dir -r /app/forge/requirements.txt
COPY . /app/forge

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    RIKO_FORGE_DATA=/data \
    RIKO_FORGE_PORT=8006 \
    RIKO_FORGE_EGRESS_URL=http://forge-api:8006 \
    PATH=/opt/riko-forge/bin:/usr/local/bin:/usr/bin:/bin
EXPOSE 8006
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD curl -fsS http://127.0.0.1:8006/health || exit 1
ENTRYPOINT ["/opt/riko-forge/bin/python", "-m", "forge.app"]
