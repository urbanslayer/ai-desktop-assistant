package dev.riko.companion.hub

import org.json.JSONArray
import org.json.JSONObject

/** Parsed hub objects — fields exactly as docs/API.md defines them. */

/** JSON double → Float, null unless finite and strictly inside (0, 1). */
internal fun org.json.JSONObject.optDoubleOrNull(key: String): Float? {
    if (this === JSONObject.NULL || !has(key) || isNull(key)) return null
    val o = opt(key)
    if (o === JSONObject.NULL) return null
    val d = when (o) {
        is Number -> o.toDouble()
        is String -> o.trim().toDoubleOrNull()
        else -> optDouble(key, Double.NaN)
    } ?: Double.NaN
    if (!d.isFinite() || d <= 0.0 || d >= 1.0) return null
    return d.toFloat()
}

data class Persona(
    val id: String,
    val name: String,
    val keywords: List<String>,
    val greeting: String,
    val voiceVersion: Int,
    /** A3: bump the avatar file → the pane re-downloads (docs/ANDROID.md). */
    val avatarVersion: Int = 0,
    /**
     * A7 (docs/ANDROID.md): the hub advertises `wakeword: {phrase, version}`
     * when a trained head exists; ABSENT (or malformed) means no head — the
     * persona keeps the text name gate. Missing-field-tolerant by contract.
     */
    val wakeword: WakewordMeta? = null,
) {
    companion object {
        fun from(o: JSONObject) = Persona(
            id = o.optString("id"),
            name = o.optString("name"),
            keywords = o.optJSONArray("keywords").toStringList(),
            greeting = o.optString("greeting"),
            voiceVersion = o.optInt("voice_version", 0),
            avatarVersion = o.optInt("avatar_version", 0),
            wakeword = o.optJSONObject("wakeword")?.let { w ->
                val phrase = w.optString("phrase")
                val version = w.optString("version")
                if (phrase.isNotEmpty() && version.isNotEmpty())
                    WakewordMeta(phrase, version, w.optDoubleOrNull("threshold"))
                else null
            },
        )
    }
}

/** A7: persona JSON `wakeword` advertisement (docs/ANDROID.md A7). A7b adds
 * `threshold` — the per-head detection threshold the trainer picked; absent
 * (or out of (0,1)) means the client uses its own configured threshold. */
data class WakewordMeta(val phrase: String, val version: String, val threshold: Float? = null)

data class StateSnapshot(
    val version: Int,
    val active: Persona,
    /** [{id, name}] summaries from the State object. */
    val personas: List<Pair<String, String>>,
    val lastMessageId: Long,
    val llmModel: String,
) {
    companion object {
        fun from(o: JSONObject): StateSnapshot {
            val list = mutableListOf<Pair<String, String>>()
            o.optJSONArray("personas")?.let { arr ->
                for (i in 0 until arr.length()) {
                    val p = arr.optJSONObject(i) ?: continue
                    list += p.optString("id") to p.optString("name")
                }
            }
            return StateSnapshot(
                version = o.optInt("version", 0),
                active = o.optJSONObject("active")?.let(Persona::from)
                    ?: Persona("", "", emptyList(), "", 0),
                personas = list,
                lastMessageId = o.optLong("last_message_id", 0),
                llmModel = o.optString("llm_model"),
            )
        }
    }
}

data class ChatResult(
    val reply: String,
    val speech: String,
    val persona: String,
    val switched: Boolean,
    val emotion: String,
    /** Root path like "/api/messages/42/audio", or null (docs/API.md). */
    val audioUrl: String?,
    val messageIds: List<Long>,
    val stateVersion: Int,
) {
    companion object {
        fun from(o: JSONObject) = ChatResult(
            reply = o.optString("reply"),
            speech = o.optString("speech"),
            persona = o.optString("persona"),
            switched = o.optBoolean("switched", false),
            emotion = o.optString("emotion"),
            audioUrl = if (o.isNull("audio_url")) null else o.optString("audio_url").ifEmpty { null },
            messageIds = o.optJSONArray("message_ids").toLongList(),
            stateVersion = o.optInt("state_version", 0),
        )
    }
}

