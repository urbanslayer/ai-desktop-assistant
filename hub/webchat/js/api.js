// Hub API client for the chat page. Same auth as the config page
// (hub/static/index.html): the hub key lives in localStorage and every call
// sends `Authorization: Bearer <key>`; a 401 asks for the key again.
//
// Every route the page uses is called as a LITERAL path at the call site:
//   api("/api/conversations", { method: "POST", json: {...} })
//   apiStream(`/api/conversations/${id}/chat`, { method: "POST", json, signal })
//   apiBlob(`/api/conversations/${id}/export.md`)
// so tests/test_webchat_routes.py can extract (method, path) statically.
// Pure apart from the injected fetch/storage (node tests pass fakes).

export const KEY_NAME = "riko_webchat_key";   // own key name (config page uses its own)

export class ApiError extends Error {
  constructor(status, detail) {
    super(detail || `HTTP ${status}`);
    this.status = status;
    this.detail = detail;
  }
}

/** Header object for a request (pure). */
export function buildHeaders(key, { json = false, extra = {} } = {}) {
  const h = { ...extra };
  if (key) h["Authorization"] = "Bearer " + key;
  if (json) h["Content-Type"] = "application/json";
  return h;
}

/** Build fetch init from our opts ({method, json, body, signal, headers}). */
export function buildInit(key, opts = {}) {
  const init = { method: (opts.method || "GET").toUpperCase() };
  const isJson = opts.json !== undefined;
  init.headers = buildHeaders(key, { json: isJson, extra: opts.headers || {} });
  if (isJson) init.body = JSON.stringify(opts.json);
  else if (opts.body !== undefined) init.body = opts.body;   // FormData keeps its boundary
  if (opts.signal) init.signal = opts.signal;
  return init;
}

/** Filename from a Content-Disposition header (export download). */
export function dispositionFilename(header, fallback = "chat.md") {
  if (!header) return fallback;
  let m = /filename\*\s*=\s*UTF-8''([^;]+)/i.exec(header);
  if (m) { try { return decodeURIComponent(m[1].trim()); } catch { /* fall through */ } }
  m = /filename\s*=\s*"([^"]*)"/i.exec(header) || /filename\s*=\s*([^;]+)/i.exec(header);
  const name = m ? m[1].trim() : "";
  // never let a header choose a path
  return name.replace(/[\\/]/g, "_") || fallback;
}

async function detailOf(r) {
  try {
    const b = await r.clone().json();
    const d = b && b.detail;
    return typeof d === "string" ? d : (d ? JSON.stringify(d) : "");
  } catch {
    try { return (await r.text()).slice(0, 200); } catch { return ""; }
  }
}

export function createClient({ fetchFn, storage, onUnauthorized = () => {} }) {
  const getKey = () => (storage && storage.getItem(KEY_NAME)) || "";
  const setKey = (k) => (k ? storage.setItem(KEY_NAME, k) : storage.removeItem(KEY_NAME));

  async function raw(path, opts = {}) {
    const r = await fetchFn(path, buildInit(getKey(), opts));
    if (r.status === 401) {
      onUnauthorized();
      throw new ApiError(401, "invalid api key");
    }
    if (!r.ok) throw new ApiError(r.status, await detailOf(r));
    return r;
  }

  /** JSON call; resolves to the parsed body (null for 204 / empty). */
  async function api(path, opts = {}) {
    const r = await raw(path, opts);
    if (r.status === 204) return null;
    const text = await r.text();
    if (!text) return null;
    try { return JSON.parse(text); } catch { return text; }
  }

  /** Streaming call (SSE): resolves to the ok Response; read it with readSse. */
  async function apiStream(path, opts = {}) {
    return raw(path, { ...opts, headers: { Accept: "text/event-stream", ...(opts.headers || {}) } });
  }

  /** Binary call: resolves to {blob, filename, type}. */
  async function apiBlob(path, opts = {}) {
    const r = await raw(path, opts);
    const blob = await r.blob();
    return {
      blob,
      type: r.headers.get("Content-Type") || blob.type || "",
      filename: dispositionFilename(r.headers.get("Content-Disposition")),
    };
  }

  return { api, apiStream, apiBlob, getKey, setKey };
}
