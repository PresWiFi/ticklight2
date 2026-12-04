package app.ticklight.phone

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.provider.Settings
import android.text.InputType
import android.view.Gravity
import android.view.inputmethod.EditorInfo
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.PermissionRequest
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebStorage
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import androidx.webkit.WebSettingsCompat
import androidx.webkit.WebViewFeature
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

/** The whole Ticklight web app in its own WebView (so Chrome's screen time limit doesn't apply),
 * plus native notifications, voice permission and a bridge the page uses for app-only settings. */
class MainActivity : Activity() {
    companion object {
        const val EXTRA_PATH = "path"
        private const val REQ_MIC = 1
        private const val REQ_NOTIFY = 2
        var live: MainActivity? = null
    }

    private val store by lazy { Store(this) }
    private var web: WebView? = null
    private var pendingMic: PermissionRequest? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        Notifier.channels(this)
        dropOldPush()
        NotifyService.start(this)
        if (store.configured) openWeb(pathFor(intent)) else showSetup()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        val path = pathFor(intent)
        if (web != null && path != null) web!!.loadUrl(store.url + path)
    }

    private fun pathFor(i: Intent?): String? = when {
        i?.getStringExtra(EXTRA_PATH) != null -> i.getStringExtra(EXTRA_PATH)!!.let { if (it.startsWith("/")) it else "/$it" }
        i?.action == "app.ticklight.phone.SESSION" -> "/?session"
        else -> null
    }

    override fun onResume() {
        super.onResume()
        live = this
        reloadBoard()
    }

    override fun onPause() {
        super.onPause()
        if (live === this) live = null
        CookieManager.getInstance().flush()
        FocusWidget.refresh(applicationContext)
    }

    // ---------- first run ----------
    private fun showSetup(error: String = "") {
        web?.destroy()
        web = null
        val pad = (24 * resources.displayMetrics.density).toInt()
        val url = EditText(this).apply {
            hint = "https://ticklight.example.com"
            setText(store.url.ifEmpty { "https://" })
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            imeOptions = EditorInfo.IME_ACTION_GO
            setTextColor(getColor(R.color.text))
            setHintTextColor(getColor(R.color.muted))
        }
        val msg = TextView(this).apply { text = error; setTextColor(Color.parseColor("#ff7a7a")) }
        val go = Button(this).apply { text = "Connect" }
        val connect = {
            val u = url.text.toString().trim().trimEnd('/').let { if (it.startsWith("http")) it else "https://$it" }
            go.isEnabled = false
            msg.text = "Checking…"
            Api.bg({ check(u) }) { r ->
                go.isEnabled = true
                r.onSuccess { store.url = u; openWeb(null) }
                r.onFailure { msg.text = "Couldn't reach Ticklight there: ${it.message}" }
            }
        }
        go.setOnClickListener { connect() }
        url.setOnEditorActionListener { _, id, _ -> if (id == EditorInfo.IME_ACTION_GO) { connect(); true } else false }
        setContentView(LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(pad, pad, pad, pad)
            addView(TextView(this@MainActivity).apply { text = "✓ Ticklight"; textSize = 28f; setTextColor(getColor(R.color.text)) })
            addView(TextView(this@MainActivity).apply {
                text = "Your server address"; setTextColor(getColor(R.color.muted)); setPadding(0, pad, 0, 0)
            })
            addView(url)
            addView(go)
            addView(msg)
        })
    }

    private fun check(u: String) {
        val c = URL("$u/api/health").openConnection() as HttpURLConnection
        c.connectTimeout = 8000
        c.readTimeout = 8000
        try {
            if (c.responseCode != 200) throw Exception("HTTP ${c.responseCode}")
            if (!c.inputStream.bufferedReader().readText().contains("\"ok\"")) throw Exception("that isn't a Ticklight server")
        } finally {
            c.disconnect()
        }
    }

    // ---------- web app ----------
    @SuppressLint("SetJavaScriptEnabled", "JavascriptInterface")
    private fun openWeb(path: String?) {
        WebView.setWebContentsDebuggingEnabled(true)
        val w = WebView(this)
        web = w
        w.setBackgroundColor(getColor(R.color.bg))
        w.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            mediaPlaybackRequiresUserGesture = false
            userAgentString = "$userAgentString TicklightAndroid/${BuildConfig.VERSION_NAME}"
        }
        // Passkeys (WebAuthn) for the login page. The site must list this app in
        // /.well-known/assetlinks.json; see android/README.md.
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_AUTHENTICATION)) {
            WebSettingsCompat.setWebAuthenticationSupport(w.settings, WebSettingsCompat.WEB_AUTHENTICATION_SUPPORT_FOR_APP)
        }
        CookieManager.getInstance().setAcceptCookie(true)
        w.addJavascriptInterface(Bridge(), "TicklightApp")
        w.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, req: WebResourceRequest): Boolean {
                val u = req.url
                if (u.scheme != "http" && u.scheme != "https") return openExternal(u)
                val server = Uri.parse(store.url).host
                val here = Uri.parse(view.url ?: "").host
                // Stay inside for our server and the login flow (redirects to Authentik and back)
                if (u.host == server || req.isRedirect || (here != null && here != server)) return false
                return openExternal(u)
            }
        }
        w.webChromeClient = object : WebChromeClient() {
            override fun onPermissionRequest(req: PermissionRequest) {
                if (PermissionRequest.RESOURCE_AUDIO_CAPTURE !in req.resources) return req.deny()
                if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
                    req.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
                } else {
                    pendingMic = req
                    requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), REQ_MIC)
                }
            }
        }
        setContentView(w)
        w.loadUrl(store.url + (path ?: "/"))
    }

    private fun openExternal(u: Uri): Boolean {
        try {
            startActivity(Intent(Intent.ACTION_VIEW, u).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        } catch (_: ActivityNotFoundException) {
        }
        return true
    }

    private fun js(code: String) = runOnUiThread { web?.evaluateJavascript(code, null) }

    fun reloadBoard() = js("window.ticklightResume && window.ticklightResume()")
    fun pushChanged() = js("window.ticklightPush && window.ticklightPush()")

    @Deprecated("Activity API")
    override fun onBackPressed() {
        val w = web ?: return super.onBackPressed()
        // Let the page close an open dialog first
        w.evaluateJavascript("window.ticklightBack ? window.ticklightBack() : false") { handled ->
            if (handled == "true") return@evaluateJavascript
            if (w.canGoBack()) w.goBack() else moveTaskToBack(true)
        }
    }

    override fun onRequestPermissionsResult(code: Int, perms: Array<out String>, results: IntArray) {
        val ok = results.isNotEmpty() && results[0] == PackageManager.PERMISSION_GRANTED
        when (code) {
            REQ_MIC -> {
                pendingMic?.let { if (ok) it.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE)) else it.deny() }
                pendingMic = null
            }
            REQ_NOTIFY -> if (ok) turnOn() else {
                store.push = "failed"
                store.pushError = "notifications are blocked for Ticklight in Android settings"
                pushChanged()
            }
        }
    }

    // ---------- notifications ----------
    private fun enablePush() {
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), REQ_NOTIFY)
            return
        }
        turnOn()
    }

    private fun turnOn() {
        store.push = "on"
        store.pushError = ""
        store.inboxAfter = -1  // start from now, not from a backlog
        NotifyService.start(this)
        // Without this, Android's battery saver pauses the connection while the phone sleeps
        if (!NotifyService.batteryOk(this)) {
            runCatching {
                @SuppressLint("BatteryLife")
                val i = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName"))
                startActivity(i)
            }
        }
        pushChanged()
    }

    private fun disablePush() {
        store.push = "off"
        store.pushError = ""
        NotifyService.stop(this)
        pushChanged()
    }

    /** Versions before build 7 used ntfy (UnifiedPush): forget that endpoint on the server. */
    private fun dropOldPush() {
        val old = store.endpoint
        if (old.isEmpty() || store.token.isEmpty()) return
        val api = Api(this)
        Api.bg({ api.post("/api/push/unsubscribe", JSONObject().put("endpoint", old)) }) { r ->
            r.onSuccess { store.endpoint = "" }
        }
    }

    private fun resetServer() {
        disablePush()
        store.token = ""
        store.uid = 0
        CookieManager.getInstance().removeAllCookies(null)
        WebStorage.getInstance().deleteAllData()
        showSetup()
    }

    /** window.TicklightApp in the page. Calls arrive on a background thread. */
    inner class Bridge {
        @JavascriptInterface
        fun info(): String = JSONObject()
            .put("version", BuildConfig.VERSION_NAME)
            .put("token", store.token.isNotEmpty())
            .put("uid", store.uid)
            .put("push", store.push)
            .put("pushError", store.pushError)
            .put("service", true)  // notifications come from the app itself (no ntfy)
            .put("connected", NotifyService.connected)
            .put("batteryOk", NotifyService.batteryOk(this@MainActivity))
            .toString()

        @JavascriptInterface
        fun setToken(token: String, uid: Int) {
            store.token = token
            store.uid = uid
            // Listen for whoever is signed in now
            store.inboxAfter = -1
            runOnUiThread { NotifyService.stop(this@MainActivity); NotifyService.start(this@MainActivity) }
            FocusWidget.refresh(applicationContext)
        }

        @JavascriptInterface
        fun clearToken() {
            store.token = ""
            store.uid = 0
        }

        @JavascriptInterface
        fun enablePush(@Suppress("UNUSED_PARAMETER") vapid: String) = runOnUiThread { this@MainActivity.enablePush() }

        @JavascriptInterface
        fun disablePush() = runOnUiThread { this@MainActivity.disablePush() }

        @JavascriptInterface
        fun resetServer() = runOnUiThread { this@MainActivity.resetServer() }

        @JavascriptInterface
        fun openExternal(url: String) {
            runOnUiThread { this@MainActivity.openExternal(Uri.parse(url)) }
        }

        @JavascriptInterface
        fun refreshWidget() = FocusWidget.refresh(applicationContext)
    }
}
