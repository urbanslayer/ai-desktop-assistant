package dev.riko.companion.pages.frame

import jcifs.CIFSContext
import jcifs.config.PropertyConfiguration
import jcifs.context.BaseContext
import jcifs.smb.NtlmPasswordAuthenticator
import java.util.Properties

/**
 * Ported from the owner's PhotoFrame SmbConnection: shared jcifs setup, so
 * the slideshow source and the folder browser connect with identical settings
 * and credentials.
 */
object SmbConnection {

    fun context(user: String, password: String, domain: String): CIFSContext {
        val props = Properties().apply {
            setProperty("jcifs.smb.client.minVersion", "SMB202")
            setProperty("jcifs.smb.client.maxVersion", "SMB311")
            setProperty("jcifs.smb.client.responseTimeout", "30000")
            setProperty("jcifs.smb.client.soTimeout", "35000")
            // NAS boxes often advertise signing as optional; don't demand it.
            setProperty("jcifs.smb.client.ipcSigningEnforced", "false")
            setProperty("jcifs.smb.client.dfs.disabled", "true")
        }
        val base = BaseContext(PropertyConfiguration(props))
        return if (user.isEmpty() && password.isEmpty()) {
            base.withAnonymousCredentials()
        } else {
            base.withCredentials(NtlmPasswordAuthenticator(domain.ifEmpty { null }, user, password))
        }
    }

    /** Builds smb://host/share/path/ — trailing slash always present. */
    fun rootUrl(host: String, share: String, path: String): String = buildString {
        append("smb://").append(host.trim('/', ' ')).append('/')
        val cleanShare = share.trim('/', ' ')
        if (cleanShare.isNotEmpty()) {
            append(cleanShare).append('/')
            val cleanPath = path.trim('/', ' ')
            if (cleanPath.isNotEmpty()) append(cleanPath).append('/')
        }
    }
}
