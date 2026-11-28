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
import java.util.concurrent.atomic.AtomicBoolean

/**
 * The seam PresenceManager drives; [Camera2Presence] is the real one and a
 * fake records open/close order in tests (any open/close the manager did not
 * ask for is a violation).
 */
interface CameraPort {
    /** False when the device has no usable camera at all. */
    fun available(): Boolean

    /**
     * Ask for the camera; returns false only when it is definitely not
     * coming (no camera, no permission, no usable size) — problems that
     * surface later arrive through [onStatus]. Frames are pushed into
     * [onFrame] on a background thread. Calling start while pending/running
     * is a cheap no-op.
     */
    fun start(
        onFrame: (width: Int, height: Int, rowStride: Int, y: ByteBuffer) -> Unit,
        onStatus: (String) -> Unit,
    ): Boolean

    /** Close everything (idempotent, never blocks waiting on callbacks). */
    fun stop()

    /** True from the moment the stream actually delivers frames. */
    fun running(): Boolean
}

/**
 * Plain Camera2, NOT CameraX. Decision (docs/ANDROID.md A5): the Echo Show
 * 1st gen has one basic front HAL and our use case is exactly one YUV
 * stream at the smallest size, self-throttled to 4 fps. CameraX would add
 * ~2 MB of APK and a lifecycle graph for behaviour we never touch here —
 * Camera2 hands us the raw Y plane directly.
 *
 * Everything camera-related (open, session config, image callbacks, close)
 * runs on ONE long-lived worker thread and never blocks the caller: the
 * device showed why — a synchronous start that waits while holding a lock
 * the callbacks need deadlocks against its own timeout and leaks a camera
 * per attempt. [stop] during a pending open is resolved by the pending
 * flag: onOpened right after a stop closes the device immediately.
 *
 * Privacy: only the Y plane is read; each Image is closed right after the
 * analyzer consumed it, so no frame ever leaves this thread and nothing is
 * stored or forwarded.
 */
class Camera2Presence(private val context: Context) : CameraPort {

    private val manager = context.getSystemService(Context.CAMERA_SERVICE) as CameraManager
    private val worker = HandlerThread("riko-presence").also { it.start() }
    private val h = Handler(worker.looper)

    @Volatile private var pending = false
    @Volatile private var ready = false
    @Volatile private var stopping = false
    @Volatile private var device: CameraDevice? = null
    @Volatile private var session: CameraCaptureSession? = null
    @Volatile private var reader: ImageReader? = null
    private val opening = AtomicBoolean(false)
    @Volatile private var frameCount = 0L

    override fun available(): Boolean = cameraId(manager) != null

    override fun running(): Boolean = ready

    override fun start(
        onFrame: (Int, Int, Int, ByteBuffer) -> Unit,
        onStatus: (String) -> Unit,
    ): Boolean {
        if (ready || pending) return true
        val id = cameraId(manager) ?: run { onStatus("no camera"); return false }
        val size = sizeFor(manager, id) ?: run { onStatus("no small YUV size"); return false }
        if (!opening.compareAndSet(false, true)) return true // racy double start
        pending = true
        stopping = false
        frameCount = 0
        Log.i(TAG, "opening camera $id at ${size.width}x${size.height}")
        h.post { openLocked(id, size, onFrame, onStatus) }
        return true
    }

    @SuppressLint("MissingPermission") // denial surfaces as onError/SecurityException
    private fun openLocked(
        id: String,
        size: Size,
        onFrame: (Int, Int, Int, ByteBuffer) -> Unit,
        onStatus: (String) -> Unit,
    ) {
        try {
            val reader = ImageReader.newInstance(size.width, size.height, ImageFormat.YUV_420_888, 3)
            reader.setOnImageAvailableListener({ r ->
                // Canonical drain: oldest first, close immediately, the
                // analyzer drops everything above its 4 fps throttle.
                var cb = 0
                while (true) {
                    val image = r.acquireNextImage() ?: break
                    cb++
                    try {
                        val plane = image.planes[0]
                        if (frameCount < 6 || frameCount % 240 == 0L) {
                            Log.d(TAG, "presence frame $cb/${frameCount} " +
                                "${image.width}x${image.height} stride=${plane.rowStride}")
                        }
                        frameCount++
                        onFrame(image.width, image.height, plane.rowStride, plane.buffer)
                    } catch (e: Exception) {
                        Log.w(TAG, "presence frame failed: ${e.javaClass.simpleName}: ${e.message}")
                    } finally {
                        image.close()
                    }
                }
            }, h)
            this.reader = reader
            manager.openCamera(id, object : CameraDevice.StateCallback() {
                override fun onOpened(cam: CameraDevice) {
                    if (stopping || !pending) {
                        cam.close()
                        finishStop()
                        return
                    }
                    device = cam
                    configureSession(cam, reader, onFrame, onStatus)
                }

                override fun onDisconnected(cam: CameraDevice) {
                    cam.close()
                    device = null
                    if (ready || pending) onStatus("camera disconnected")
                    finishStop()
                }

                override fun onError(cam: CameraDevice, error: Int) {
                    cam.close()
                    device = null
                    if (pending || ready) onStatus("camera error $error")
                    finishStop()
                }
            }, h)
        } catch (e: SecurityException) {
            onStatus("denied")
            finishStop()
        } catch (e: Exception) {
            onStatus("open failed: ${e.javaClass.simpleName}")
            finishStop()
        } finally {
            opening.set(false)
        }
    }

