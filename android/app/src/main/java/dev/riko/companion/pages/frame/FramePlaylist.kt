package dev.riko.companion.pages.frame

/**
 * PhotoFrame's playlist semantics (pure, unit-tested): shuffle = random order
 * with no repeats until the whole list has been shown, then reshuffle; no
 * shuffle = case-insensitive name order, sequential.
 */
class FramePlaylist(refs: List<PhotoRef>, private val shuffle: Boolean) {

    private var order: List<PhotoRef> = order(refs, shuffle)
    private var cursor = 0

    val size: Int get() = order.size

    fun isEmpty(): Boolean = order.isEmpty()

    /** Next photo to show, or null for an empty playlist. */
    fun next(): PhotoRef? {
        if (order.isEmpty()) return null
        val ref = order[cursor]
        cursor = (cursor + 1) % order.size
        return ref
    }

    /** Called on re-scan: pick up new files, restart the cycle (PhotoFrame behavior). */
    fun replace(refs: List<PhotoRef>) {
        order = order(refs, shuffle)
        cursor = 0
    }

    companion object {
        fun order(refs: List<PhotoRef>, shuffle: Boolean): List<PhotoRef> =
            if (shuffle) refs.shuffled() else refs.sortedBy { it.name.lowercase() }
    }
}
