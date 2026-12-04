import test from "node:test";
import assert from "node:assert/strict";
import {
  composerKey, canSend, createPrewarmLimiter, personaPickAction, eventTouchesChat,
  eventTouchesList, splitStopped, lastIndexOfRole, attachmentKind, isMainId,
  LIMITS, LIMIT_LABELS, ACCEPT, acceptList, attachmentIcon, DOCUMENT_EXT,
} from "../../hub/webchat/js/policy.js";
import { readFileSync } from "node:fs";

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

test("WC4: documents classify by extension, case-insensitive, whatever the browser mime", () => {
  const docs = ["pdf", "docx", "docm", "xlsx", "xlsm", "xls", "ods", "odt", "odp", "pptx", "epub",
    "rtf", "doc", "ppt"];
  assert.deepEqual([...DOCUMENT_EXT].sort(), [...docs].sort());
  for (const ext of docs) {
    assert.equal(attachmentKind({ name: "report." + ext, type: "application/octet-stream" }), "document", ext);
    assert.equal(attachmentKind({ name: "REPORT." + ext.toUpperCase(), type: "" }), "document", ext);
  }
  // browsers report text/rtf or text/csv-ish types for some documents: the extension wins
  assert.equal(attachmentKind({ name: "memo.rtf", type: "text/rtf" }), "document");
  assert.equal(attachmentKind({ name: "data.tsv", type: "" }), "text");
  assert.equal(attachmentKind({ name: "data.csv", type: "text/csv" }), "text");
  assert.equal(attachmentKind({ name: "pdf", type: "" }), null);       // no extension
  assert.equal(attachmentKind({ name: "x.pages", type: "" }), null);
  assert.equal(attachmentKind({ name: "scan.pdf", type: "image/png" }), "image"); // real image mime first
});

test("WC4: limits and labels per kind", () => {
  assert.equal(LIMITS.document, 20 * 1024 * 1024);
  assert.equal(LIMITS.image, 8 * 1024 * 1024);
  assert.equal(LIMITS.text, 256 * 1024);
  assert.deepEqual(LIMIT_LABELS, { text: "256 KiB", image: "8 MiB", document: "20 MiB" });
});

test("WC4: accept list has text + documents, images only when the model sees them", () => {
  for (const ext of [".pdf", ".docx", ".xlsx", ".xls", ".epub", ".doc", ".ppt", ".md", ".tsv"]) {
    assert.ok(ACCEPT.split(",").includes(ext), ext);
    assert.ok(acceptList(false).split(",").includes(ext), ext);
  }
  assert.ok(ACCEPT.includes("image/png"));
  assert.ok(!acceptList(false).includes("image/"));
  // the static attribute in index.html matches the policy's list
  const html = readFileSync(new URL("../../hub/webchat/index.html", import.meta.url), "utf8");
  const m = html.match(/<input type="file" id="file"[^>]*accept="([^"]*)"/);
  assert.ok(m, "file input has an accept attribute");
  assert.equal(m[1], ACCEPT);
  assert.match(html, /title="Attach text, documents \(PDF, Word, Excel, …\) or images"/);
});

test("WC4: chip icons — 📊 spreadsheets, 📄 other documents and text", () => {
  for (const n of ["a.xlsx", "a.XLS", "a.ods", "a.xlsm", "a.csv", "a.tsv"]) {
    assert.equal(attachmentIcon({ name: n, kind: "document" }), "📊", n);
  }
  for (const n of ["a.pdf", "a.docx", "a.epub", "a.pptx", "a.md", "noext"]) {
    assert.equal(attachmentIcon({ name: n, kind: n.endsWith(".md") ? "text" : "document" }), "📄", n);
  }
  assert.equal(attachmentIcon({ name: "x.png", kind: "image" }), "🖼️");
  assert.equal(attachmentIcon(null), "📄");
});