    @Suppress("DEPRECATION")
    private fun configureSession(
        cam: CameraDevice,
        reader: ImageReader,
        onFrame: (Int, Int, Int, ByteBuffer) -> Unit,
        onStatus: (String) -> Unit,
    ) {
        cam.createCaptureSession(
            listOf(reader.surface),
            object : CameraCaptureSession.StateCallback() {
                override fun onConfigured(s: CameraCaptureSession) {
                    if (stopping || !pending) {
                        s.close()
                        finishStop()
                        return
                    }
                    session = s
                    val req = cam.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW)
                    req.addTarget(reader.surface)
                    req.set(CaptureRequest.CONTROL_AE_MODE, CaptureRequest.CONTROL_AE_MODE_ON)
                    // Clamp delivery to the lowest advertised fps range:
                    // every delivered frame costs a buffer round-trip even
                    // though the analyzer only uses 4, and a fixed (5,5) the
                    // HAL does not advertise stalls this Show's camera.
                    slowestFps(cam.id)?.let { req.set(CaptureRequest.CONTROL_AE_TARGET_FPS_RANGE, it) }
                    try {
                        s.setRepeatingRequest(req.build(), null, h)
                    } catch (e: Exception) {
                        onStatus("repeat failed: ${e.javaClass.simpleName}")
                        finishStop()
                        return
                    }
                    ready = true
                    Log.i(TAG, "presence camera open ${cam.id} ${reader.width}x${reader.height}")
                }

                override fun onConfigureFailed(s: CameraCaptureSession) {
                    onStatus("session failed")
                    finishStop()
                }
            },
            h,
        )
    }

    override fun stop() {
        if (!pending && !ready && device == null && reader == null) return
        stopping = true
        pending = false
        ready = false
        h.post {
            try {
                session?.stopRepeating()
            } catch (_: Exception) {
            }
            session?.close()
            device?.close()
            reader?.close()
            finishStop()
        }
    }

    private fun slowestFps(id: String): android.util.Range<Int>? = try {
        slowestFpsFor(
            manager.getCameraCharacteristics(id)
                .get(CameraCharacteristics.CONTROL_AE_AVAILABLE_TARGET_FPS_RANGES),
        )
    } catch (_: Exception) {
        null
    }

    /** After every close/error path — logs once per real episode. */
    private fun finishStop() {
        session = null
        device = null
        reader = null
        val was = pending || ready
        pending = false
        ready = false
        stopping = false
        if (was) Log.i(TAG, "presence camera closed")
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
         * YUV_420_888 output at most 320x240 (the analyzer downsamples to
         * 80x60 anyway; nothing bigger ever gets a full frame allocated on
         * this 1 GB box). Prefer 320x240 itself — the Show's HAL streams it
         * as the standard small size and it is what A5 verified on device;
         * smaller listings had stalled delivery under an `acquireLatestImage`
         * drain (fixed), but were not re-verified on the HAL.
         */
        fun chooseSize(sizes: Array<Size>): Size? {
            val fits = sizes.filter { it.width in 80..320 && it.height in 60..240 }
            return fits.firstOrNull { it.width == 320 && it.height == 240 }
                ?: fits.minByOrNull { it.width.toLong() * it.height }
        }

        fun sizeFor(manager: CameraManager, id: String): Size? = try {
            val map = manager.getCameraCharacteristics(id)
                .get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP)
                ?.getOutputSizes(ImageFormat.YUV_420_888)
            map?.let { chooseSize(it) }
        } catch (_: Exception) {
            null
        }

        /**
         * The lowest fps range the HAL advertises (e.g. (15,15) on the Show
         * front camera); null when none are listed, so we simply do not
         * override the request.
         */
        @Suppress("UNCHECKED_CAST")
        fun slowestFpsFor(ranges: Array<android.util.Range<Int>>?): android.util.Range<Int>? =
            ranges?.minByOrNull { (it.upper + it.lower) / 2 }
    }
}
