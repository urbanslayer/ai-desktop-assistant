// /done reporting for one voice clip (viewer.py's _finish_report reads it,
// docs/READ_ALOUD.md). The old page sent a body-less POST for BOTH ended
// and error: a clip that never played (404, bad bytes) looked exactly like
// a sentence spoken to the end, which is how an unheard read-aloud chunk
// marked its document 'finished'. Now every report carries the clip URL it
// belongs to and WHY the element stopped:
//   reason 'ended'  — the clip played to the end (the only 'she read it')
//   reason 'error'  — the clip NEVER played (load/decode failure)
// A report for an empty clip id is dropped: after voice:stop cleared the
// id, the cut element's late events must not stand in for the NEXT clip.

export function makeVoiceDoneReporter(post = null) {
  const send = post || ((path, body) => {
    try {
      const p = fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      if (p && p.catch) p.catch(() => {});   // Python not running: keep going
    } catch { /* same */ }
  });
  return function reportVoiceDone(reason, clip) {
    const id = String(clip || '');
    if (!id) return false;
    send('/done', { reason: String(reason || 'ended'), clip: id });
    return true;
  };
}

// The viewer's `voice:stop` command (read-aloud pause / barge-in): cut the
// clip on the element NOW and clear the id it would report under, so the
// killed clip cannot claim it ended. Returns the new (empty) clip id.
export function stopVoicePlayback(voice) {
  if (voice) {
    try { voice.pause(); } catch { /* already stopped */ }
    try {
      voice.removeAttribute('src');
      voice.load();          // release the media resource (docs/MEMORY.md)
    } catch { /* no src set yet */ }
  }
  return '';
}
