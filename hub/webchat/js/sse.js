// Incremental Server-Sent Events parser (docs/WEBCHAT.md: the chat stream is
// read with fetch() + ReadableStream because EventSource can't send the
// Authorization header). Pure: feed it text chunks, it returns whole events.
//
// Spec subset we need: `event:` names, `data:` lines (joined with "\n"),
// comment lines (": ping" heartbeats) ignored, blank line dispatches, CRLF/CR
// line endings accepted, a chunk may split anywhere (even inside "\r\n").

export function createSseParser() {
  let buf = "";
  let event = "";
  let data = [];
  let sawData = false;

  function dispatch(out) {
    if (sawData) {
      out.push({ event: event || "message", data: data.join("\n") });
    }
    event = "";
    data = [];
    sawData = false;
  }

  function line(l, out) {
    if (l === "") { dispatch(out); return; }
    if (l.startsWith(":")) return;               // comment / heartbeat
    const i = l.indexOf(":");
    const field = i < 0 ? l : l.slice(0, i);
    let value = i < 0 ? "" : l.slice(i + 1);
    if (value.startsWith(" ")) value = value.slice(1);
    if (field === "event") event = value;
    else if (field === "data") { data.push(value); sawData = true; }
    // id / retry: not used by the hub
  }

  return {
    /** Feed a decoded text chunk; returns the list of completed events. */
    push(chunk) {
      const out = [];
      buf += chunk;
      for (;;) {
        const m = /\r\n|\r|\n/.exec(buf);
        if (!m) break;
        // a lone trailing "\r" may be the first half of "\r\n": wait for more
        if (m[0] === "\r" && m.index === buf.length - 1) break;
        line(buf.slice(0, m.index), out);
        buf = buf.slice(m.index + m[0].length);
      }
      return out;
    },
    /** End of stream: flush a final event that lacked its blank line. */
    end() {
      const out = [];
      if (buf) { line(buf.replace(/\r$/, ""), out); buf = ""; }
      dispatch(out);
      return out;
    },
  };
}

/** Parse an event's data as JSON (the hub sends one JSON object per data line). */
export function eventJson(ev) {
  try { return JSON.parse(ev.data); } catch { return { raw: ev.data }; }
}

/**
 * Read a fetch Response body as SSE, calling onEvent({event, data}) for each.
 * Resolves when the stream ends; rejects with the AbortError on abort.
 */
export async function readSse(response, onEvent) {
  const reader = response.body.getReader();
  const dec = new TextDecoder();
  const p = createSseParser();
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    for (const ev of p.push(dec.decode(value, { stream: true }))) onEvent(ev);
  }
  for (const ev of p.push(dec.decode())) onEvent(ev);
  for (const ev of p.end()) onEvent(ev);
}
