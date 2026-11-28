package dev.riko.companion.listen

import dev.riko.companion.asr.AsrClient

/**
 * Evidence-based noise filter for VAD segments — the port of
 * riko/asr.py vad_noise_reason. NO phrase blocklist ("Thank you." is a real
 * sentence): a segment is dropped only when the numbers say nobody spoke.
 */
object NoiseFilter {

    // riko/asr.py — same constants, same decisions.
    const val NO_SPEECH_PROB_MAX = 0.6        // above: Whisper says non-speech
    const val AVG_LOGPROB_MIN = -1.0          // below: it was guessing words
    const val COMPRESSION_RATIO_MAX = 2.4     // above: rambly filler shape
    const val SILERO_MIN_MEAN_PROB = 0.6      // with metrics: drop below this
    const val SILERO_FALLBACK_MIN_MEAN_PROB = 0.7  // without metrics: stricter
    const val FALLBACK_MIN_VOICED_SECONDS = 0.4

    /**
     * Why this VAD segment is noise (reason string) or null = accept.
     * segments = the ASR's verbose_json evidence (empty list = an old server
     * without metrics → Silero alone must vouch, strictly).
     */
    fun reason(
        text: String?,
        segments: List<AsrClient.Segment>,
        voicedSeconds: Double,
        meanProb: Double,
    ): String? {
        TranscriptFilter.emptyReason(text)?.let { return it }
        // asr.py _segments_evidence: a segment missing any field is skipped
        val usable = segments.filter {
            it.noSpeechProb != null && it.avgLogprob != null && it.compressionRatio != null
        }
        if (usable.isNotEmpty()) {
            if (usable.all {
                    (it.noSpeechProb ?: 0.0) > NO_SPEECH_PROB_MAX &&
                        (it.avgLogprob ?: 0.0) < AVG_LOGPROB_MIN
                }
            ) return "whisper says non-speech"
            if (usable.any { (it.compressionRatio ?: 0.0) > COMPRESSION_RATIO_MAX }) {
                return "rambly repetition (compression ratio)"
            }
            if (meanProb != 0.0 && meanProb < SILERO_MIN_MEAN_PROB) {
                return "weak silero evidence (mean prob %.2f)".format(meanProb)
            }
            return null
        }
        // No Whisper metrics: trust Silero alone, but strictly.
        return if (voicedSeconds >= FALLBACK_MIN_VOICED_SECONDS &&
            meanProb >= SILERO_FALLBACK_MIN_MEAN_PROB
        ) {
            null
        } else {
            "no whisper metrics; weak silero evidence (%.2fs voiced @ mean prob %.2f)"
                .format(voicedSeconds, meanProb)
        }
    }
}
