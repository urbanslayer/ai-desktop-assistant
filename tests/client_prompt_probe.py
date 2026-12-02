"""Assembled-prompt probe for client-tool guidance lines (shared helper).

HA1-PREWARM (commit 05fe213) moved the client-tool enumeration and the
client-conditional guidance lines (desktop awareness, typing, app editing,
run_command) out of the STABLE `tools_prompt()` block into
`client_tools_prompt()`, which `run_chat_turn` appends to the VOLATILE
system message after the history (docs/API.md "Prompt cache layout"):
client tool names are device-scoped, so keeping them in messages[0] broke
the prefix cache between a source-less prewarm and the scoped real turn.

The prompt-line tests therefore assert against the REAL path: a hub built
with `create_app`, a desktop client registered with the given tools, one
`/api/chat` turn from that client, and the system messages the fake LLM
actually received.
"""
from __future__ import annotations

from dataclasses import dataclass

from fastapi.testclient import TestClient

from hub.server import create_app
from test_hub_brain import FakeHubLLM


@dataclass
class TurnPrompt:
    stable: str        # messages[0] — the cached prefix
    volatile: str      # every other system message (after the history)
    tool_names: list   # model-facing tool names in the request's tools array

    @property
    def system(self) -> str:
        return self.stable + "\n\n" + self.volatile


def desktop_turn_prompt(tmp_path, tool_names: list[str],
                        kind: str = "desktop",
                        text: str = "hello there") -> TurnPrompt:
    """Register one online `kind` client offering `tool_names` (bare client
    tool names, e.g. "type_text"), send one chat turn from it and return the
    assembled system prompt the LLM saw."""
    llm = FakeHubLLM()
    try:
        app = create_app(tmp_path / "hubdata",
                         llm_defaults={"base_url": llm.base_url,
                                       "model": "auto", "max_tokens": 1024},
                         tools_defaults={"enabled": True})
        with TestClient(app) as c:
            r = c.post("/api/clients/desk1/register", json={
                "name": "desk", "kind": kind,
                "tools": [{"name": n, "description": f"client tool {n}",
                           "risk": "read"} for n in tool_names]})
            assert r.status_code in (200, 201), r.text
            r = c.post("/api/chat", json={"text": text, "source": kind})
            assert r.status_code == 200, r.text
            req = llm.chat_requests[-1]
            msgs = req["messages"]
            assert msgs[0]["role"] == "system"
            stable = msgs[0]["content"]
            volatile = "\n\n".join(m["content"] for m in msgs[1:]
                                   if m.get("role") == "system")
            names = [t.get("function", {}).get("name")
                     for t in req.get("tools") or []]
            # every offered client tool reached the request (not gated out)
            for n in tool_names:
                assert f"{kind}__{n}" in names, (n, names)
            # cache-layout rule: client names never enter the stable prefix
            for n in tool_names:
                assert f"{kind}__{n}" not in stable
            return TurnPrompt(stable, volatile, names)
    finally:
        llm.stop()
