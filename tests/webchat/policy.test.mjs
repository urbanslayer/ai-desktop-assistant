import test from "node:test";
import assert from "node:assert/strict";
import {
  composerKey, canSend, createPrewarmLimiter, personaPickAction, eventTouchesChat,
  eventTouchesList, splitStopped, lastIndexOfRole, attachmentKind, isMainId,
} from "../../hub/webchat/js/policy.js";

const k = (key, mods = {}) => ({ key, shiftKey: false, ctrlKey: false, metaKey: false, altKey: false, isComposing: false, ...mods });

test("composer: Enter sends, Shift+Enter newline, IME never sends, Esc stops while streaming", () => {
  assert.equal(composerKey(k("Enter")), "send");
  assert.equal(composerKey(k("Enter", { shiftKey: true })), "newline");
  assert.equal(composerKey(k("Enter", { isComposing: true })), null);
  assert.equal(composerKey(k("Enter", { keyCode: 229 })), null);
  assert.equal(composerKey(k("a")), null);
  assert.equal(composerKey(k("Escape"), { streaming: true }), "stop");
  assert.equal(composerKey(k("Escape"), { streaming: false }), null);
});

test("canSend needs text or attachments and no stream/upload in flight", () => {
  assert.equal(canSend({ text: "  ", streaming: false }), false);
  assert.equal(canSend({ text: "hi", streaming: false }), true);
  assert.equal(canSend({ text: "", attachments: ["a1"], streaming: false }), true);
  assert.equal(canSend({ text: "hi", streaming: true }), false);
  assert.equal(canSend({ text: "hi", streaming: false, uploading: 1 }), false);
});

test("prewarm fires at most once per 60 s per chat", () => {
  const l = createPrewarmLimiter(60000);
  assert.equal(l.should("c_1", 0), true);
  assert.equal(l.should("c_1", 59999), false);
  assert.equal(l.should("c_2", 1000), true);       // independent per chat
  assert.equal(l.should("c_1", 60000), true);
  assert.equal(l.should(null, 0), true);            // draft key
  assert.equal(l.should(undefined, 10), false);
});

test("persona picker: Main opens the other Main, chat patches, draft sets pending", () => {
  const main = { id: "main-riko", kind: "main", persona: "riko" };
  const chat = { id: "c_1", kind: "chat", persona: "riko" };
  assert.deepEqual(personaPickAction(main, "asuka"), { type: "open", id: "main-asuka" });
  assert.deepEqual(personaPickAction(main, "riko"), { type: "none" });
  assert.deepEqual(personaPickAction(chat, "asuka"), { type: "patch", persona: "asuka" });
  assert.deepEqual(personaPickAction(null, "asuka"), { type: "draft", persona: "asuka" });
  assert.deepEqual(personaPickAction(chat, ""), { type: "none" });
  assert.ok(isMainId("main-x") && !isMainId("c_main"));
});

test("live updates: which events refresh the open chat", () => {
  const main = { id: "main-riko", kind: "main", persona: "riko" };
  const chat = { id: "c_1", kind: "chat", persona: "riko" };
  assert.equal(eventTouchesChat({ type: "turn_finished", persona: "riko" }, main), true);   // desktop turn
  assert.equal(eventTouchesChat({ type: "turn_finished", persona: "asuka" }, main), false);
  assert.equal(eventTouchesChat({ type: "turn_finished", persona: "riko" }, chat), false); // Main turn != web chat
  assert.equal(eventTouchesChat({ type: "turn_finished", persona: "riko", conversation_id: "c_1" }, chat), true);
  assert.equal(eventTouchesChat({ type: "turn_finished", persona: "riko", conversation_id: "c_9" }, main), false);
  assert.equal(eventTouchesChat({ type: "conversation_changed", id: "c_1" }, chat), true);
  assert.equal(eventTouchesChat({ type: "history_changed", persona: "riko" }, main), true);
  assert.equal(eventTouchesChat({ type: "now_playing" }, main), false);
  assert.equal(eventTouchesChat({ type: "turn_finished" }, null), false);
  assert.equal(eventTouchesList({ type: "conversation_changed", id: "x" }), true);
  assert.equal(eventTouchesList({ type: "memory_changed" }), false);
});

test("stopped marker is split off for display", () => {
  assert.deepEqual(splitStopped("partial answer …(stopped)"), { text: "partial answer", stopped: true });
  assert.deepEqual(splitStopped("fine"), { text: "fine", stopped: false });
  assert.deepEqual(splitStopped(null), { text: "", stopped: false });
});

test("lastIndexOfRole and attachmentKind", () => {
  const m = [{ role: "user" }, { role: "assistant" }, { role: "user" }, { role: "assistant" }];
  assert.equal(lastIndexOfRole(m, "user"), 2);
  assert.equal(lastIndexOfRole(m, "system"), -1);
  assert.equal(attachmentKind({ name: "a.png", type: "image/png" }), "image");
  assert.equal(attachmentKind({ name: "notes.md", type: "" }), "text");
  assert.equal(attachmentKind({ name: "x.bin", type: "application/octet-stream" }), null);
  assert.equal(attachmentKind({ name: "x.svg", type: "image/svg+xml" }), null);
});
