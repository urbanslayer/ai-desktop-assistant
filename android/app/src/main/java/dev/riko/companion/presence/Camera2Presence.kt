package dev.riko.companion.presence

import android.annotation.SuppressLint
import android.content.Context
import android.graphics.ImageFormat
import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CaptureRequest
import android.media.ImageReader
import android.os.Handler
import android.os.HandlerThread
import android.util.Log
import android.util.Size
import java.nio.ByteBuffer
import java.util.concurrent.Semaphore
import java.util.concurrent.TimeUnit

/**
 * The seam PresenceManager drives; [Camera2Presence] is the real one and a
 * fake records open/close order in tests (any open/close the manager did not
 * ask for is a violation).
 */
interface CameraPort {
    /** False when the device has no usable camera at all. */
    fun available(): Boolean

    /**
     * Open and start pushing luma frames into [onFrame] (never the main
     * thread). [onStatus] reports problems ("denied", "camera error 3", ...).
     * Returns false when the camera could not be opened. Idempotent:
     * a second start while running is a no-op that returns true.
     */
    fun start(
        onFrame: (width: Int, height: Int, rowStride: Int, y: ByteBuffer) -> Unit,
        onStatus: (String) -> Unit,
    ): Boolean

    /** Close everything. Idempotent, safe from any thread. */
    fun stop()

    fun running(): Boolean
}

/**
 * Plain Camera2, NOT CameraX. Decision (docs/ANDROID.md A5): the Echo Show
 * 1st gen has one basic front HAL and our use case is exactly one YUV
 * stream at the smallest size, self-throttled to 4 fps. CameraX would add
 * ~2 MB of APK and a lifecycle graph for behaviour we never touch here —
 * Camera2 hands us the raw Y plane directly.
 *
 * Privacy: only the Y plane is read; the Image is closed on the camera
 * thread immediately after the analyzer consumed it, so no frame ever
 * leaves that thread, and nothing is stored or forwarded.
 */
class Camera2Presence(private val context: Context) : CameraPort {

    private val manager = context.getSystemService(Context.CAMERA_SERVICE) as CameraManager
    private var thread: HandlerThread? = null
    private var handler: Handler? = null
    private var device: CameraDevice? = null
    private var session: CameraCaptureSession? = null
    private var reader: ImageReader? = null
    @Volatile private var isRunning = false

    override fun available(): Boolean = cameraId(manager) != null

    override fun running(): Boolean = isRunning

    @SuppressLint("MissingPermission") // caller checked; denial lands in onError
    override fun start(
        onFrame: (Int, Int, Int, ByteBuffer) -> Unit,
        onStatus: (String) -> Unit,
    ): Boolean = synchronized(this) {
        if (isRunning) return true
        val id = cameraId(manager) ?: run { onStatus("no camera"); return false }
        val size = sizeFor(manager, id) ?: run { onStatus("no small YUV size"); return false }
        val t = HandlerThread("riko-presence").also { it.start() }
        val h = Handler(t.looper)
        thread = t
        handler = h
        val reader = ImageReader.newInstance(size.width, size.height, ImageFormat.YUV_420_888, 2)
        reader.setOnImageAvailableListener({ r ->
            // Keep only the newest frame; the analyzer throttles to 4 fps.
            var image = r.acquireLatestImage()
            while (true) {
                val next = r.acquireNextImage() ?: break
                image?.close()
                image = next
            }
            if (image != null) {
                try {
                    val plane = image.planes[0]
                    onFrame(image.width, image.height, plane.rowStride, plane.buffer)
                } catch (e: Exception) {
                    Log.w(TAG, "presence frame failed: ${e.javaClass.simpleName}")
                } finally {
                    image.close()
                }
            }
        }, h)
        this.reader = reader
        val opened = Semaphore(0)
        var ok = false
        try {
            manager.openCamera(id, object : CameraDevice.StateCallback() {
                override fun onOpened(cam: CameraDevice) {
                    synchronized(this@Camera2Presence) { device = cam }
                    ok = true
                    opened.release()
                }

                override fun onDisconnected(cam: CameraDevice) {
                    cam.close()
                    synchronized(this@Camera2Presence) { device = null }
                    onStatus("camera disconnected")
                    opened.release()
                }

                override fun onError(cam: CameraDevice, error: Int) {
                    cam.close()
                    synchronized(this@Camera2Presence) { device = null }
                    onStatus("camera error $error")
                    opened.release()
                }
            }, h)
        } catch (e: SecurityException) {
            onStatus("denied")
            shutdownLocked()
            return false
        } catch (e: Exception) {
            onStatus("open failed: ${e.javaClass.simpleName}")
            shutdownLocked()
            return false
        }
        if (!opened.tryAcquire(4, TimeUnit.SECONDS)) {
            onStatus("open timeout")
            shutdownLocked()
            return false
        }
        if (!ok || device == null) {
            shutdownLocked()
            return false
        }
        if (!createSessionLocked(reader)) {
            shutdownLocked()
            return false
        }
        isRunning = true
        Log.i(TAG, "presence camera open id=$id size=${size.width}x${size.height}")
        true
    }

