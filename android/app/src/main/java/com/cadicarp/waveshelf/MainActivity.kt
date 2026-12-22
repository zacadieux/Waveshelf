package com.cadicarp.waveshelf

import android.annotation.SuppressLint
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.net.Uri
import android.os.Bundle
import android.text.InputType
import android.util.Log
import android.util.TypedValue
import android.view.Gravity
import android.view.KeyEvent
import android.view.View
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.view.inputmethod.EditorInfo
import android.app.DownloadManager
import android.os.Environment
import android.webkit.CookieManager
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.enableEdgeToEdge
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.media3.session.MediaController
import androidx.media3.session.SessionToken
import com.google.common.util.concurrent.ListenableFuture
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import kotlin.concurrent.thread

class MainActivity : ComponentActivity() {

    companion object {
        const val WALNUT = 0xFF1C1712.toInt()
        const val PANEL = 0xFF251E18.toInt()
        const val GRAIN = 0xFF3D3228.toInt()
        const val PAPER = 0xFFF0E8DC.toInt()
        const val DUST = 0xFFA8998A.toInt()
        const val BRASS = 0xFFD4A657.toInt()
        const val BRASS_INK = 0xFF2A1F0E.toInt()
        const val RUST = 0xFFE58A73.toInt()
        private const val TAG = "Waveshelf"

        /** Whether the app is on screen (the background account check stays quiet then). */
        @Volatile
        var visibleNow = false
    }

    private lateinit var root: FrameLayout
    private val bridge by lazy { NativeBridge(this) }
    private var fileCallback: ValueCallback<Array<Uri>>? = null
    private val pickFile = registerForActivityResult(ActivityResultContracts.OpenDocument()) { uri ->
        fileCallback?.onReceiveValue(uri?.let { arrayOf(it) })
        fileCallback = null
    }
    private var controllerFuture: ListenableFuture<MediaController>? = null

