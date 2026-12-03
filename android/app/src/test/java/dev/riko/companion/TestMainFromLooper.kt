package dev.riko.companion

import android.os.Handler
import android.os.Looper
import kotlin.coroutines.CoroutineContext
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.test.resetMain
import kotlinx.coroutines.test.setMain

/**
 * Test-only `Dispatchers.Main`: the `kotlinx-coroutines-test` artifact on the
 * unit-test classpath installs its own `TestMainDispatcher` factory, and every
 * read of `Dispatchers.Main` through it throws `IllegalStateException` unless
 * [setMain] was called first. Page coroutines (`FramePage.start`, dashboard
 * and playlists loops) hit that during view attach inside a Robolectric layout
 * pass; the exception is swallowed by the view root, which then retries the
 * traversal forever (the pager never settles). A Handler-backed dispatcher
 * routes coroutines onto the very looper the test pumps with `shadowOf(...)`
 * (same idea as [dev.riko.companion.pages.frame.FramePageThreadingTest]).
 * Call [install] before `buildActivity(...).setup()` and [uninstall] in
 * `@After`.
 */
object TestMainFromLooper {
    fun install() = Dispatchers.setMain(Dispatcher())

    fun uninstall() = Dispatchers.resetMain()

    private class Dispatcher : CoroutineDispatcher() {
        // Fresh Handler per instance: Robolectric builds a new main Looper per
        // test sandbox, so a cached one would post into the previous test.
        private val handler = Handler(Looper.getMainLooper())

        override fun isDispatchNeeded(context: CoroutineContext) =
            Looper.myLooper() != Looper.getMainLooper()

        override fun dispatch(context: CoroutineContext, block: Runnable) {
            handler.post(block)
        }

        override fun toString() = "TestMainFromLooper"
    }
}
