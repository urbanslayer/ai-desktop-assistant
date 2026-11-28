package dev.riko.companion.pages.frame

import android.content.Context
import android.net.Uri
import dev.riko.companion.Riko
import dev.riko.companion.core.FrameSettings

/**
 * Ported from the owner's PhotoFrame SourceFactory, reading [FrameSettings]
 * (frame_* keys) instead of PhotoFrame's own prefs. The two source passwords
 * come from the Keystore-encrypted [dev.riko.companion.core.SecureStore],
 * never the plain prefs — like the hub key.
 */
object SourceFactory {

    /** Returns null when the chosen source hasn't been configured yet. */
    fun build(context: Context, settings: FrameSettings = Riko.frame): PhotoSource? =
        when (settings.sourceType) {
            FrameSettings.SOURCE_NEXTCLOUD -> {
                val url = settings.ncUrl
                if (url.isEmpty()) null
                else WebDavSource(url, Riko.secure.ncSharePassword)
            }
            FrameSettings.SOURCE_SMB -> {
                val host = settings.smbHost
                val share = settings.smbShare
                if (host.isEmpty() || share.isEmpty()) null
                else SmbSource(
                    host = host,
                    share = share,
                    path = settings.smbPath,
                    user = settings.smbUser,
                    password = Riko.secure.smbPassword,
                    domain = settings.smbDomain,
                )
            }
            FrameSettings.SOURCE_LOCAL -> {
                val tree = settings.localTreeUri
                if (tree.isEmpty()) null else LocalSource(context, Uri.parse(tree))
            }
            else -> null // SOURCE_NONE: nothing configured yet
        }

    /** True when the source needs a disk cache in front of it. */
    fun isRemote(settings: FrameSettings = Riko.frame): Boolean =
        settings.sourceType == FrameSettings.SOURCE_NEXTCLOUD ||
            settings.sourceType == FrameSettings.SOURCE_SMB
}
