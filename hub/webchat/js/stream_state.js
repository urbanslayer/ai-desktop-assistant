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
      const tools = [...s.tools];
      // update the newest running chip of the same tool, else add a chip
      let i = -1;
      for (let k = tools.length - 1; k >= 0; k--) {
        if (tools[k].name === t.name && tools[k].status === "running") { i = k; break; }
      }
      if (i >= 0 && t.status !== "running") tools[i] = { ...tools[i], status: t.status, label: d.label || tools[i].label };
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
