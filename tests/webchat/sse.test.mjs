// node --test tests/webchat/   (system node: /usr/bin/node)
import test from "node:test";
import assert from "node:assert/strict";
import { createSseParser, eventJson, readSse } from "../../hub/webchat/js/sse.js";

test("parses events split across arbitrary chunk boundaries", () => {
  const stream = 'event: start\ndata: {"user_message_id":5}\n\n: ping\n\nevent: delta\ndata: {"text":"Hel"}\n\nevent: delta\r\ndata: {"text":"lo"}\r\n\r\nevent: done\ndata: {"reply":"Hello"}\n\n';
  for (const size of [1, 2, 3, 7, 1000]) {
    const p = createSseParser();
    const out = [];
    for (let i = 0; i < stream.length; i += size) out.push(...p.push(stream.slice(i, i + size)));
    out.push(...p.end());
    assert.deepEqual(out.map((e) => e.event), ["start", "delta", "delta", "done"], `chunk ${size}`);
    assert.equal(eventJson(out[1]).text + eventJson(out[2]).text, "Hello");
  }
});

test("heartbeat comments produce no events; default event name is message", () => {
  const p = createSseParser();
  assert.deepEqual(p.push(": ping\n\n: ping\n\n"), []);
  assert.deepEqual(p.push("data: x\n\n"), [{ event: "message", data: "x" }]);
});

test("multi-line data joins with newline; event name resets after dispatch", () => {
  const p = createSseParser();
  const out = p.push("event: delta\ndata: a\ndata: b\n\ndata: c\n\n");
  assert.deepEqual(out, [{ event: "delta", data: "a\nb" }, { event: "message", data: "c" }]);
});

test("lone CR at chunk end waits for a possible LF", () => {
  const p = createSseParser();
  assert.deepEqual(p.push("data: 1\r"), []);
  assert.deepEqual(p.push("\n\r\n"), [{ event: "message", data: "1" }]);
});

test("end() flushes a trailing event without blank line", () => {
  const p = createSseParser();
  p.push("event: error\ndata: {\"error\":\"x\"}");
  assert.deepEqual(p.end(), [{ event: "error", data: '{"error":"x"}' }]);
});

test("eventJson tolerates non-JSON", () => {
  assert.deepEqual(eventJson({ data: "nope" }), { raw: "nope" });
});

test("readSse reads a ReadableStream Response, multibyte split safely", async () => {
  const bytes = new TextEncoder().encode('event: delta\ndata: {"text":"héllo ✓"}\n\n');
  const body = new ReadableStream({
    start(c) { for (let i = 0; i < bytes.length; i += 3) c.enqueue(bytes.slice(i, i + 3)); c.close(); },
  });
  const got = [];
  await readSse(new Response(body), (e) => got.push(eventJson(e).text));
  assert.deepEqual(got, ["héllo ✓"]);
});
