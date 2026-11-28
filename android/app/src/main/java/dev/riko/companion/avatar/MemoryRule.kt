package dev.riko.companion.avatar

/**
 * The A3 memory rule (docs/ANDROID.md "Avatar pane"). The old fixed rule —
 * "app + renderer PSS under 350 MB" — was wrong on the owner's 1 GB Echo Show 5:
 * Jahoda (60 MB VRM) runs live at app PSS ~337 MB, renderer RSS ~129 MB, system
 * MemAvailable ~208 MB, with no lmkd kills. Absolute PSS says nothing about
 * whether the device is actually struggling, so the pane stays LIVE and only
 * steps down when the system itself is under sustained pressure:
 *
 *   (a) the WebView renderer process has died twice — the page is gone anyway;
 *   (b) MemAvailable (ActivityManager.MemoryInfo.availMem, or /proc/meminfo)
 *       below [LOW_AVAILABLE_KB] for [SUSTAIN_MS] continuously;
 *   (c) ActivityManager.MemoryInfo.lowMemory true for [SUSTAIN_MS] continuously.
 *
 * Samples arrive every 5 s from the pane; the rule is a pure function over the
 * series so it can be unit-tested without Android.
 */
object MemoryRule {

    /** Below this much available memory the device is in trouble (kB). */
    const val LOW_AVAILABLE_KB = 120_000L

    /** Pressure must hold this long before we fall back (ms). */
    const val SUSTAIN_MS = 30_000L

    /** Two renderer deaths: stop trying. */
    const val MAX_RENDERER_DEATHS = 2

    /** One 5 s sample. [availableKb] is system-wide free memory, -1 if unreadable. */
    data class Sample(
        val atMs: Long,
        val availableKb: Long,
        val lowMemoryFlag: Boolean,
    )

    /** Why the pane stepped down, with the measured numbers for Settings. */
    sealed class Verdict {
        object Live : Verdict()
        data class Fallback(val reason: String) : Verdict()
    }

    /**
     * Decision over [samples] (time-ordered, taken while the page is live).
     * Gaps of more than [MAX_GAP_MS] between two pressure samples break the
     * streak: a sample series with a hole in it proves nothing about the
     * pressure being continuous.
     */
    fun decide(samples: List<Sample>, rendererDeaths: Int): Verdict {
        if (rendererDeaths >= MAX_RENDERER_DEATHS) {
            return Verdict.Fallback(
                "her avatar viewer crashed $rendererDeaths times on this device",
            )
        }
        val low = samples.filter { it.availableKb in 0 until LOW_AVAILABLE_KB }
        sustained(low, "memory available under ${LOW_AVAILABLE_KB / 1000} MB")?.let {
            return Verdict.Fallback(it)
        }
        val flagged = samples.filter { it.lowMemoryFlag }
        sustained(flagged, "the system reported low memory")?.let {
            return Verdict.Fallback(it)
        }
        return Verdict.Live
    }

    /** Longest run of consecutive samples spanning at least [SUSTAIN_MS]. */
    private fun sustained(pressure: List<Sample>, label: String): String? {
        if (pressure.size < 2) return null
        var start = pressure.first().atMs
        var prev = start
        for (s in pressure.drop(1)) {
            if (s.atMs - prev > MAX_GAP_MS) start = s.atMs
            prev = s.atMs
            if (prev - start >= SUSTAIN_MS) {
                return "$label for ${(prev - start) / 1000} s (lowest available " +
                    "${lowestKb(pressure)} MB)"
            }
        }
        return null
    }

    private fun lowestKb(samples: List<Sample>): Long {
        val k = samples.filter { it.availableKb >= 0 }.minOfOrNull { it.availableKb }
        return if (k == null) -1 else k / 1000
    }

    /** Samples land every 5 s; anything past 3x that is a hole, not a streak. */
    private const val MAX_GAP_MS = 15_000L
}
