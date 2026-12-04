/**
 * Guarded voice-duration refinement (docs/VOICE_STREAM.md VS2).
 *
 * The 'say' event sizes the bubble scroll with an ESTIMATE of her spoken
 * seconds; the <audio> element's durationchange used to replace it with
 * voice.duration. A streamed reply's WAV header carries max-length fields
 * (the element then reports ~hours) or the stream has no length at all
 * (Infinity / NaN), so only a finite duration within `factor` (3x) of the
 * estimate may replace it. Pure: the page passes numbers, gets a number.
 */

/** true when `duration` is a believable spoken length for `estimate`. */
export function plausibleDuration(duration, estimate, factor = 3) {
  const d = Number(duration);
  if (!Number.isFinite(d) || d <= 0) return false;
  const e = Number(estimate);
  if (!Number.isFinite(e) || e <= 0) return true;   // nothing to compare against
  const f = Number.isFinite(factor) && factor > 1 ? factor : 3;
  return d <= e * f && d >= e / f;
}

/**
 * The speech seconds the bubble should pace by after a durationchange:
 * `duration` when plausible against the line's original `estimate`,
 * otherwise the `current` value unchanged.
 */
export function refineSpeechSeconds(current, duration, estimate, factor = 3) {
  return plausibleDuration(duration, estimate, factor) ? Number(duration) : current;
}
