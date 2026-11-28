package dev.riko.companion.pages.frame

import android.os.Bundle
import android.widget.ArrayAdapter
import android.widget.Button
import android.widget.LinearLayout
import android.widget.ListView
import android.widget.TextView
import android.widget.Toast
import androidx.appcompat.app.AppCompatActivity
import androidx.lifecycle.lifecycleScope
import dev.riko.companion.R
import dev.riko.companion.Riko
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import jcifs.smb.SmbFile

/**
 * A4: minimal SMB folder picker, ported from the owner's PhotoFrame
 * SmbBrowserActivity. Kept as its own small activity (not a page): it is a
 * settings utility, themed like Settings (AppCompat.NoActionBar); tapping
 * navigates, "Use this folder" writes share+path into
 * [dev.riko.companion.core.FrameSettings] (host/user/password stay where the
 * owner typed them).
 */
class SmbBrowserActivity : AppCompatActivity() {

    private val settings by lazy { Riko.frame }
    private var currentPath = ""
    private var dirs: List<String> = emptyList()

    private lateinit var status: TextView
    private lateinit var list: ListView

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setTheme(R.style.Theme_Riko_Settings)
        title = getString(R.string.smb_browser_title)

        status = TextView(this).apply {
            setPadding(32, 24, 32, 8)
            textSize = 14f
            setTextColor(0xFF9AA0A6.toInt())
        }
        list = ListView(this)
        val useButton = Button(this).apply { text = getString(R.string.smb_browser_pick) }
        setContentView(
            LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                addView(status, LinearLayout.LayoutParams(-1, -2))
                addView(list, LinearLayout.LayoutParams(-1, 0, 1f))
                addView(useButton, LinearLayout.LayoutParams(-1, -2))
            },
        )
        list.adapter = ArrayAdapter(this, android.R.layout.simple_list_item_1, mutableListOf<String>())
        list.setOnItemClickListener { _, _, position, _ ->
            if (position == 0 && currentPath.isNotEmpty()) {
                currentPath = currentPath.substringBeforeLast('/', "")
            } else {
                val offset = if (currentPath.isNotEmpty()) 1 else 0
                currentPath = joinPath(currentPath, dirs[position - offset])
            }
            refresh()
        }
        useButton.setOnClickListener {
            settings.smbPath = currentPath
            Toast.makeText(
                this,
                "${settings.smbHost}/${settings.smbShare}/$currentPath",
                Toast.LENGTH_SHORT,
            ).show()
            finish()
        }
        currentPath = settings.smbPath
        refresh()
    }

    private fun joinPath(base: String, name: String) =
        if (base.isEmpty()) name else "$base/$name"

    private fun refresh() {
        if (settings.smbHost.isEmpty() || settings.smbShare.isEmpty()) {
            status.text = getString(R.string.smb_browser_error, "server/share not set in Settings")
            return
        }
        status.text = getString(R.string.smb_browser_connecting)
        val host = settings.smbHost
        val share = settings.smbShare
        val user = settings.smbUser
        val pass = Riko.secure.smbPassword
        val domain = settings.smbDomain
        val path = currentPath
        lifecycleScope.launch(Dispatchers.IO) {
            val result = runCatching {
                val ctx = SmbConnection.context(user, pass, domain)
                SmbFile(SmbConnection.rootUrl(host, share, path), ctx)
                    .listFiles()
                    .filter { runCatching { it.isDirectory }.getOrDefault(false) }
                    .map { it.name.trimEnd('/') }
                    .sortedBy { it.lowercase() }
            }
            withContext(Dispatchers.Main) {
                result.fold(
                    onSuccess = { names ->
                        dirs = names
                        val items = if (path.isNotEmpty()) {
                            listOf(getString(R.string.smb_browser_up)) + names
                        } else {
                            names
                        }
                        if (items.isEmpty()) {
                            status.text = getString(R.string.smb_browser_empty)
                        }
                        @Suppress("UNCHECKED_CAST")
                        (list.adapter as ArrayAdapter<String>).let {
                            it.clear()
                            it.addAll(items)
                            it.notifyDataSetChanged()
                        }
                        status.text = "/$share/$path"
                    },
                    onFailure = { e ->
                        status.text = getString(
                            R.string.smb_browser_error,
                            e.message ?: e.javaClass.simpleName,
                        )
                    },
                )
            }
        }
    }
}
