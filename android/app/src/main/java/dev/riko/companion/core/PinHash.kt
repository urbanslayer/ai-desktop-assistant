package dev.riko.companion.core

import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Base64
import javax.crypto.SecretKeyFactory
import javax.crypto.spec.PBEKeySpec

/**
 * The Settings PIN is stored as a salted PBKDF2-HMAC-SHA256 hash, never as
 * plaintext and never as a bare hash: `v1$<iterations>$<salt-b64>$<hash-b64>`.
 */
object PinHash {
    private const val ITERATIONS = 120_000
    private const val KEY_BITS = 256
    private const val SALT_BYTES = 16

    fun hash(pin: String): String {
        val salt = ByteArray(SALT_BYTES).also { SecureRandom().nextBytes(it) }
        val digest = pbkdf2(pin, salt, ITERATIONS)
        return listOf(
            "v1",
            ITERATIONS.toString(),
            Base64.getEncoder().encodeToString(salt),
            Base64.getEncoder().encodeToString(digest),
        ).joinToString(separator = "$".toString())
    }

    fun verify(pin: String, stored: String): Boolean {
        if (stored.isBlank()) return false
        val parts = stored.split('$')
        if (parts.size != 4 || parts[0] != "v1") return false
        val iterations = parts[1].toIntOrNull() ?: return false
        val salt = try {
            Base64.getDecoder().decode(parts[2])
        } catch (e: IllegalArgumentException) {
            return false
        }
        val expected = try {
            Base64.getDecoder().decode(parts[3])
        } catch (e: IllegalArgumentException) {
            return false
        }
        return MessageDigest.isEqual(pbkdf2(pin, salt, iterations), expected)
    }

    private fun pbkdf2(pin: String, salt: ByteArray, iterations: Int): ByteArray {
        val spec = PBEKeySpec(pin.toCharArray(), salt, iterations, KEY_BITS)
        return SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256")
            .generateSecret(spec).encoded
    }
}
