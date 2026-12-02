import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import {
  initialStream, reduceStream, toolChipLines, toolChipModel, toolChipNode,
} from "../../hub/webchat/js/stream_state.js";

const run = (events, s = initialStream()) => events.reduce((st, [event, data]) => reduceStream(st, { event, data }), s);

// a tiny DOM stand-in for the page's el(): block elements contribute their
// text like a browser's copy of block content does (textContent).
function fakeEl(tag, attrs = {}, ...children) {
  const node = { tag, attrs, children: children.flat() };
  node.text = () => node.children.map((c) => (typeof c === "string" ? c : c.text())).join("");
  return node;
}

// the owner's live turn (2026-12-02): five failures in a row
const LIVE = [
  ["tool", { name: "find_tools", label: "finding tools for: web search browse internet for product prices deals", status: "running" }],
  ["tool", { name: "find_tools", status: "done" }],
  ["tool", { name: "research", label: "calling research", status: "running" }],
  ["tool", { name: "research", status: "error", error: "unknown tool 'research'" }],
  ["tool", { name: "web_search", label: "calling web_search", status: "running" }],
  ["tool", { name: "web_search", status: "error", error: "unknown tool 'web_search'" }],
];

test("the SSE tool error reaches the chip state", () => {
  const s = run(LIVE);
  assert.equal(s.tools.length, 3);
  assert.equal(s.tools[0].error, undefined);
  assert.equal(s.tools[1].status, "error");
  assert.equal(s.tools[1].error, "unknown tool 'research'");
  assert.equal(s.tools[2].error, "unknown tool 'web_search'");
});

test("copied chips read one chip per line, failures with their reason", () => {
  const s = run(LIVE);
  const copied = s.tools.map((t) => toolChipNode(fakeEl, t).text()).join("");
  assert.equal(copied,
    "🔧 finding tools for: web search browse internet for product prices deals… done\n" +
    "🔧 calling research… failed\n↳ unknown tool 'research'\n" +
    "🔧 calling web_search… failed\n↳ unknown tool 'web_search'\n");
  assert.equal(copied, toolChipLines(s.tools).join("\n") + "\n");
  // no chip runs into the next one
  assert.ok(!/done🔧|failed🔧/.test(copied));
});

test("each chip is a block with its status class; the reason is a nested line", () => {
  const n = toolChipNode(fakeEl, { name: "web_search", label: "calling web_search", status: "error", error: "boom" });
  assert.equal(n.tag, "div");
  assert.equal(n.attrs.class, "chip error");
  const err = n.children.find((c) => typeof c !== "string");
  assert.equal(err.attrs.class, "chip-error");
  assert.equal(err.text(), "↳ boom\n");
  const ok = toolChipNode(fakeEl, { name: "weather", label: "checking the weather", status: "done" });
  assert.equal(ok.children.length, 1);
});

test("stored tools_used entries keep their error for the expanded details", () => {
  const m = toolChipModel({ tool: "fetch_page", label: "calling fetch_page", args: {}, error: "unknown tool 'fetch_page'" });
  assert.deepEqual(m, { label: "calling fetch_page", name: "fetch_page", status: "error", error: "unknown tool 'fetch_page'" });
  assert.deepEqual(toolChipModel({ tool: "weather", label: "w" }), { label: "w", name: "weather", status: "done" });
});

test("the page renders chips as blocks (no inline span chips left)", () => {
  const app = readFileSync(new URL("../../hub/webchat/js/app.js", import.meta.url), "utf8");
  assert.ok(!/el\("span", \{ class: "chip /.test(app), "chips must be block elements");
  assert.ok(app.includes("toolChipNode(el, t)"));
  const css = readFileSync(new URL("../../hub/webchat/css/chat.css", import.meta.url), "utf8");
  assert.match(css, /\.tool-list \{[^}]*flex-direction: column/);
  assert.match(css, /\.chip-error/);
});
