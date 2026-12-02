package dev.riko.companion.music

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.net.wifi.WifiManager
import android.os.Handler
import android.os.Looper
import android.util.Log
import java.net.Inet6Address

/**
 * MA2b: browses mDNS for Sendspin servers (`_sendspin-server._tcp`,
 * `connection.md` "Client Initiated Connections") and reports each resolved
 * instance to [onFound] / its removal to [onLost], on the main thread.
 *
 * Android 11's NsdManager resolves one service at a time
 * (FAILURE_ALREADY_ACTIVE otherwise), so resolves are queued. A failed
 * discovery start is retried after [RETRY_MS]. Holds a multicast lock while
 * browsing so the Wi-Fi driver passes the answers through.
 */
class ServerBrowser(
    private val context: Context,
    private val onFound: (ServerLink.Server) -> Unit,
    private val onLost: (String) -> Unit,
) {
    private val nsd = context.getSystemService(Context.NSD_SERVICE) as NsdManager
    private val main = Handler(Looper.getMainLooper())
    private var listener: NsdManager.DiscoveryListener? = null
    private var lock: WifiManager.MulticastLock? = null
    private val queue = ArrayDeque<NsdServiceInfo>()
    private var resolving = false
    private var generation = 0
    private val retry = Runnable { start() }

    fun start() {
        stop()
        val gen = ++generation
        acquireLock()
        val l = object : NsdManager.DiscoveryListener {
            override fun onDiscoveryStarted(serviceType: String) {
                Log.i(TAG, "browsing $SERVICE_TYPE")
            }

            override fun onStartDiscoveryFailed(serviceType: String, errorCode: Int) {
                Log.w(TAG, "browse failed: error $errorCode; retrying in ${RETRY_MS / 1000} s")
                main.post {
                    if (gen != generation) return@post
                    listener = null
                    main.postDelayed(retry, RETRY_MS)
                }
            }

            override fun onStopDiscoveryFailed(serviceType: String, errorCode: Int) {}
            override fun onDiscoveryStopped(serviceType: String) {}

            override fun onServiceFound(info: NsdServiceInfo) {
                main.post {
                    if (gen != generation) return@post
                    queue.addLast(info)
                    resolveNext(gen)
                }
            }

            override fun onServiceLost(info: NsdServiceInfo) {
                main.post {
                    if (gen != generation) return@post
                    queue.removeAll { it.serviceName == info.serviceName }
                    onLost(info.serviceName)
                }
            }
        }
        listener = l
        try {
            nsd.discoverServices(SERVICE_TYPE, NsdManager.PROTOCOL_DNS_SD, l)
        } catch (e: Exception) {
            Log.w(TAG, "browse failed: ${e.javaClass.simpleName}; retrying in ${RETRY_MS / 1000} s")
            listener = null
            main.postDelayed(retry, RETRY_MS)
        }
    }

    fun stop() {
        generation++
        main.removeCallbacks(retry)
        queue.clear()
        resolving = false
        listener?.let { runCatching { nsd.stopServiceDiscovery(it) } }
        listener = null
        releaseLock()
    }

    private fun resolveNext(gen: Int) {
        if (resolving || gen != generation) return
        val info = queue.removeFirstOrNull() ?: return
        resolving = true
        val done = { main.post { if (gen == generation) { resolving = false; resolveNext(gen) } } }
        try {
            @Suppress("DEPRECATION")
            nsd.resolveService(info, object : NsdManager.ResolveListener {
                override fun onResolveFailed(serviceInfo: NsdServiceInfo, errorCode: Int) {
                    Log.w(TAG, "resolve '${serviceInfo.serviceName}' failed: error $errorCode")
                    done()
                }

                override fun onServiceResolved(r: NsdServiceInfo) {
                    val server = toServer(r)
                    main.post {
                        if (gen == generation && server != null) onFound(server)
                    }
                    done()
                }
            })
        } catch (e: Exception) {
            Log.w(TAG, "resolve failed: ${e.javaClass.simpleName}")
            done()
        }
    }

    private fun acquireLock() {
        if (lock != null) return
        runCatching {
            val wifi = context.applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
            lock = wifi.createMulticastLock("Riko_SendspinBrowse").apply {
                setReferenceCounted(false)
                acquire()
            }
        }
    }

    private fun releaseLock() {
        lock?.let { if (it.isHeld) it.release() }
        lock = null
    }

    companion object {
        const val TAG = "Riko.music"
        const val SERVICE_TYPE = "_sendspin-server._tcp."
        const val RETRY_MS = 30_000L

        @Suppress("DEPRECATION")
        fun toServer(r: NsdServiceInfo): ServerLink.Server? {
            val addr = r.host ?: return null
            val host = if (addr is Inet6Address) addr.hostAddress?.substringBefore('%') else addr.hostAddress
            val attrs = runCatching { r.attributes }.getOrNull().orEmpty()
            fun txt(k: String) = attrs[k]?.let { String(it, Charsets.UTF_8) }.orEmpty()
            return ServerLink.Server(
                key = r.serviceName,
                host = host ?: return null,
                port = r.port,
                path = txt("path").ifEmpty { "/sendspin" },
                txtName = txt("name"),
            )
        }
    }
}
