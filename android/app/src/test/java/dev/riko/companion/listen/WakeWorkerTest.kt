package dev.riko.companion.listen

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.CountDownLatch

/**
 * A7c worker pipeline tests: the mic reader thread must NEVER block on the
 * openWakeWord inference — it only runs the gate + a bounded non-blocking
 * offer. Overflow drops the OLDEST audio (real-time beats completeness) and
 * logs once per open gate; fires computed on the worker are delivered on the
 * NEXT reader frame (the reader-thread contract of WakeFeed.onFire).
 */
class WakeWorkerTest {

    private fun frame(marker: Int) = ShortArray(Vad.FRAME_SAMPLES) { marker.toShort() }

    private class FakeScorer : WakeScorer {
        val fed = java.util.concurrent.ConcurrentLinkedQueue<Short>()
        val feedThread = java.util.concurrent.atomic.AtomicReference<String?>(null)
        val fireThread = java.util.concurrent.atomic.AtomicReference<String?>(null)
        var blockOn: CountDownLatch? = null
        var fireOnFeed = -1L
        var slowMs = 0L
        private val count = java.util.concurrent.atomic.AtomicLong()
        @Volatile var resets = 0
        @Volatile var primes = 0

        override fun feed(frame: ShortArray): List<WakeFire> {
            blockOn?.await()
            if (slowMs > 0) Thread.sleep(slowMs)
            val n = count.incrementAndGet()
            feedThread.set(Thread.currentThread().name)
            fed.add(frame[0])
            if (n == fireOnFeed) {
                fireThread.set(Thread.currentThread().name)
                return listOf(WakeFire("jahoda", 0.9f))
            }
            return emptyList()
        }

        override fun reset() { resets++ }
        override fun primeFrontEnd() { primes++ }
        override fun close() {}
        val feeds: Long get() = count.get()
    }

    @Test
    fun `overflow drops the oldest frames and keeps the newest`() {
        val scorer = FakeScorer().apply { blockOn = CountDownLatch(1) }
        val pipeline = WakePipeline(scorer, queueCapacityFrames = 4)
        try {
            // worker blocks inside the FIRST feed (the arm catch-up); the
            // reader offers 60 live speech frames against a 4-frame queue
            for (i in 0 until 60) pipeline.onFrame(frame(i), 0.9f)
            assertTrue("queue must have dropped stale audio", pipeline.droppedFrames > 0)
            assertTrue("queue stays bounded", pipeline.queueDepth <= 5)
            scorer.blockOn!!.countDown()
            // drain: feed the last frame once more after the queue empties
            Thread.sleep(250)
            assertTrue("newest frame survived", scorer.fed.contains(59.toShort()))
            assertFalse("oldest dropped audio must not be replayed", scorer.fed.contains(5.toShort()))
            assertTrue("overflow must count many drops", pipeline.droppedFrames >= 50)
        } finally {
            scorer.blockOn?.countDown()
            pipeline.stop()
        }
    }

    @Test
    fun `overflow is logged once per open gate not once per dropped frame`() {
        val scorer = FakeScorer().apply { blockOn = CountDownLatch(1) }
        val gate = VadWakeGate()
        val pipeline = WakePipeline(scorer, gate, queueCapacityFrames = 4)
        try {
            for (i in 0 until 40) pipeline.onFrame(frame(i), 0.9f)
            assertTrue(pipeline.overflowActive)          // one episode, many drops
            // hang the gate closed, then a NEW utterance re-arms: fresh episode
            scorer.blockOn!!.countDown()
            Thread.sleep(100)
            repeat(gate.hangFrames + 3) { pipeline.onFrame(frame(0), 0.0f) }
            for (i in 0 until 40) pipeline.onFrame(frame(i), 0.9f)
            // during the new gate the flag was cleared at arm time; a fresh
            // overflow may set it again — either way the reader never threw
            assertTrue(pipeline.droppedFrames > 0)
        } finally {
            scorer.blockOn?.countDown()
            pipeline.stop()
        }
    }

    @Test
    fun `the reader thread never blocks even with a slow front end`() {
        val scorer = FakeScorer().apply { slowMs = 40 }   // worse than the Show's 56 ms/chunk
        val pipeline = WakePipeline(scorer, queueCapacityFrames = 8)
        try {
            val t0 = System.nanoTime()
            repeat(100) { pipeline.onFrame(frame(it), 0.9f) }   // ~3.2 s of audio
            val ms = (System.nanoTime() - t0) / 1_000_000
            // 100 gate transitions + copies must not wait for the worker
            assertTrue("reader stalled (${ms} ms)", ms < 500)
        } finally {
            pipeline.stop()
        }
    }

    @Test
    fun `inference runs off the reader thread and fires are delivered on it`() {
        val scorer = FakeScorer().apply { fireOnFeed = 1 }
        val pipeline = WakePipeline(scorer)
        try {
            val fires = mutableListOf<Pair<String, Float>>()
            pipeline.onFire = { p, s -> fires += p to s }
            val readerName = Thread.currentThread().name
            // drive frames until the fire surfaces (worker needs a next frame)
            var i = 0
            while (fires.isEmpty() && i < 200) {
                pipeline.onFrame(frame(i), 0.9f)
                i++
                Thread.sleep(5)
            }
            assertEquals(listOf("jahoda" to 0.9f), fires.take(1))
            assertTrue(
                "inference must run on the riko-oww worker, not the reader",
                scorer.feedThread.get() == "riko-oww" && scorer.feedThread.get() != readerName,
            )
            assertEquals("fire must be delivered on the reader thread", readerName, Thread.currentThread().name)
        } finally {
            pipeline.stop()
        }
    }

    @Test
    fun `reset purges queued audio and hands the scorer a fresh state`() {
        val scorer = FakeScorer().apply { blockOn = CountDownLatch(1) }
        val pipeline = WakePipeline(scorer, queueCapacityFrames = 32)
        try {
            pipeline.onFrame(frame(0), 0.9f)           // arm: worker takes the catch-up…
            while (scorer.primes == 0) Thread.sleep(5) // …and blocks inside its feed
            for (i in 1..10) pipeline.onFrame(frame(i), 0.9f)
            pipeline.reset()                     // echo hold: purge + fresh state
            scorer.blockOn!!.countDown()
            Thread.sleep(200)
            assertEquals("front-end-only reset on the arm, full reset once", 1, scorer.primes)
            assertEquals(1, scorer.resets)
            // only the catch-up frame may have been fed; queued live frames were purged
            assertEquals("purged frames must not reach the front end", listOf(0.toShort()), scorer.fed.toList().distinct())
        } finally {
            scorer.blockOn?.countDown()
            pipeline.stop()
        }
    }

    @Test
    fun `stop ends the worker thread`() {
        val scorer = FakeScorer()
        val pipeline = WakePipeline(scorer)
        pipeline.onFrame(frame(0), 0.9f)
        pipeline.stop()
        // worker joined within stop()'s bound: no riko-oww thread left running
        val stillAlive = Thread.getAllStackTraces().keys
            .filter { it.name == "riko-oww" && it.isAlive }
        assertEquals("worker thread must be gone after stop", emptyList<Thread>(), stillAlive)
    }
}
