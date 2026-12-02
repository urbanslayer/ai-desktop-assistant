// Streaming reply state (docs/WEBCHAT.md SSE events). Pure reducer:
//   state = reduceStream(state, {event, data})
// Events: start, delta, tool, replace, done, error; plus local "abort".
//
// Model rounds that end in tool calls: their text is kept as "thinking aloud"
// (state.thinking[]) and the next round's deltas start a fresh `text`.

export function initialStream() {
  return {
    status: "waiting",        // waiting | streaming | done | error | stopped
    text: "",                 // current round's text (the visible reply)
    thinking: [],             // texts of earlier rounds that ended in tool calls
    tools: [],                // [{name, label, status}]
    userMessageId: null,
    assistantMessageId: null,
    messageIds: [],
    conversationId: null,
    persona: null,
    speech: "",
    emotion: null,
    title: null,
    error: null,
    code: null,
    _afterTool: false,        // a tool event came after the current text
  };
}

export function reduceStream(state, ev) {
  const s = { ...state };
  const d = ev.data || {};
  switch (ev.event) {
    case "start":
      s.status = "streaming";
      s.userMessageId = d.user_message_id ?? null;
      s.conversationId = d.conversation_id ?? s.conversationId;
      s.persona = d.persona ?? s.persona;
      return s;
    case "delta": {
      if (s.status === "waiting") s.status = "streaming";
      if (!d.text) return s;
      // first delta after a tool event: the previous round's text was "thinking aloud"
      if (s.tools.length && s._afterTool && s.text) {
        s.thinking = [...s.thinking, s.text];
        s.text = "";
      }
      s._afterTool = false;
      s.text = s.text + d.text;
      return s;
    }
    case "tool": {
      const t = { name: d.name || "tool", label: d.label || d.name || "tool", status: d.status || "running" };
      if (d.error) t.error = String(d.error);
      const tools = [...s.tools];
      // update the newest running chip of the same tool, else add a chip
      let i = -1;
      for (let k = tools.length - 1; k >= 0; k--) {
        if (tools[k].name === t.name && tools[k].status === "running") { i = k; break; }
      }
      if (i >= 0 && t.status !== "running") {
        tools[i] = { ...tools[i], status: t.status, label: d.label || tools[i].label };
        if (t.error) tools[i].error = t.error;
      }
      else tools.push(t);
      s.tools = tools;
      s._afterTool = true;
      return s;
    }
    case "replace":
      s.text = String(d.text ?? "");
      s.thinking = [];
      s._afterTool = false;
      return s;
    case "done":
      s.status = "done";
      if (typeof d.reply === "string") s.text = d.reply;  // stored text is authoritative
      s.speech = d.speech ?? "";
      s.emotion = d.emotion ?? null;
      s.messageIds = Array.isArray(d.message_ids) ? d.message_ids : [];
      s.assistantMessageId = d.assistant_message_id ?? null;
      if (d.title) s.title = d.title;
      // anything still "running" when the turn ended is finished
      s.tools = s.tools.map((t) => (t.status === "running" ? { ...t, status: "done" } : t));
      s._afterTool = false;
      return s;
    case "error":
      s.status = "error";
      s.error = d.error || "error";
      s.code = d.code ?? null;
      return s;
    case "abort":
      if (s.status === "done" || s.status === "error") return s;
      s.status = "stopped";
      return s;
    default:
      return s;   // unknown events are ignored (forward compatible)
  }
}

/** Is the stream finished (no more events expected)? */
export const streamOver = (s) => s.status === "done" || s.status === "error" || s.status === "stopped";

/** Human label for a tool chip: "🔧 web search… done". */
export function toolChipText(t) {
  const label = String(t.label || t.name || "tool");
  const tail = t.status === "running" ? "…" : t.status === "error" ? "… failed" : "… done";
  return `🔧 ${label}${tail}`;
}

/** The chip list as plain text, ONE chip per line, with each failure's
 * reason on the next line ("↳ unknown tool 'x'") — exactly what the
 * rendered chips copy as (each chip is a block ending in a newline). */
export function toolChipLines(tools) {
  const out = [];
  for (const t of tools || []) {
    out.push(toolChipText(t));
    if (t.status === "error" && t.error) out.push(`↳ ${t.error}`);
  }
  return out;
}

/** One chip as a BLOCK element (built with the page's `el(tag, attrs,
 * ...children)`): its text ends in a newline so a copied run of chips
 * reads one chip per line, and a failed chip holds its reason (the tool's
 * error text) in a nested `.chip-error` line — visible when the "N tools
 * used" details are expanded, so a failure is diagnosable from the page. */
export function toolChipNode(el, t) {
  const kids = [toolChipText(t) + "\n"];
  if (t.status === "error" && t.error) kids.push(el("div", { class: "chip-error" }, `↳ ${t.error}\n`));
  return el("div", { class: "chip " + t.status, title: t.error || null }, ...kids);
}

/** Normalise a stored tools_used entry or a live stream chip. */
export function toolChipModel(t) {
  const m = {
    label: t.label || t.tool || t.name, name: t.tool || t.name,
    status: t.status || (t.error ? "error" : "done"),
  };
  if (t.error) m.error = String(t.error);
  return m;
}
