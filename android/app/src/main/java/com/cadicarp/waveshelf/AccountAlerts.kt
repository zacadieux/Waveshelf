package com.cadicarp.waveshelf

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.webkit.CookieManager
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import android.app.job.JobInfo
import android.app.job.JobParameters
import android.app.job.JobScheduler
import android.app.job.JobService
import android.content.ComponentName
import org.json.JSONArray
import java.net.HttpURLConnection
import java.net.URL

/**
 * Tells admins when someone asks for an account, even with the app closed: every 15 minutes
 * (Android's shortest repeat) it asks the server for accounts waiting for approval and posts a
 * notification for new ones. Turned on by the page when an admin is signed in, off otherwise.
 */
object AccountAlerts {
    private const val JOB_ID = 4200
    private const val CHANNEL = "accounts"
    private const val NOTIFICATION_ID = 4201
    const val OPEN_SETTINGS = "open_settings"

    fun enable(c: Context, on: Boolean) {
        val js = c.getSystemService(JobScheduler::class.java)
        if (!on) {
            js.cancel(JOB_ID)
            Prefs.of(c).edit().remove("accounts_told").apply()
            return
        }
        if (js.getPendingJob(JOB_ID) != null) return
        js.schedule(JobInfo.Builder(JOB_ID, ComponentName(c, Check::class.java))
            .setPeriodic(15 * 60 * 1000L)
            .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
            .setPersisted(true)
            .build())
    }

    /** The page already tells the admin about these while it's open; don't notify again for them. */
    fun markTold(c: Context, ids: Collection<Int>) {
        Prefs.of(c).edit().putString("accounts_told", ids.joinToString(",")).apply()
    }

    private fun told(c: Context): Set<Int> =
        Prefs.of(c).getString("accounts_told", "")!!.split(",").mapNotNull { it.toIntOrNull() }.toSet()

    class Check : JobService() {
        override fun onStartJob(params: JobParameters): Boolean {
            Thread {
                try { check(applicationContext) } catch (_: Exception) { }
                jobFinished(params, false)
            }.start()
            return true
        }

        override fun onStopJob(params: JobParameters): Boolean = true
    }

    private fun check(c: Context) {
        if (MainActivity.visibleNow) return  // the page shows it
        val server = Prefs.server(c) ?: return
        val token = CookieManager.getInstance().getCookie(server)
            ?.split(";")?.map { it.trim() }?.firstOrNull { it.startsWith("ws_session=") }
            ?.substringAfter("=") ?: return
        val conn = (URL("${server.trimEnd('/')}/api/admin/pending").openConnection() as HttpURLConnection).apply {
            connectTimeout = 10_000; readTimeout = 10_000
            setRequestProperty("Authorization", "Bearer $token")
        }
        if (conn.responseCode != 200) return  // signed out, no longer an admin, or server away: try next time
        val arr = JSONArray(conn.inputStream.bufferedReader().readText())
        val waiting = (0 until arr.length()).map { arr.getJSONObject(it) }
        val known = told(c)
        val fresh = waiting.filter { it.getInt("id") !in known }
        markTold(c, waiting.map { it.getInt("id") })
        if (fresh.isNotEmpty()) notify(c, fresh.map { it.getString("username") })
    }

    private fun notify(c: Context, names: List<String>) {
        if (Build.VERSION.SDK_INT >= 33 &&
            c.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) return
        val nm = c.getSystemService(NotificationManager::class.java)
        if (Build.VERSION.SDK_INT >= 26 && nm.getNotificationChannel(CHANNEL) == null) {
            nm.createNotificationChannel(NotificationChannel(CHANNEL, "Account requests", NotificationManager.IMPORTANCE_DEFAULT)
                .apply { description = "When someone asks for an account on your Waveshelf server" })
        }
        val open = PendingIntent.getActivity(
            c, 0, Intent(c, MainActivity::class.java).putExtra(OPEN_SETTINGS, true)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val text = if (names.size == 1) "${names[0]} is asking for an account" else "${names.size} people are asking for accounts"
        val n = NotificationCompat.Builder(c, CHANNEL)
            .setSmallIcon(R.drawable.ic_stat_waveshelf)
            .setContentTitle("New account request")
            .setContentText("$text. Tap to approve or decline.")
            .setContentIntent(open)
            .setAutoCancel(true)
            .build()
        try { NotificationManagerCompat.from(c).notify(NOTIFICATION_ID, n) } catch (_: SecurityException) { }
    }
}