/** One entry of GET /api/clients — enough to spot an embodied desktop. */
data class ClientInfo(
    val clientId: String,
    val name: String,
    val kind: String,
    val bodyActions: List<String>,
) {
    val embodied: Boolean get() = bodyActions.isNotEmpty()

    companion object {
        fun from(o: JSONObject) = ClientInfo(
            clientId = o.optString("client_id"),
            name = o.optString("name"),
            kind = o.optString("kind"),
            bodyActions = o.optJSONObject("body")?.optJSONArray("actions").toStringList()
                ?: emptyList(),
        )
    }
}

/** Raw events page (GET /api/events): the app reacts per `type`. */
data class EventsPage(val events: List<JSONObject>, val last: Long) {
    companion object {
        fun from(o: JSONObject): EventsPage {
            val out = mutableListOf<JSONObject>()
            o.optJSONArray("events")?.let { arr ->
                for (i in 0 until arr.length()) arr.optJSONObject(i)?.let(out::add)
            }
            return EventsPage(out, o.optLong("last", 0))
        }
    }
}

internal fun JSONArray?.toStringList(): List<String> {
    if (this == null) return emptyList()
    val out = mutableListOf<String>()
    for (i in 0 until length()) out += optString(i)
    return out
}

internal fun JSONArray?.toLongList(): List<Long> {
    if (this == null) return emptyList()
    val out = mutableListOf<Long>()
    for (i in 0 until length()) out += optLong(i)
    return out
}

/** A6: one of GET /api/timers (docs/API.md "Timers"). */
data class Timer(
    val id: Int,
    val label: String,
    val prompt: String,
    /** due_at epoch ms; 0 when the hub sent no parseable time. */
    val dueAtMs: Long,
    /** pending | firing | fired | cancelled | failed */
    val status: String,
) {
    companion object {
        fun from(o: JSONObject): Timer {
            val due = o.optString("due_at")
            val ms = try {
                java.time.Instant.parse(due).toEpochMilli()
            } catch (e: Exception) {
                0L
            }
            return Timer(
                id = o.optInt("id", 0),
                label = o.optString("label"),
                prompt = o.optString("prompt"),
                dueAtMs = ms,
                status = o.optString("status"),
            )
        }
    }
}

/** A6: GET /api/spotify/now-playing snapshot (docs/API.md "Spotify"). */
data class SpotifyNow(
    val playing: Boolean,
    val track: String,
    val artists: String,
    val artUrl: String,
    val device: String,
) {
    companion object {
        fun from(o: JSONObject) = SpotifyNow(
            playing = o.optBoolean("playing", false),
            track = o.optString("track"),
            artists = o.optString("artists"),
            artUrl = o.optString("art_url"),
            device = o.optString("device"),
        )
    }
}

/** A6: one item of GET /api/dashboard/ha/states (docs/API.md "Dashboard"). */
data class HaEntity(
    val entityId: String,
    val name: String,
    val domain: String,
    val state: String,
    val attrs: JSONObject,
) {
    companion object {
        fun from(o: JSONObject) = HaEntity(
            entityId = o.optString("entity_id"),
            name = o.optString("name"),
            domain = o.optString("domain").ifEmpty {
                o.optString("entity_id").substringBefore('.', "")
            },
            state = o.optString("state", "unknown"),
            attrs = o.optJSONObject("attrs") ?: JSONObject(),
        )
    }
}

/** A6: GET /api/dashboard/ha/status — never errors (docs/API.md). */
data class HaStatus(val configured: Boolean, val reachable: Boolean)

/**
 * Who speaks a timer turn (docs/ANDROID.md A1 rule): play it on the Show only
 * when `GET /api/clients` shows no embodied desktop online.
 */
fun shouldPlayTimerTurn(clients: List<ClientInfo>): Boolean =
    clients.none { it.kind == "desktop" && it.embodied }
