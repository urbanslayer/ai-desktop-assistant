"""riko-forge: Riko builds her own tools, with guardrails (docs/TOOL_FORGE.md).

Two containers, one compose project:
  forge-api    — FastAPI admin API + MCP endpoint + build pipeline + egress
                 proxy; holds every secret in /data.
  forge-runner — sandbox: lint + pytest during builds, every live tool call
                 in a fresh `python -I -S` subprocess; internal network only.
"""

__version__ = "1.0.0"
