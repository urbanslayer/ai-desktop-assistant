import test from "node:test";
import assert from "node:assert/strict";
import { dateGroup, groupConversations, shortTime, GROUPS } from "../../hub/webchat/js/dates.js";

// local-time "now": 2026-12-02 15:00
const NOW = new Date(2026, 11, 2, 15, 0, 0);
const at = (y, m, d, h = 12) => new Date(y, m, d, h, 0, 0).toISOString();

test("dateGroup buckets by local calendar day", () => {
  assert.equal(dateGroup(at(2026, 11, 2, 0), NOW), "Today");
  assert.equal(dateGroup(at(2026, 11, 2, 14), NOW), "Today");
  assert.equal(dateGroup(at(2026, 11, 1, 23), NOW), "Yesterday");
  assert.equal(dateGroup(at(2026, 10, 30), NOW), "Previous 7 days");   // 2 days
  assert.equal(dateGroup(at(2026, 10, 25), NOW), "Previous 7 days");   // 7 days
  assert.equal(dateGroup(at(2026, 10, 24), NOW), "Previous 30 days");  // 8 days
  assert.equal(dateGroup(at(2026, 10, 2), NOW), "Previous 30 days");   // 30 days
  assert.equal(dateGroup(at(2026, 10, 1), NOW), "Older");              // 31 days
  assert.equal(dateGroup("garbage", NOW), "Older");
  assert.equal(dateGroup(at(2026, 11, 3), NOW), "Today");              // clock skew: future = today
});

test("groupConversations: Main first, then Pinned, then date groups; empty groups dropped", () => {
  const convs = [
    { id: "c1", kind: "chat", last_message_at: at(2026, 11, 2) },
    { id: "main-b", kind: "main", persona: "b", last_message_at: at(2026, 0, 1) },
    { id: "c2", kind: "chat", pinned: true, last_message_at: at(2025, 0, 1) },
    { id: "main-a", kind: "main", persona: "a", last_message_at: at(2026, 11, 2) },
    { id: "c3", kind: "chat", last_message_at: at(2026, 11, 1) },
    { id: "c4", kind: "chat", last_message_at: null, updated_at: at(2026, 11, 2, 9) },
    { id: "c5", kind: "chat", last_message_at: at(2024, 5, 1) },
  ];
  const g = groupConversations(convs, NOW, ["b", "a"]);
  assert.deepEqual(g.map((x) => x.label), ["Main chats", "Pinned", "Today", "Yesterday", "Older"]);
  assert.deepEqual(g[0].items.map((c) => c.id), ["main-b", "main-a"]);   // persona order
  assert.deepEqual(g[2].items.map((c) => c.id), ["c1", "c4"]);            // newest first
  assert.equal(g[1].items[0].id, "c2");
  assert.ok(GROUPS.indexOf("Previous 30 days") < GROUPS.indexOf("Older"));
});

test("a pinned Main chat still sits under Main chats", () => {
  const g = groupConversations([{ id: "main-a", kind: "main", pinned: true, persona: "a" }], NOW);
  assert.deepEqual(g.map((x) => x.label), ["Main chats"]);
});

test("shortTime: hh:mm today, date otherwise", () => {
  assert.equal(shortTime(new Date(2026, 11, 2, 9, 5).toISOString(), NOW), "09:05");
  assert.equal(shortTime(new Date(2026, 10, 30, 23, 1).toISOString(), NOW), "30 Nov 23:01");
  assert.equal(shortTime(new Date(2025, 0, 3, 1, 2).toISOString(), NOW), "3 Jan 2025 01:02");
  assert.equal(shortTime("", NOW), "");
});