    private fun createSessionLocked(reader: ImageReader): Boolean {
        val cam = device ?: return false
        val done = Semaphore(0)
        var ok = false
        val surface = reader.surface
        @Suppress("DEPRECATION")
        cam.createCaptureSession(listOf(surface), object : CameraCaptureSession.StateCallback() {
            override fun onConfigured(s: CameraCaptureSession) {
                synchronized(this@Camera2Presence) { session = s }
                ok = true
                done.release()
            }

            override fun onConfigureFailed(s: CameraCaptureSession) {
                done.release()
            }
        }, handler)
        if (!done.tryAcquire(4, TimeUnit.SECONDS) || !ok) return false
        val req = cam.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW)
        req.addTarget(surface)
        req.set(CaptureRequest.CONTROL_MODE, CaptureRequest.CONTROL_MODE_AUTO)
        return try {
            session?.setRepeatingRequest(req.build(), null, handler)
            true
        } catch (e: Exception) {
            false
        }
    }

    override fun stop() {
        synchronized(this) {
            if (thread == null && device == null && reader == null) return
            try {
                session?.stopRepeating()
            } catch (_: Exception) {
            }
            session?.close()
            device?.close()
            reader?.close()
            thread?.quitSafely()
            shutdownLocked()
            Log.i(TAG, "presence camera closed")
        }
    }

    private fun shutdownLocked() {
        session = null
        device = null
        reader = null
        thread = null
        handler = null
        isRunning = false
    }

    companion object {
        const val TAG = "Riko.presence"

        /** Prefer the front lens, else any camera (Show: id 0 IS the front). */
        fun cameraId(manager: CameraManager): String? {
            val ids = try {
                manager.cameraIdList
            } catch (_: Exception) {
                return null
            }
            for (id in ids) {
                val facing = try {
                    manager.getCameraCharacteristics(id)
                        .get(CameraCharacteristics.LENS_FACING)
                } catch (_: Exception) {
                    null
                }
                if (facing == CameraCharacteristics.LENS_FACING_FRONT) return id
            }
            return ids.firstOrNull()
        }

        /**
         * Smallest YUV_420_888 output that still covers the analyzer grid
         * (80x60) and stays inside the 320x240 budget. Nothing bigger ever
         * gets a full frame allocated on this 1 GB box.
         */
        fun chooseSize(sizes: Array<Size>): Size? =
            sizes.filter { it.width in 80..320 && it.height in 60..240 }
                .minByOrNull { it.width.toLong() * it.height }

        fun sizeFor(manager: CameraManager, id: String): Size? = try {
            val map = manager.getCameraCharacteristics(id)
                .get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
                ?.getOutputSizes(ImageFormat.YUV_420_888)
            map?.let { chooseSize(it) }
        } catch (_: Exception) {
            null
        }
    }
}
