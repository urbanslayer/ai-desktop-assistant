// voice_gate.js — when Riko's voice can ACTUALLY be heard (pure; node-tested).
//
// The <audio id=voice> element is wired through audioCtx.createMediaElementSource
// for lip sync, so a clip only reaches the speakers while the AudioContext
// graph is really rendering. On a fresh launch there is a dead-air window:
// the context has not finished resuming, its output clock has not started
// advancing, no frame has been painted yet. A media element started inside
// that window burns its clip into silence — the whole greeting shows in the
// bubble but only the tail is heard (startup-greeting bug). So the page
// flags its /next polls with ?r=1 (and refuses to start any clip) until:
// the VRM is attached, frames are painting, the context state is 'running'
// AND its clock is measurably advancing. Python's greet_on_start waits for
// that flag instead of mere polling.
//
// The AudioContext itself lives in index.html; this module only decides.

// A clock sample older than this proves nothing — treat it as stopped.
export const CLOCK_ADVANCING_WINDOW_MS = 500;

// Tracks whether an AudioContext clock is actually moving. The page samples
// audioCtx.currentTime every painted frame (the render loop proves the audio
// render thread is feeding frames to the output, not just that state flipped
// to 'running' while the sink was still cold).
export function createAudioClockWatch() {
  let lastTime = -1;
  let lastAdvanceAt = -1;
  return {
    sample(ctxTime, nowMs) {
      if (typeof ctxTime === 'number' && Number.isFinite(ctxTime) && ctxTime > lastTime) {
        lastTime = ctxTime;
        lastAdvanceAt = nowMs;
      }
    },
    advancing(nowMs, windowMs = CLOCK_ADVANCING_WINDOW_MS) {
      return lastAdvanceAt >= 0 && nowMs - lastAdvanceAt <= windowMs;
    },
  };
}

// The single "she can be heard NOW" answer, used both for the /next?r=1
// readiness flag and as the per-clip gate in checkForVoice.
export function audioPlaybackReady({ attached, frames, ctxState, advancing }) {
  return !!attached && frames >= 2 && ctxState === 'running' && !!advancing;
}
