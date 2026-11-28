package dev.riko.companion.hub

import java.io.IOException

/** What went wrong talking to the hub, mapped from docs/API.md "Error codes". */
enum class HubErrorKind {
    /** No/blank hub URL configured. */
    NOT_CONFIGURED,

    /** Socket/conn timeout. */
    TIMEOUT,

    /** DNS refused, connection reset… */
    NETWORK,

    /** 401 invalid api key. */
    UNAUTHORIZED,

    /** 404 */
    NOT_FOUND,

    /** 409 */
    CONFLICT,

    /** 422 */
    VALIDATION,

    /** 502 — the LLM call failed, NOTHING was stored, the send may be retried. */
    LLM_FAILED,

    /** 503 — LLM or TTS not configured / unreachable. */
    UNAVAILABLE,

    /** Any other HTTP status. */
    SERVER,

    /** 2xx body that doesn't match docs/API.md. */
    BAD_RESPONSE,
}

class HubException(
    val kind: HubErrorKind,
    val httpCode: Int = 0,
    override val message: String,
    cause: Throwable? = null,
) : Exception(message, cause) {

    /** "history is intact" — the docs promise for a 502 chat failure. */
    val retryable: Boolean
        get() = kind == HubErrorKind.LLM_FAILED || kind == HubErrorKind.TIMEOUT ||
            kind == HubErrorKind.NETWORK

    /** One short line for the error chip. Never contains secrets. */
    fun chipText(): String = when (kind) {
        HubErrorKind.NOT_CONFIGURED -> "set the hub URL in Settings"
        HubErrorKind.TIMEOUT -> "hub timed out"
        HubErrorKind.NETWORK -> "hub unreachable"
        HubErrorKind.UNAUTHORIZED -> "Hub key is wrong"
        HubErrorKind.NOT_FOUND -> "not found"
        HubErrorKind.CONFLICT -> message
        HubErrorKind.VALIDATION -> "hub refused that"
        HubErrorKind.LLM_FAILED -> "she couldn\'t answer (retry ok)"
        HubErrorKind.UNAVAILABLE -> message
        HubErrorKind.SERVER -> "hub error $httpCode"
        HubErrorKind.BAD_RESPONSE -> "bad hub response"
    }
}

internal fun classify(code: Int, detail: String): HubException {
    val kind = when (code) {
        401 -> HubErrorKind.UNAUTHORIZED
        404 -> HubErrorKind.NOT_FOUND
        409 -> HubErrorKind.CONFLICT
        422 -> HubErrorKind.VALIDATION
        502 -> HubErrorKind.LLM_FAILED
        503 -> HubErrorKind.UNAVAILABLE
        else -> HubErrorKind.SERVER
    }
    return HubException(kind, code, detail)
}

internal fun classifyIo(e: IOException): HubException =
    if (e is java.net.SocketTimeoutException) {
        HubException(HubErrorKind.TIMEOUT, message = "timeout", cause = e)
    } else {
        HubException(HubErrorKind.NETWORK, message = e.message ?: "network error", cause = e)
    }
