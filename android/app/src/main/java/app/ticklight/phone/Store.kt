package app.ticklight.phone

import android.content.Context

/** Server address, device token and notification state. */
class Store(context: Context) {
    private val p = context.applicationContext.getSharedPreferences("ticklight", Context.MODE_PRIVATE)

    var url: String
        get() = p.getString("url", null) ?: BuildConfig.DEFAULT_URL.trimEnd('/')
        set(v) = p.edit().putString("url", v.trim().trimEnd('/')).apply()

    var token: String
        get() = p.getString("token", "") ?: ""
        set(v) = p.edit().putString("token", v).apply()

    var uid: Int
        get() = p.getInt("uid", 0)
        set(v) = p.edit().putInt("uid", v).apply()

    /** Push endpoint left by app versions that used ntfy (UnifiedPush); removed from the server once. */
    var endpoint: String
        get() = p.getString("endpoint", "") ?: ""
        set(v) = p.edit().putString("endpoint", v).apply()

    /** on | off | failed. Older versions also stored pending / no-distributor; those count as off. */
    var push: String
        get() = (p.getString("push", "off") ?: "off").let { if (it == "on" || it == "failed") it else "off" }
        set(v) = p.edit().putString("push", v).apply()

    /** Last notification id this phone has seen; -1 = ask the server where to start. */
    var inboxAfter: Long
        get() = p.getLong("inbox_after", -1)
        set(v) = p.edit().putLong("inbox_after", v).apply()

    var pushError: String
        get() = p.getString("push_error", "") ?: ""
        set(v) = p.edit().putString("push_error", v).apply()

    val configured get() = url.startsWith("http")
}
