import test from "node:test";
import assert from "node:assert/strict";
import { createClient, buildHeaders, buildInit, dispositionFilename, KEY_NAME, ApiError } from "../../hub/webchat/js/api.js";

function memStorage(init = {}) {
  const m = new Map(Object.entries(init));
  return { getItem: (k) => (m.has(k) ? m.get(k) : null), setItem: (k, v) => m.set(k, v), removeItem: (k) => m.delete(k), m };
}

function fakeFetch(responses) {
  const calls = [];
  const fn = async (url, init) => { calls.push({ url, init }); return responses.shift(); };
  fn.calls = calls;
  return fn;
}

test("buildHeaders adds bearer key and JSON content type only when asked", () => {
  assert.deepEqual(buildHeaders(""), {});
  assert.deepEqual(buildHeaders("k1", { json: true }), { Authorization: "Bearer k1", "Content-Type": "application/json" });
  assert.deepEqual(buildHeaders("k", { extra: { Accept: "text/event-stream" } }), { Accept: "text/event-stream", Authorization: "Bearer k" });
});

test("buildInit: method upper-cased, json serialised, FormData body passed through", () => {
  const i = buildInit("k", { method: "post", json: { a: 1 } });
  assert.equal(i.method, "POST");
  assert.equal(i.body, '{"a":1}');
  const fd = new FormData();
  const j = buildInit("k", { method: "POST", body: fd });
  assert.equal(j.body, fd);
  assert.equal(j.headers["Content-Type"], undefined);   // browser sets the multipart boundary
  assert.equal(buildInit("", {}).method, "GET");
});

test("api() sends the stored key and parses JSON; 204 -> null", async () => {
  const st = memStorage({ [KEY_NAME]: "secret" });
  const f = fakeFetch([
    new Response('{"conversations":[]}', { status: 200 }),
    new Response(null, { status: 204 }),
  ]);
  const c = createClient({ fetchFn: f, storage: st });
  assert.deepEqual(await c.api("/api/conversations"), { conversations: [] });
  assert.equal(f.calls[0].init.headers.Authorization, "Bearer secret");
  assert.equal(await c.api("/api/conversations/c_1", { method: "DELETE" }), null);
  assert.equal(f.calls[1].init.method, "DELETE");
});

test("401 calls onUnauthorized and throws ApiError(401)", async () => {
  let asked = 0;
  const c = createClient({ fetchFn: fakeFetch([new Response('{"detail":"invalid api key"}', { status: 401 })]),
    storage: memStorage(), onUnauthorized: () => asked++ });
  await assert.rejects(c.api("/api/personas"), (e) => e instanceof ApiError && e.status === 401);
  assert.equal(asked, 1);
});

test("non-ok surfaces the hub's detail text", async () => {
  const c = createClient({ fetchFn: fakeFetch([new Response('{"detail":"main chats cannot be deleted"}', { status: 409 })]), storage: memStorage() });
  await assert.rejects(c.api("/api/conversations/main-a", { method: "DELETE" }), /main chats cannot be deleted/);
});

test("apiStream asks for text/event-stream and passes the AbortSignal", async () => {
  const f = fakeFetch([new Response("event: done\ndata: {}\n\n", { status: 200 })]);
  const c = createClient({ fetchFn: f, storage: memStorage({ [KEY_NAME]: "k" }) });
  const ac = new AbortController();
  const r = await c.apiStream("/api/conversations/c_1/chat", { method: "POST", json: { text: "hi" }, signal: ac.signal });
  assert.equal(r.status, 200);
  assert.equal(f.calls[0].init.headers.Accept, "text/event-stream");
  assert.equal(f.calls[0].init.signal, ac.signal);
});

test("apiBlob returns blob + filename from Content-Disposition", async () => {
  const f = fakeFetch([new Response("# t", { status: 200, headers: { "Content-Type": "text/markdown", "Content-Disposition": 'attachment; filename="tidal-setup.md"' } })]);
  const c = createClient({ fetchFn: f, storage: memStorage() });
  const r = await c.apiBlob("/api/conversations/c_1/export.md");
  assert.equal(r.filename, "tidal-setup.md");
  assert.equal(await r.blob.text(), "# t");
});

test("dispositionFilename variants and path safety", () => {
  assert.equal(dispositionFilename(null), "chat.md");
  assert.equal(dispositionFilename("attachment; filename=a.md"), "a.md");
  assert.equal(dispositionFilename("attachment; filename*=UTF-8''caf%C3%A9.md"), "café.md");
  assert.equal(dispositionFilename('attachment; filename="../../x.md"'), ".._.._x.md");
});

test("setKey / getKey use the page's own localStorage key", () => {
  const st = memStorage();
  const c = createClient({ fetchFn: fakeFetch([]), storage: st });
  c.setKey("abc");
  assert.equal(st.m.get("riko_webchat_key"), "abc");
  assert.equal(c.getKey(), "abc");
  c.setKey("");
  assert.equal(c.getKey(), "");
});