    var webView: WebView? = null
        private set
    var isVisible = false
        private set

    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge()
        super.onCreate(savedInstanceState)
        root = FrameLayout(this).apply { setBackgroundColor(WALNUT) }
        setContentView(root)
        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.ime())
            v.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }
        WindowInsetsControllerCompat(window, root).apply {
            isAppearanceLightStatusBars = false
            isAppearanceLightNavigationBars = false
        }
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                val w = webView
                if (w != null && w.canGoBack()) w.goBack() else moveTaskToBack(true) // keep music playing
            }
        })

        connectPlayer()
        val server = Prefs.server(this)
        if (savedInstanceState == null && intent?.getBooleanExtra(AccountAlerts.OPEN_SETTINGS, false) == true) {
            intent.removeExtra(AccountAlerts.OPEN_SETTINGS)
            pendingHash = "#/settings"
        }
        if (server == null) showSetup(null) else showWeb(server)
        if (savedInstanceState == null) Updater.checkInBackground(this)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        openFromNotification(intent)
    }

    private fun openFromNotification(intent: Intent?) {
        if (intent?.getBooleanExtra(AccountAlerts.OPEN_SETTINGS, false) != true) return
        intent.removeExtra(AccountAlerts.OPEN_SETTINGS)
        webView?.evaluateJavascript("location.hash = '#/settings'", null)
            ?: run { pendingHash = "#/settings" }
    }

    private var pendingHash: String? = null

    /** Called by the page when an admin signs in (true) or someone else does (false). */
    fun setAdminAlerts(on: Boolean) {
        AccountAlerts.enable(this, on)
        if (on && android.os.Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) != android.content.pm.PackageManager.PERMISSION_GRANTED &&
            !Prefs.of(this).getBoolean("asked_notify", false)) {
            Prefs.of(this).edit().putBoolean("asked_notify", true).apply()
            requestPermissions(arrayOf(android.Manifest.permission.POST_NOTIFICATIONS), 42)
        }
    }

    override fun onStart() {
        super.onStart()
        isVisible = true
        visibleNow = true
    }

    override fun onStop() {
        isVisible = false
        visibleNow = false
        super.onStop()
    }

    override fun onResume() {
        super.onResume()
        Updater.resumePendingInstall(this)
    }

    override fun onDestroy() {
        PlaybackService.onRemoteCommand = null
        bridge.release()
        controllerFuture?.let { MediaController.releaseFuture(it) }
        webView?.destroy()
        webView = null
        super.onDestroy()
    }

    // ------------------------------------------------------------------ player connection

    private fun connectPlayer() {
        val token = SessionToken(this, ComponentName(this, PlaybackService::class.java))
        val future = MediaController.Builder(this, token).buildAsync()
        controllerFuture = future
        future.addListener({
            try {
                bridge.onControllerReady(future.get())
            } catch (e: Exception) {
                Log.e(TAG, "Couldn't connect to the player", e)
            }
        }, ContextCompat.getMainExecutor(this))
        PlaybackService.onRemoteCommand = { command ->
            if (webView != null) {
                bridge.emit(command)
                true
            } else false
        }
    }

    /** Adds the Waveshelf session token to links to the user's own server (streams, artwork). */
    fun authorize(url: String): String {
        val server = Prefs.server(this) ?: return url
        val uri = Uri.parse(url)
        if (uri.host == null || uri.host != Uri.parse(server).host) return url
        val token = CookieManager.getInstance().getCookie(server)
            ?.split(";")
            ?.map { it.trim() }
            ?.firstOrNull { it.startsWith("ws_session=") }
            ?.substringAfter("=")
            ?: return url
        return uri.buildUpon().appendQueryParameter("token", token).build().toString()
    }

    fun changeServer() {
        bridge.stop()
        Prefs.setServer(this, null)
        showSetup(null)
    }

    // ------------------------------------------------------------------ web view

    @SuppressLint("SetJavaScriptEnabled")
    fun showWeb(url: String) {
        clearScreen()
        CookieManager.getInstance().setAcceptCookie(true)
        val w = WebView(this)
        w.setBackgroundColor(WALNUT)
        w.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            mediaPlaybackRequiresUserGesture = false
            setSupportZoom(false)
            userAgentString = "$userAgentString WaveshelfAndroid/${BuildConfig.VERSION_NAME}"
        }
        // Keep the page responsive while music plays in the background (it picks the next song).
        w.setRendererPriorityPolicy(WebView.RENDERER_PRIORITY_IMPORTANT, false)
        w.addJavascriptInterface(bridge, "WaveshelfAndroid")
        val host = Uri.parse(url).host
        w.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                if (request.url.host == host) return false
                try {
                    startActivity(Intent(Intent.ACTION_VIEW, request.url))
                } catch (_: Exception) {
                }
                return true
            }

            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                if (request.isForMainFrame) {
                    showSetup("Couldn't reach $url (${error.description}). Check that the server is on and your phone can reach it.")
                }
            }

            override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
                webView = null
                view.destroy()
                Prefs.server(this@MainActivity)?.let { showWeb(it) }
                return true
            }
        }
        w.webChromeClient = object : WebChromeClient() {
            // <input type="file"> (e.g. importing a playlist file)
            override fun onShowFileChooser(view: WebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams): Boolean {
                fileCallback?.onReceiveValue(null)
                fileCallback = callback
                return try {
                    pickFile.launch(arrayOf("*/*"))
                    true
                } catch (_: Exception) {
                    fileCallback = null
                    false
                }
            }
        }
        // Downloads (playlist exports, backups): hand them to Android's download manager, signed in as this user.
        w.setDownloadListener { dlUrl, userAgent, disposition, mime, _ ->
            try {
                val name = URLUtil.guessFileName(dlUrl, disposition, mime)
                val req = DownloadManager.Request(Uri.parse(dlUrl))
                    .addRequestHeader("Cookie", CookieManager.getInstance().getCookie(dlUrl) ?: "")
                    .addRequestHeader("User-Agent", userAgent)
                    .setTitle(name)
                    .setMimeType(mime)
                    .setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED)
                // Android 10+ saves straight into Downloads; older versions keep it in the Downloads app.
                if (android.os.Build.VERSION.SDK_INT >= 29) req.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, name)
                getSystemService(DownloadManager::class.java).enqueue(req)
                Toast.makeText(this, "Downloading $name", Toast.LENGTH_SHORT).show()
            } catch (e: Exception) {
                Toast.makeText(this, "Couldn't download: ${e.message}", Toast.LENGTH_LONG).show()
            }
        }
        root.addView(w, FrameLayout.LayoutParams(MATCH_PARENT, MATCH_PARENT))
        webView = w
        val hash = pendingHash
        pendingHash = null
        w.loadUrl(if (hash != null && !url.contains('#')) url.trimEnd('/') + "/" + hash else url)
    }

    private fun clearScreen() {
        webView?.let {
            root.removeView(it)
            it.destroy()
        }
        webView = null
        root.removeAllViews()
    }

    // ------------------------------------------------------------------ first-run setup

    fun showSetup(message: String?) {
        clearScreen()
        val pad = dp(28)
        val column = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(pad, pad, pad, pad)
        }
        column.addView(ImageView(this).apply { setImageResource(R.drawable.ic_launcher_foreground) },
            LinearLayout.LayoutParams(dp(112), dp(112)).apply { setMargins(-dp(18), 0, 0, dp(4)) })
        column.addView(TextView(this).apply {
            text = "Connect to your Waveshelf"
            setTextColor(PAPER)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 32f)
            typeface = Typeface.create("sans-serif-condensed", Typeface.BOLD)
            letterSpacing = -0.02f
        })
        column.addView(TextView(this).apply {
            text = "Enter the address you open Waveshelf at in your browser."
            setTextColor(DUST)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 15f)
            setPadding(0, dp(8), 0, dp(22))
        })
        val input = EditText(this).apply {
            hint = "music.example.com or 192.168.1.20:8080"
            setText(Prefs.lastServer(this@MainActivity) ?: "")
            setTextColor(PAPER)
            setHintTextColor(DUST)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            imeOptions = EditorInfo.IME_ACTION_GO
            isSingleLine = true
            background = rounded(PANEL, GRAIN, dp(10))
            setPadding(dp(16), dp(14), dp(16), dp(14))
        }
        column.addView(input, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        val error = TextView(this).apply {
            setTextColor(RUST)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 14f)
            setPadding(0, dp(10), 0, 0)
            text = message ?: ""
            visibility = if (message == null) View.GONE else View.VISIBLE
        }
        val button = Button(this).apply {
            text = "Connect"
            isAllCaps = false
            setTextColor(BRASS_INK)
            setTextSize(TypedValue.COMPLEX_UNIT_SP, 16f)
            typeface = Typeface.DEFAULT_BOLD
            background = rounded(BRASS, BRASS, dp(28))
            stateListAnimator = null
        }
        column.addView(error)
        column.addView(button, LinearLayout.LayoutParams(MATCH_PARENT, dp(52)).apply { topMargin = dp(16) })

        val connect = {
            val typed = input.text.toString().trim()
            if (typed.isEmpty()) {
                error.text = "Enter your server's address."
                error.visibility = View.VISIBLE
            } else {
                button.isEnabled = false
                button.text = "Connecting…"
                error.visibility = View.GONE
                thread {
                    val found = findServer(typed)
                    runOnUiThread {
                        if (isFinishing || isDestroyed) return@runOnUiThread
                        if (found != null) {
                            Prefs.setServer(this, found)
                            showWeb(found)
                        } else {
                            button.isEnabled = true
                            button.text = "Connect"
                            error.text = "No Waveshelf server answered at that address. Check the address, and that your phone is on the same network (or the server is online)."
                            error.visibility = View.VISIBLE
                        }
                    }
                }
            }
        }
        button.setOnClickListener { connect() }
        input.setOnEditorActionListener { _, actionId, event ->
            if (actionId == EditorInfo.IME_ACTION_GO || event?.keyCode == KeyEvent.KEYCODE_ENTER) {
                connect(); true
            } else false
        }
        root.addView(column, FrameLayout.LayoutParams(MATCH_PARENT, MATCH_PARENT))
    }

    /** Tries the address as typed (adding https:// or http:// when missing). Returns the base URL that worked. */
    private fun findServer(typed: String): String? {
        val trimmed = typed.trimEnd('/')
        val candidates = if (trimmed.startsWith("http://") || trimmed.startsWith("https://")) listOf(trimmed)
        else {
            val looksLocal = Regex("""^(localhost|\d+\.\d+\.\d+\.\d+|[^.]+)(:\d+)?(/.*)?$""").matches(trimmed)
            if (looksLocal) listOf("http://$trimmed", "https://$trimmed") else listOf("https://$trimmed", "http://$trimmed")
        }
        for (base in candidates) {
            try {
                val conn = (URL("$base/api/status").openConnection() as HttpURLConnection).apply {
                    connectTimeout = 6000
                    readTimeout = 8000
                }
                if (conn.responseCode == 200) {
                    val body = conn.inputStream.bufferedReader().readText()
                    if (JSONObject(body).has("needs_setup")) return base
                }
            } catch (e: Exception) {
                Log.i(TAG, "No server at $base: ${e.message}")
            }
        }
        return null
    }

    private fun rounded(fill: Int, stroke: Int, radius: Int) = GradientDrawable().apply {
        setColor(fill)
        setStroke(dp(1), stroke)
        cornerRadius = radius.toFloat()
    }
}

fun Context.dp(value: Int): Int = (value * resources.displayMetrics.density).toInt()
