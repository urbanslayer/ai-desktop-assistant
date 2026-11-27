package dev.riko.companion

import dev.riko.companion.hub.HubClient
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Test

/**
 * Opt-in cross-system probe (skipped by default). Run via
 * android/scripts/cross_system_probe.sh, which starts a REAL scratch hub from
 * this worktree and passes -PcrossSystem=true -PprobeUrl=… -PprobeKey=….
 * Drives the app's actual HubClient: health → state → personas →
 * register/heartbeat/delete → one POST /api/chat → one events poll.
 */
class CrossSystemProbeTest {

    @Test
    fun live_hub_round_trip() {
        val url = System.getProperty("riko.probe.url", "")
        assumeTrue("cross-system probe not enabled (-PcrossSystem=true)", url.isNotEmpty())
        val client = HubClient(url) { System.getProperty("riko.probe.key", "") }

        assertTrue("health", client.health())
        println("[probe] health ok")

        val state = client.state()
        assertTrue("state version", state.version >= 1)
        assertTrue("active persona", state.active.id.isNotEmpty())
        println("[probe] state v${state.version} active=${state.active.id} personas=${state.personas.size}")

        val personas = client.personas()
        assertTrue("personas list", personas.isNotEmpty())
        assertTrue(
            "state/persona lists agree",
            personas.map { it.id }.toSet() == state.personas.map { it.first }.toSet(),
        )

        val id = "android-probe"
        val heartbeat = client.register(id, "Probe")
        assertTrue("heartbeat cadence", heartbeat > 0)
        client.heartbeat(id)
        val online = client.clients()
        assertTrue("registered client is online", online.any { it.clientId == id })
        println("[probe] register/heartbeat ok (cadence ${heartbeat}s)")

        val chat = client.chat("Hello from the Android probe. Reply with one short sentence.", voice = true)
        assertTrue("reply not empty", chat.reply.isNotBlank())
        println("[probe] chat ok: \"${chat.reply.take(60)}…\" state_v=${chat.stateVersion}")

        // Our chat turn must have produced events; `wait=1` returns fast.
        val page = client.events(after = 0, waitSeconds = 1)
        assertTrue("events produced by the chat", page.events.isNotEmpty())
        assertTrue("event cursor", page.last >= 1)
        println("[probe] events ok: ${page.events.size} events, last=${page.last}")

        if (chat.audioUrl != null) {
            val audio = client.fetchAudio(chat.audioUrl!!)
            assertTrue("audio bytes", audio.size > 44)
            println("[probe] audio ok: ${audio.size} bytes")
        } else {
            println("[probe] no audio_url (TTS off on the probe hub) — fine")
        }

        val greeting = client.greetingAudio(state.active.id, state.active.voiceVersion)
        if (greeting != null) {
            assertTrue("greeting audio bytes", greeting.size > 44)
            println("[probe] greeting audio ok: ${greeting.size} bytes")
        } else {
            println("[probe] greeting audio null (TTS off on the probe hub) — fine")
        }

        client.unregister(id)
        assertTrue("unregistered", client.clients().none { it.clientId == id })
        assertEquals("client id pattern", true, Regex("^android-[0-9a-f]{8}$").matches("android-0123abcd"))
        println("[probe] unregister ok — full round trip passed")
    }
}
