package app.ticklight.phone

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.Network
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.os.SystemClock
import org.json.JSONObject

/** Ticklight's own notification delivery, no push app needed: keeps a long-poll open to
 *  /api/app/inbox and shows whatever the server sends. Runs as a foreground service so Android
 *  leaves it alone; its own notification sits silently at the bottom of the shade. */
class NotifyService : Service() {
    companion object {
        private const val CHANNEL = "connection"
        private const val FG_ID = 7
        @Volatile var connected = false
            private set

        /** Start if notifications are on. Safe to call often (app open, boot, widget update). */
        fun start(ctx: Context) {
            val store = Store(ctx)
            if (store.push != "on" || store.token.isEmpty()) return
            runCatching { ctx.startForegroundService(Intent(ctx, NotifyService::class.java)) }
        }

        fun stop(ctx: Context) {
            ctx.stopService(Intent(ctx, NotifyService::class.java))
            connected = false
        }

        fun batteryOk(ctx: Context): Boolean =
            ctx.getSystemService(PowerManager::class.java).isIgnoringBatteryOptimizations(ctx.packageName)
    }

    private val store by lazy { Store(this) }
    private var worker: Thread? = null
    @Volatile private var running = false
    private val nap = Object()
    private var netCallback: ConnectivityManager.NetworkCallback? = null
    private var shown = ""

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        getSystemService(NotificationManager::class.java).createNotificationChannel(
            NotificationChannel(CHANNEL, "Connection (hide me)", NotificationManager.IMPORTANCE_MIN).apply {
                description = "Android requires this while Ticklight listens for reminders. Long-press it to hide."
                setShowBadge(false)
            })
        val n = status("Listening for reminders")
        if (Build.VERSION.SDK_INT >= 34) startForeground(FG_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_REMOTE_MESSAGING)
        else startForeground(FG_ID, n)
        // Retry right away when the phone gets a network back instead of waiting out the backoff
        netCallback = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) = wake()
        }.also { runCatching { getSystemService(ConnectivityManager::class.java).registerDefaultNetworkCallback(it) } }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (store.push != "on" || store.token.isEmpty()) {
            stopSelf()
            return START_NOT_STICKY
        }
        if (worker?.isAlive != true) {
            running = true
            worker = Thread(::loop, "ticklight-notify").apply { isDaemon = true; start() }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        running = false
        connected = false
        wake()
        worker?.interrupt()
        netCallback?.let { runCatching { getSystemService(ConnectivityManager::class.java).unregisterNetworkCallback(it) } }
        super.onDestroy()
    }

    private fun loop() {
        val api = Api(this)
        var backoff = 5_000L
        var wait = 50          // seconds the server holds the request; lowered if a proxy cuts it off
        while (running) {
            val started = SystemClock.elapsedRealtime()
            try {
                val after = store.inboxAfter
                val path = if (after < 0) "/api/app/inbox" else "/api/app/inbox?after=$after&wait=$wait"
                val r = JSONObject(api.call("GET", path, readTimeoutMs = (wait + 20) * 1000))
                val items = r.optJSONArray("items")
                for (i in 0 until (items?.length() ?: 0)) {
                    runCatching { Notifier.show(this, items!!.getJSONObject(i).getJSONObject("payload")) }
                }
                if ((items?.length() ?: 0) > 0) {
                    FocusWidget.refresh(applicationContext)
                    MainActivity.live?.reloadBoard()
                }
                store.inboxAfter = r.optLong("last", after)
                backoff = 5_000L
                setConnected(true, "")
            } catch (e: ApiError) {
                if (e.code == 401) {
                    setConnected(false, "signed out. Open Ticklight to sign in again")
                    sleep(300_000L)
                } else {
                    setConnected(false, "the server said ${e.code}")
                    sleep(backoff); backoff = minOf(backoff * 2, 300_000L)
                }
            } catch (e: Exception) {
                if (!running) break
                val held = SystemClock.elapsedRealtime() - started
                // Something between here and the server (proxy) dropped a long request: hold shorter ones
                if (held > 20_000 && wait > 15) { wait = maxOf(15, wait / 2); continue }
                setConnected(false, "can't reach the server (${e.message ?: e.javaClass.simpleName})")
                sleep(backoff); backoff = minOf(backoff * 2, 300_000L)
            }
        }
    }

    private fun setConnected(ok: Boolean, error: String) {
        val changed = connected != ok || store.pushError != error
        connected = ok
        store.pushError = error
        if (!changed) return
        val text = if (ok) "Listening for reminders" else "Reconnecting: $error"
        if (text != shown) getSystemService(NotificationManager::class.java).notify(FG_ID, status(text))
        MainActivity.live?.pushChanged()
    }

    private fun status(text: String): Notification {
        shown = text
        return Notification.Builder(this, CHANNEL)
            .setSmallIcon(R.drawable.ic_stat)
            .setColor(getColor(R.color.accent))
            .setContentTitle(text)
            .setOngoing(true)
            .setShowWhen(false)
            .setContentIntent(Notifier.openApp(this, "/", FG_ID))
            .build()
    }

    private fun sleep(ms: Long) {
        synchronized(nap) { runCatching { nap.wait(ms) } }
    }

    private fun wake() {
        synchronized(nap) { nap.notifyAll() }
    }
}
