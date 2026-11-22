# riko-ops — authenticated homelab MCP gateway (docs/HOMELAB.md Part A)
#
# Three pinned homelab MCP backends are installed at IMAGE BUILD time:
#   linux-mcp-server==1.8.0   (PyPI)              -> /opt/backends/linux
#   proxmox-mcp-plus==0.7.2   (PyPI)              -> /opt/backends/proxmox
#   vespo92/OPNSenseMCP       (git commit pin)    -> /opt/opnsense-mcp
# The OPNsense backend is built from source because the published npm
# opnsense-mcp-server@0.11.0 does NOT contain the OPNSENSE_READ_ONLY code its
# README advertises (verified: 0 matches in its dist/); the pinned commit does
# and really hides every SSH/CLI/write tool when the flag is set. See
# ops/README.md for the evidence.

# ---- stage 1: build the OPNsense MCP server with a real toolchain ----------
FROM node:22-bookworm-slim AS opnsense-build
ARG OPNSENSE_MCP_COMMIT=c2313b49076aa82f49f295079e5d1ee86b381e34
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN git clone https://github.com/vespo92/OPNSenseMCP.git /opt/opnsense-mcp \
    && git -C /opt/opnsense-mcp checkout "${OPNSENSE_MCP_COMMIT}"
WORKDIR /opt/opnsense-mcp
# npm 10.9 (shipped with node:22) chokes on this repo's lockfile with
# "Cannot read properties of null (reading 'edgesOut')"; npm 12 installs it
# fine (verified). npm ci is additionally flaky on this repo (observed).
RUN npm install -g npm@12 \
    && npm install --no-audit --no-fund \
    && npm run build \
    && npm prune --omit=dev \
    && node dist/index.js --version

# ---- stage 2: runtime -------------------------------------------------------
FROM python:3.12-slim-bookworm

# ssh client binary for asyncssh's known_hosts handling + curl for healthcheck
RUN apt-get update && apt-get install -y --no-install-recommends \
      openssh-client curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*
# node runtime copied from the build stage (no apt nodejs dance)
COPY --from=opnsense-build /usr/local/bin/node /usr/local/bin/node

# backend venvs (pinned) — separate from the gateway venv on purpose:
# these packages pull their own dependency trees and must not fight.
RUN python -m venv /opt/backends/linux \
    && /opt/backends/linux/bin/pip install --no-cache-dir linux-mcp-server==1.8.0
RUN python -m venv /opt/backends/proxmox \
    && /opt/backends/proxmox/bin/pip install --no-cache-dir proxmox-mcp-plus==0.7.2
COPY --from=opnsense-build /opt/opnsense-mcp /opt/opnsense-mcp

# the gateway itself
RUN python -m venv /opt/riko-ops
COPY requirements.txt /app/ops/requirements.txt
RUN /opt/riko-ops/bin/pip install --no-cache-dir -r /app/ops/requirements.txt
COPY __init__.py /app/ops/__init__.py
COPY app /app/ops/app

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    RIKO_OPS_DATA=/data \
    PATH=/opt/riko-ops/bin:/usr/local/bin:/usr/bin:/bin
EXPOSE 8004
VOLUME ["/data"]
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD curl -fsS http://127.0.0.1:8004/health || exit 1
ENTRYPOINT ["/opt/riko-ops/bin/python", "-m", "ops.app"]
