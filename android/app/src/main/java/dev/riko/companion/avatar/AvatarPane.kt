package dev.riko.companion.avatar

import android.annotation.SuppressLint
import android.app.ActivityManager
import android.content.Context
import android.graphics.BitmapFactory
import android.graphics.Color
import android.os.Build
import android.os.Debug
import android.os.Handler
import android.os.Looper
import android.util.Base64
import android.util.Log
import android.view.View
import android.view.ViewGroup
import android.webkit.ConsoleMessage
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.ImageView
import dev.riko.companion.Riko
import dev.riko.companion.hub.HubClient
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.Executors

/**
 * The A3 avatar pane (docs/ANDROID.md "Avatar pane"): the shared client page
 * (`client/index.html`, copied into the APK assets at build time) in the
 * app's ONE WebView, served by [ViewerServer] in Android low-memory mode.
 *
 * Fallback ladder (the page dies, the kiosk doesn't): LIVE → a still
 * portrait the page rendered once per persona (POST /control/snapshot) →
 * the persona-name panel → the same with a reason line in Settings > Avatar.
 * A WebView renderer crash (onRenderProcessGone) recreates the WebView once,
 * then falls back.
 */
open class AvatarPane(
    private val context: Context,
    private val views: Views,
    private val bridge: Bridge,
) : ViewerHost {

    class Views(
        val paneRoot: View,
        val namePanel: View,
        val nameLabel: android.widget.TextView,
        val portrait: ImageView,
        val webHost: FrameLayout,
    )

    interface Bridge {
        fun hubConfigured(): Boolean
        fun hub(): HubClient

        /** The page reported its gesture library (POST /control/body-capabilities). */
        fun onBodyChanged(actions: List<String>, expressions: List<String>)

        /** Her chat input box inside the pane: POST /say. */
        fun onSayFromPage(text: String)
    }

    enum class State { OFF, LOADING, LIVE, PORTRAIT, NAME }

    /** A7d: every pane-state transition lands in the rolling diag log. */
    @Volatile
    var state = State.OFF
        private set(value) {
            val old = field
            if (old != value) {
                field = value
                dev.riko.companion.core.Diag.event("pane", "state $old -> $value")
            }
        }

    @Volatile
    var reportedActions: List<String>? = null
        private set

    @Volatile
    var reportedExpressions: List<String>? = null
        private set

    @Volatile
    var personaId = ""
        private set

    @Volatile
    var personaVersion = ""
        private set

    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor {
        Thread(it, "RikoAvatar").apply { isDaemon = true }
    }
    private val avatarDir = File(context.filesDir, "avatars").apply { mkdirs() }
    private val audioDir = File(context.filesDir, "avatar_audio").apply { mkdirs() }
    private val portraitDir = File(context.filesDir, "portraits").apply { mkdirs() }
    private val store = AvatarStore(avatarDir) { id, etag, dest ->
        val f = bridge.hub().fetchPersonaAvatar(id, etag, dest)
        if (f.notModified) AvatarStore.Fetch.NotModified
        else AvatarStore.Fetch.Changed(f.etag)
    }

    @Volatile
    private var avatarFile: File? = null

    private var server: ViewerServer? = null
    private var web: WebView? = null
    private var lastSide = ""
    private var recreated = false
    private var pageLoadedFor: String? = null

    private val watchdog = Runnable {
        if (state == State.LOADING) {
            fallback("Her avatar did not load on this device in time.")
        }
    }

    // ── lifecycle driven by KioskActivity ───────────────────

    /** Pane side changed / first layout (main thread). `off` tears everything down. */
    fun onSideChanged(side: String) {
        if (side == lastSide) return
        lastSide = side
        if (side == AppOff) {
            state = State.OFF
            destroyWebView()
            server?.stop()
            server = null
            pageLoadedFor = null
            Riko.settings.avatarStatus = ""
            return
        }
        start()
    }

    /** Persona (id, avatar_version) from the hub state — reloads on change. */
    fun setPersona(id: String, version: String, name: String) {
        if (id.isEmpty()) return
        val changed = id != personaId || version != personaVersion
        personaId = id
        personaVersion = version
        personaName = name
        if (!changed) return
        avatarFile = null // /avatar.vrm answers 503 until the new file is cached
        if (lastSide == AppOff || lastSide.isEmpty()) return
        if (state == State.OFF) {
            start()
            return
        }
        io.execute { loadAvatarThenNotify(fresh = false) }
    }

    private var personaName = ""

    private fun start() {
        if (lastSide == AppOff || lastSide.isEmpty()) return
        if (state != State.OFF) return // already running; persona events handle swaps
        if (personaId.isEmpty() || !bridge.hubConfigured()) {
            showName("Connect to the hub to see her.")
            return
        }
        ensureServer()
        state = State.LOADING
        if (personaName.isNotEmpty()) views.nameLabel.text = personaName
        main.removeCallbacks(watchdog)
        main.postDelayed(watchdog, LOAD_TIMEOUT_MS)
        io.execute { loadAvatarThenNotify(fresh = true) }
    }

    /** IO thread: make sure this persona's VRM is cached, then act on main. */
    private fun loadAvatarThenNotify(fresh: Boolean) {
        val id = personaId
        val version = personaVersion
        if (id.isEmpty()) return
        val file = try {
            store.ensure(id, version)
        } catch (e: Exception) {
            Log.w(TAG, "avatar download failed: ${e.message}")
            main.post {
                if (state == State.LOADING || state == State.LIVE) {
                    fallback("Her model couldn't be downloaded from the hub.")
                }
            }
            return
        }
        avatarFile = file
        main.post {
            when (state) {
                // page still in its own "Waiting for her avatar…" retry loop
                State.LOADING -> if (fresh && web == null) loadPage()
                State.LIVE -> pushPersonaEvent()
                State.PORTRAIT, State.NAME -> {
                    ensureServer()
                    state = State.LOADING
                    main.removeCallbacks(watchdog)
                    main.postDelayed(watchdog, LOAD_TIMEOUT_MS)
                    loadPage()
                }
                else -> Unit
            }
        }
    }

    fun release() {
        main.removeCallbacks(watchdog)
        destroyWebView()
        server?.stop()
        server = null
        io.shutdownNow()
        state = State.OFF
        lastSide = ""
    }

    private fun ensureServer() {
        if (server == null) server = ViewerServer(this).also { it.start() }
    }

    // ── voice routing through the page (lip-sync, docs/ANDROID.md A3) ──

    fun pageVoiceReady(): Boolean =
        state == State.LIVE && server?.pageVoiceReady() == true

    /**
     * TL1 (owner: no way to stop her talking): cut the clip the page is
     * playing right now — pushes the page's `voice:stop` command (the bubble
     * hides too) and reports `/done "stopped"`, so the waiting [speak] call
     * returns and busy/bubble release on the normal terminal path.
     */
    fun stopClip() {
        server?.stopClip()
    }

    /** TL1: true while a [speak] call has a clip in flight on the page. */
    fun isClipPlaying(): Boolean =
        state == State.LIVE && server?.clipInFlight() == true

    /** Block (IO thread) until the page's voice gate opens or the pane died. */
    fun awaitVoiceReady(timeoutMs: Long): Boolean {
        val deadline = System.currentTimeMillis() + timeoutMs
        while (System.currentTimeMillis() < deadline) {
            if (pageVoiceReady()) return true
            if (state == State.PORTRAIT || state == State.NAME || state == State.OFF) return false
            Thread.sleep(200)
        }
        return false
    }

    /**
     * Speak through the page exactly like the desktop viewer.play: bubble +
     * emotion + reply actions on the same /next answer as the clip, then
     * wait for the page's /done report. Null = the page can't speak now
     * (caller falls back to the app's own MediaPlayer).
     * UX1: `showText=false` (Settings > Avatar > Speech bubble off) sends
     * the clip with `show_text:false` — the page plays her voice and shows
     * no bubble.
     */
    fun speak(
        file: File,
        text: String,
        emotion: String,
        actions: JSONArray?,
        showText: Boolean = true,
    ): String? {
        if (!pageVoiceReady()) return null
        val s = server ?: return null
        val seconds = WavInfo.seconds(file)
        val name = "clip-${System.currentTimeMillis()}-${sanitize(personaId)}.wav"
        return try {
            file.copyTo(File(audioDir, name), overwrite = true)
            pruneClips()
            s.pushEvent(
                JSONObject()
                    .put("type", "say")
                    .put("text", text)
                    .put("seconds", seconds)
                    .put("emotion", emotion.ifEmpty { "neutral" })
                    .put("actions", actions ?: JSONArray())
                    .put("show_text", showText),
            )
            s.playClip("audio/$name?v=${System.nanoTime()}", ((seconds + 10.0) * 1000).toLong())
        } catch (e: Exception) {
            Log.w(TAG, "page speech failed: ${e.message}")
            null
        } finally {
            runCatching { File(audioDir, name).delete() }
        }
    }

    /**
     * UX1: a reply/greeting line with NO audio while the pane is LIVE: push
     * it as a clip-less say so the page's own bubble shows it (the strip
     * bubble stays silent — one bubble only). The page times the hide on the
     * text length in Android mode (docs/ANDROID.md bubble rules).
     */
    fun pushSayText(text: String, emotion: String = "neutral") {
        if (text.isEmpty()) return
        server?.pushEvent(
            JSONObject()
                .put("type", "say")
                .put("text", text)
                .put("seconds", 0)
                .put("emotion", emotion.ifEmpty { "neutral" })
                .put("actions", JSONArray())
                .put("text_only", true)
                .put("show_text", true),
        )
    }

    fun pushHeard(text: String) {
        server?.pushEvent(JSONObject().put("type", "heard").put("text", text))
    }

    open fun pushStatus(stateName: String) {
        server?.pushEvent(JSONObject().put("type", "status").put("state", stateName))
    }

    // ── MA6b dance (docs/DANCE.md, docs/MUSIC_ASSISTANT.md "MA6") ──
    // The app decides "her own MA player is playing" (music.ShowDance) and
    // sends the page the desktop's command, `dance:state {"on","bpm"}`; the
    // page (client/js/dance.js) does the rest: gentle while she talks or
    // listens, yields to gestures, ~1 s fade out. The latest verdict is
    // re-sent whenever a page comes up (first load, persona reload,
    // renderer recreate), so a page opened mid-song starts dancing.

    @Volatile
    private var danceVerdict: dev.riko.companion.music.ShowDance.Verdict? = null

    @Volatile
    private var dancePage: JSONObject? = null

    @Volatile
    private var danceUpdatedMs = 0L

    /** Main or any thread: remember + forward the dance verdict to the page. */
    fun setDance(v: dev.riko.companion.music.ShowDance.Verdict) {
        danceVerdict = v
        danceUpdatedMs = System.currentTimeMillis()
        // one line per CHANGE only (ShowDance emits on change)
        Log.i(TAG, "[dance] verdict on=${v.on} bpm=${v.bpm} reason=${v.reason}")
        pushDanceCommand()
    }

    private fun pushDanceCommand() {
        val v = danceVerdict ?: return
        server?.pushEvent(JSONObject().put("type", "command").put("cmd", v.command()))
    }

    override fun danceStateJson(): JSONObject {
        val v = danceVerdict
        return JSONObject()
            .put("updated", if (danceUpdatedMs > 0) danceUpdatedMs / 1000.0 else JSONObject.NULL)
            .put("page", dancePage ?: JSONObject.NULL)
            .put(
                "verdict",
                if (v == null) JSONObject.NULL
                else JSONObject().put("on", v.on).put("bpm", v.bpm).put("reason", v.reason),
            )
    }

    private fun pushPersonaEvent() {
        server?.pushEvent(
            JSONObject()
                .put("type", "persona")
                .put("id", personaId)
                .put("avatar_version", personaVersion),
        )
    }

    private fun pruneClips() {
        val clips = audioDir.listFiles { f -> f.name.startsWith("clip-") } ?: return
        clips.sortedByDescending { it.lastModified() }.drop(12).forEach { it.delete() }
    }

    // ── WebView + fallback ladder ────────────────────────────

    @SuppressLint("SetJavaScriptEnabled")
    private fun createWebView() {
        if (web != null) return
        web = WebView(context).apply {
            layoutParams = FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT,
            )
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            @Suppress("DEPRECATION")
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O_MR1) {
                settings.mediaPlaybackRequiresUserGesture = false
            }
            settings.cacheMode = WebSettings.LOAD_NO_CACHE
            setBackgroundColor(Color.TRANSPARENT) // the pane's frame drawable shows around her
            webViewClient = object : WebViewClient() {
                override fun onReceivedError(
                    view: WebView,
                    req: WebResourceRequest,
                    error: WebResourceError,
                ) {
                    Log.w(TAG, "page load error ${error.errorCode} ${error.description} ${req.url}")
                }

                override fun onReceivedHttpError(
                    view: WebView,
                    req: WebResourceRequest,
                    resp: WebResourceResponse,
                ) {
                    Log.w(TAG, "page http ${resp.statusCode} ${req.url}")
                }

                override fun onRenderProcessGone(
                    view: WebView,
                    detail: RenderProcessGoneDetail,
                ): Boolean {
                    Log.w(TAG, "WebView renderer gone (crash=${detail.didCrash()})")
                    main.post { handleRendererGone() }
                    return true // we handle it — do NOT let the system kill the app
                }
            }
            webChromeClient = object : WebChromeClient() {
                override fun onConsoleMessage(msg: ConsoleMessage): Boolean {
                    Log.i("Riko.page", "${msg.message()} [${msg.messageLevel()}] ${msg.sourceId()}:${msg.lineNumber()}")
                    return true
                }
            }
        }
        views.webHost.addView(web)
        views.webHost.visibility = View.VISIBLE
        views.namePanel.visibility = View.GONE
        views.portrait.visibility = View.GONE
    }

    private fun loadPage() {
        val s = server ?: return
        createWebView()
        val key = "$personaId:$personaVersion"
        if (key != pageLoadedFor) {
            // fresh persona: a new run, count renderer deaths from zero
            rendererDeaths = 0
        }
        pageLoadedFor = key
        Log.i(TAG, "loading pane page (vrm=${avatarFile?.name ?: "pending"})")
        web?.loadUrl(s.pageUrl())
    }

    private fun handleRendererGone() {
        rendererDeaths++
        destroyWebView()
        if (!recreated) {
            recreated = true
            state = State.LOADING
            main.removeCallbacks(watchdog)
            main.postDelayed(watchdog, LOAD_TIMEOUT_MS)
            loadPage()
        } else {
            // Rule (a): two renderer deaths — the page is not viable here.
            fallback(MemoryRule.decide(emptyList(), rendererDeaths).let {
                (it as? MemoryRule.Verdict.Fallback)?.reason
                    ?: "her avatar viewer crashed on this device"
            })
        }
    }

    private fun destroyWebView() {
        main.removeCallbacks(memSampler)
        web?.let { w ->
            runCatching { w.stopLoading() }
            views.webHost.removeView(w)
            runCatching { w.destroy() }
        }
        web = null
        views.webHost.visibility = View.GONE
    }

    /** Fallback: still portrait for this persona, else the name panel. */
    // ── memory rule (docs/ANDROID.md A3 device gate) ───────────────────────
    // While the page is live, sample system memory every 5 s and let
    // [MemoryRule] decide: stay live unless the renderer died twice or the
    // device is under sustained pressure (available < 120 MB, or the
    // lowMemory flag, for 30 s). The old fixed 350 MB PSS gate measured the
    // wrong thing — Jahoda runs fine above it. Renderer PSS is not readable
    // from the app (isolated uid); the sweep takes it from adb dumpsys.
    private val memSamples = ArrayDeque<MemoryRule.Sample>()
    @Volatile private var rendererDeaths = 0

    private val memSampler = object : Runnable {
        override fun run() {
            if (state != State.LIVE) return
            sampleMemory()
            main.postDelayed(this, MEMORY_SAMPLE_INTERVAL_MS)
        }
    }

    private fun sampleMemory() {
        val am = context.getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager
        val mi = ActivityManager.MemoryInfo()
        am.getMemoryInfo(mi)
        val availableKb = runCatching { mi.availMem / 1024 }.getOrDefault(-1L)
        val ownPssKb = runCatching {
            val d = Debug.MemoryInfo()
            Debug.getMemoryInfo(d)
            d.totalPss.toLong()
        }.getOrDefault(-1L)
        memSamples.addLast(MemoryRule.Sample(nowMs(), availableKb, mi.lowMemory))
        while (memSamples.size > MEMORY_SAMPLE_KEEP) memSamples.removeFirst()
        Log.i(TAG, "memory sample: app_pss=${kbToMb(ownPssKb)}MB " +
            "available=${kbToMb(availableKb)}MB lowMemory=${mi.lowMemory} " +
            "rendererDeaths=$rendererDeaths")
        when (val v = MemoryRule.decide(memSamples.toList(), rendererDeaths)) {
            is MemoryRule.Verdict.Fallback -> fallback(v.reason)
            MemoryRule.Verdict.Live -> Unit
        }
    }

    private fun nowMs(): Long = android.os.SystemClock.elapsedRealtime()

    private fun kbToMb(kb: Long): Long = if (kb < 0) -1 else kb / 1024

    private fun fallback(reason: String) {
        main.post {
            if (state == State.OFF) return@post
            main.removeCallbacks(memSampler)
            destroyWebView()
            val shot = portraitFileFor(personaId)
            val bitmap = if (shot.isFile) BitmapFactory.decodeFile(shot.absolutePath) else null
            if (bitmap != null) {
                state = State.PORTRAIT
                views.portrait.setImageBitmap(bitmap)
                views.portrait.visibility = View.VISIBLE
                views.namePanel.visibility = View.GONE
            } else {
                state = State.NAME
                showName(reason)
            }
            Riko.settings.avatarStatus = reason
            Log.i(TAG, "avatar pane fallback: $reason")
        }
    }

    private fun showName(reason: String) {
        state = State.NAME
        views.portrait.visibility = View.GONE
        views.namePanel.visibility = View.VISIBLE
        views.nameLabel.text = personaName.ifEmpty { reason }
    }

    fun portraitFileFor(id: String): File =
        File(portraitDir, "portrait-${sanitize(id)}.png")

    /** Test seam (KioskVoiceRoutingTest): enter a state, optionally attach a
     *  running server — without building a WebView. */
    internal fun attachForTest(newState: State, testServer: ViewerServer? = null) {
        state = newState
        if (testServer != null) server = testServer
    }

    private fun sanitize(s: String): String = s.replace(Regex("[^A-Za-z0-9._-]"), "_")

    // ── ViewerHost (called on ViewerServer worker threads) ──

    override fun readStatic(path: String): ByteArray? = try {
        context.assets.open("page/$path").use { it.readBytes() }
    } catch (e: Exception) {
        null
    }

    override fun readAudio(name: String): ByteArray? = try {
        val f = File(audioDir, name)
        if (f.isFile) f.readBytes() else null
    } catch (e: Exception) {
        null
    }

    /** OOM1: hand the server the clip FILE so /audio/ streams it in chunks
     *  instead of loading a long reply WAV whole into the ~77 MB heap. */
    override fun audioFile(name: String): File? =
        File(audioDir, name).takeIf { it.isFile }

    override fun settingsJson(): JSONObject = JSONObject()
        .put("bubble_seconds", 8)
        .put("persona_name", personaName)
        .put("persona_id", personaId)
        .put("avatar_version", personaVersion)
        .put("avatar_scale", 1.0)
        .put("roam", "off")
        .put("bubble_headroom", 0)
        .put("roam_x", 0)
        .put("shortcuts", JSONObject())

    override fun avatarBytes(): ByteArray? = try {
        avatarFile?.takeIf { it.isFile }?.readBytes()
    } catch (e: Exception) {
        null
    }

    /** OOM1: the crash fix — serve the cached VRM as a file so ViewerServer
     *  streams it to the WebView in 64 KB chunks; the ~60 MB readBytes above
     *  stays only as the fallback seam and can no longer be reached on this
     *  path (the file branch wins in the route). */
    override fun avatarFile(): File? =
        this@AvatarPane.avatarFile?.takeIf { it.isFile }

    override fun onSay(text: String) {
        main.post { bridge.onSayFromPage(text) }
    }

    override fun onControl(cmd: String, body: JSONObject): JSONObject? = when (cmd) {
        "body-capabilities" -> {
            val actions = body.optJSONArray("actions").toStringList()
            val expressions = body.optJSONArray("expressions").toStringList()
            if (actions.isNotEmpty()) {
                reportedActions = actions
                reportedExpressions = expressions
                bridge.onBodyChanged(actions, expressions)
            }
            JSONObject().put("ok", true).put("changed", true)
        }
        "dance-state" -> {
            // the page posts its dance summary only on change (dance_report.js)
            dancePage = body
            danceUpdatedMs = System.currentTimeMillis()
            JSONObject().put("ok", true)
        }
        "snapshot" -> {
            saveSnapshot(body.optString("persona"), body.optString("png"))
            JSONObject().put("ok", true)
        }
        "fps" -> {
            Log.i(TAG, "page fps=${body.optInt("fps")}" +
                " expr=${body.opt("expr")} exprAllMB=${body.opt("exprAllMB")}" +
                " gpuMorphMB=${body.opt("gpuMorphMB")}" +
                " gpuTexMB=${body.opt("gpuTexMB")}" +
                " morphCount=${body.opt("morphCount")}" +
                " jsHeapMB=${body.opt("jsHeapMB")}" +
                " textures=${body.opt("textures")}" +
                " prune=${body.optJSONObject("prune")?.let { "${it.opt("morphsBefore")}->${it.opt("morphsAfter")} packed=${(it.optLong("packedBytesAfter") / 1048576)}MB" }}" +
                " mouthMax=${body.opt("mouthMax")}")
            JSONObject().put("ok", true)
        }
        else -> JSONObject().put("ok", true) // avatar-scale/walk/touch/music: fixed pane, no-ops
    }

    private fun saveSnapshot(personaKey: String, dataUrl: String) {
        val id = personaKey.substringBefore(':', personaKey).ifEmpty { personaId }
        val b64 = dataUrl.substringAfter("base64,", "")
        if (id.isEmpty() || b64.isEmpty()) return
        try {
            val bytes = Base64.decode(b64, Base64.DEFAULT)
            if (bytes.size > 100) portraitFileFor(id).writeBytes(bytes)
        } catch (e: Exception) {
            Log.d(TAG, "snapshot rejected: ${e.message}")
        }
    }

    override fun onPagePoll(ready: Boolean) {
        if (state == State.LOADING) {
            main.post {
                if (state != State.LOADING) return@post
                state = State.LIVE
                main.removeCallbacks(watchdog)
                main.removeCallbacks(memSampler)
                memSamples.clear()
                main.postDelayed(memSampler, MEMORY_SAMPLE_INTERVAL_MS)
                Riko.settings.avatarStatus = ""
                Log.i(TAG, "avatar pane live (voiceReady=$ready)")
                pushDanceCommand() // MA6b: a fresh page learns the current verdict
            }
        }
    }

    override fun onClipDone(reason: String, clip: String?) {
        Log.d(TAG, "clip done: $reason")
    }

    companion object {
        const val TAG = "Riko.avatar"
        private const val AppOff = "off"
        private const val LOAD_TIMEOUT_MS = 90_000L
        // docs/ANDROID.md A3 device gate: system-pressure sampling (MemoryRule)
        private const val MEMORY_SAMPLE_INTERVAL_MS = 5_000L
        private const val MEMORY_SAMPLE_KEEP = 24

        fun JSONArray?.toStringList(): List<String> {
            if (this == null) return emptyList()
            return (0 until length()).mapNotNull { optString(it).takeIf { s -> s.isNotEmpty() } }
        }
    }
}
