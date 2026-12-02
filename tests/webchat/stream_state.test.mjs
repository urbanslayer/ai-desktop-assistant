import test from "node:test";
import assert from "node:assert/strict";
import { initialStream, reduceStream, streamOver, toolChipText } from "../../hub/webchat/js/stream_state.js";

const run = (events, s = initialStream()) => events.reduce((st, [event, data]) => reduceStream(st, { event, data }), s);

test("start + deltas accumulate; done is authoritative", () => {
  const s = run([
    ["start", { user_message_id: 10, conversation_id: "c_1", persona: "riko" }],
    ["delta", { text: "Hel" }], ["delta", { text: "lo" }],
  ]);
  assert.equal(s.status, "streaming");
  assert.equal(s.text, "Hello");
  assert.equal(s.userMessageId, 10);
  const d = reduceStream(s, { event: "done", data: { reply: "Hello!", speech: "Hello!", emotion: "happy",
    message_ids: [10, 11], assistant_message_id: 11, tools_used: [], title: "Greeting" } });
  assert.equal(d.status, "done");
  assert.equal(d.text, "Hello!");
  assert.equal(d.assistantMessageId, 11);
  assert.equal(d.title, "Greeting");
  assert.ok(streamOver(d));
  assert.equal(s.text, "Hello", "reducer must not mutate the previous state");
});

test("text before a tool round becomes thinking aloud; the next round is the reply", () => {
  const s = run([
    ["start", {}], ["delta", { text: "Let me look." }],
    ["tool", { name: "web_search", label: "searching the web", status: "running" }],
    ["tool", { name: "web_search", label: "searching the web", status: "done" }],
    ["delta", { text: "Found it." }],
  ]);
  assert.deepEqual(s.thinking, ["Let me look."]);
  assert.equal(s.text, "Found it.");
  assert.deepEqual(s.tools, [{ name: "web_search", label: "searching the web", status: "done" }]);
});

test("two runs of the same tool give two chips; errors mark the chip", () => {
  const s = run([
    ["tool", { name: "t", label: "a", status: "running" }], ["tool", { name: "t", status: "error" }],
    ["tool", { name: "t", label: "b", status: "running" }],
  ]);
  assert.deepEqual(s.tools.map((t) => t.status), ["error", "running"]);
  const d = reduceStream(s, { event: "done", data: { reply: "x" } });
  assert.deepEqual(d.tools.map((t) => t.status), ["error", "done"]);   // nothing left spinning
  assert.equal(toolChipText({ label: "web search", status: "done" }), "🔧 web search… done");
  assert.equal(toolChipText({ name: "x", status: "running" }), "🔧 x…");
  assert.equal(toolChipText({ name: "x", status: "error" }), "🔧 x… failed");
});

test("replace swaps the bubble text", () => {
  const s = run([["delta", { text: "I set a timer" }], ["replace", { text: "Done: timer for 5 min." }]]);
  assert.equal(s.text, "Done: timer for 5 min.");
  assert.deepEqual(s.thinking, []);
});

test("error ends the stream with its message and code", () => {
  const s = run([["start", {}], ["error", { error: "llm unreachable", code: 502 }]]);
  assert.equal(s.status, "error");
  assert.equal(s.error, "llm unreachable");
  assert.equal(s.code, 502);
  assert.ok(streamOver(s));
});

test("local abort marks stopped unless already finished; unknown events ignored", () => {
  const s = run([["delta", { text: "par" }], ["abort", {}]]);
  assert.equal(s.status, "stopped");
  assert.equal(s.text, "par");
  const d = run([["done", { reply: "x" }], ["abort", {}]]);
  assert.equal(d.status, "done");
  const u = run([["mystery", { a: 1 }]]);
  assert.equal(u.status, "waiting");
});
