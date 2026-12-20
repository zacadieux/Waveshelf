package com.cadicarp.waveshelf

import android.app.AlertDialog
import android.content.Context
import android.content.Intent
import android.content.pm.PackageInfo
import android.content.pm.PackageManager
import android.content.pm.Signature
import android.net.Uri
import android.os.Build
import android.provider.Settings
import android.widget.FrameLayout
import android.widget.ProgressBar
import android.widget.Toast
import androidx.core.content.FileProvider
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.concurrent.thread

/**
 * Built-in updater. New versions are published as GitHub releases on zacadieux/Waveshelf,
 * tagged android-vX.Y.Z, with the APK and its SHA-256 checksum attached.
 *
 * Before installing, the download is checked against the published checksum and must be
 * signed with the same key as the installed app.
 */
object Updater {
    private const val RELEASES = "https://api.github.com/repos/zacadieux/Waveshelf/releases?per_page=30"
    private const val TAG_PREFIX = "android-v"
    private const val CHECK_EVERY_MS = 6 * 60 * 60 * 1000L
    private const val DIALOG_THEME = android.R.style.Theme_Material_Dialog_Alert

    data class Release(
        val version: String,
        val notes: String,
        val apkUrl: String,
        val shaUrl: String?,
        val size: Long,
    )

    /** APK waiting for the user to allow "install unknown apps". */
    private var pendingApk: File? = null

    fun checkInBackground(a: MainActivity) {
        val last = Prefs.of(a).getLong("last_update_check", 0)
        if (System.currentTimeMillis() - last >= CHECK_EVERY_MS) check(a, manual = false)
    }

    fun check(a: MainActivity, manual: Boolean) {
        if (manual) toast(a, "Checking for updates…")
        thread {
            val result = runCatching { latest() }
            a.runOnUiThread {
                if (a.isFinishing || a.isDestroyed) return@runOnUiThread
                Prefs.of(a).edit().putLong("last_update_check", System.currentTimeMillis()).apply()
                result.onFailure { if (manual) toast(a, "Couldn't check for updates: ${it.message}") }
                result.onSuccess { rel ->
                    val current = BuildConfig.VERSION_NAME
                    when {
                        rel == null ->
                            if (manual) toast(a, "No app updates have been published yet. You have version $current.")
                        !isNewer(rel.version, current) ->
                            if (manual) toast(a, "Waveshelf is up to date (version $current).")
                        !manual && Prefs.of(a).getString("skipped_version", null) == rel.version -> Unit
                        else -> offer(a, rel)
                    }
                }
            }
        }
    }

    /** Newest published Android release, or null if there isn't one yet. */
    fun latest(): Release? {
        val conn = open(RELEASES)
        if (conn.responseCode != 200) throw IOException("GitHub answered ${conn.responseCode}")
        val releases = JSONArray(conn.inputStream.bufferedReader().use { it.readText() })
        for (i in 0 until releases.length()) {
            val r = releases.getJSONObject(i)
            if (r.optBoolean("draft") || r.optBoolean("prerelease")) continue
            val tag = r.optString("tag_name")
            if (!tag.startsWith(TAG_PREFIX)) continue
            val assets = r.optJSONArray("assets") ?: continue
            var apk: JSONObject? = null
            var sha: String? = null
            for (j in 0 until assets.length()) {
                val asset = assets.getJSONObject(j)
                val name = asset.optString("name")
                if (name.endsWith(".apk")) apk = asset
                if (name.endsWith(".apk.sha256")) sha = asset.optString("browser_download_url")
            }
            if (apk == null) continue
            return Release(
                version = tag.removePrefix(TAG_PREFIX),
                notes = r.optString("body").trim(),
                apkUrl = apk.getString("browser_download_url"),
                shaUrl = sha,
                size = apk.optLong("size"),
            )
        }
        return null
    }

    fun isNewer(candidate: String, current: String): Boolean {
        fun parts(v: String) = (v.substringBefore("-").split(".").map { it.toIntOrNull() ?: 0 } + listOf(0, 0, 0)).take(3)
        val c = parts(candidate)
        val o = parts(current)
        for (i in 0..2) if (c[i] != o[i]) return c[i] > o[i]
        return current.contains("-") && !candidate.contains("-") // 1.0.0 is newer than 1.0.0-dev
    }

    private fun offer(a: MainActivity, rel: Release) {
        val notes = rel.notes.lines().filterNot { it.startsWith("#") }.joinToString("\n").trim()
        AlertDialog.Builder(a, DIALOG_THEME)
            .setTitle("Waveshelf ${rel.version} is ready")
            .setMessage("You have version ${BuildConfig.VERSION_NAME}." + if (notes.isNotEmpty()) "\n\n${notes.take(1500)}" else "")
            .setPositiveButton("Update now") { _, _ -> download(a, rel) }
            .setNegativeButton("Later", null)
            .setNeutralButton("Skip this version") { _, _ ->
                Prefs.of(a).edit().putString("skipped_version", rel.version).apply()
            }
            .show()
    }

    private fun download(a: MainActivity, rel: Release) {
        val bar = ProgressBar(a, null, android.R.attr.progressBarStyleHorizontal).apply {
            max = 100
            isIndeterminate = rel.size <= 0
        }
        val box = FrameLayout(a).apply {
            setPadding(a.dp(24), a.dp(16), a.dp(24), a.dp(4))
            addView(bar)
        }
        val cancelled = AtomicBoolean(false)
        val dialog = AlertDialog.Builder(a, DIALOG_THEME)
            .setTitle("Downloading Waveshelf ${rel.version}")
            .setView(box)
            .setCancelable(false)
            .setNegativeButton("Cancel") { _, _ -> cancelled.set(true) }
            .show()

        thread {
            val result = runCatching {
                val dir = File(a.cacheDir, "updates").apply {
                    mkdirs()
                    listFiles()?.forEach { it.delete() }
                }
                val file = File(dir, "Waveshelf-${rel.version}.apk")
                val digest = MessageDigest.getInstance("SHA-256")
                val conn = open(rel.apkUrl, accept = "application/octet-stream")
                if (conn.responseCode != 200) throw IOException("download failed (${conn.responseCode})")
                val total = conn.contentLengthLong.takeIf { it > 0 } ?: rel.size
                conn.inputStream.use { input ->
                    file.outputStream().use { out ->
                        val buf = ByteArray(64 * 1024)
                        var done = 0L
                        var lastPct = -1
                        while (true) {
                            if (cancelled.get()) throw IOException("cancelled")
                            val n = input.read(buf)
                            if (n < 0) break
                            out.write(buf, 0, n)
                            digest.update(buf, 0, n)
                            done += n
                            if (total > 0) {
                                val pct = (done * 100 / total).toInt()
                                if (pct != lastPct) {
                                    lastPct = pct
                                    a.runOnUiThread { bar.isIndeterminate = false; bar.progress = pct }
                                }
                            }
                        }
                    }
                }
                val actual = digest.digest().toHex()
                rel.shaUrl?.let { url ->
                    val expected = open(url).inputStream.bufferedReader().use { it.readText() }
                        .trim().split(Regex("\\s+")).first().lowercase()
                    if (expected != actual) throw IOException("the download was damaged (checksum mismatch). Try again.")
                }
                if (!sameSigner(a, file)) {
                    throw IOException("this version is signed with a different key than the one installed. Uninstall this copy of Waveshelf, then install the update from GitHub.")
                }
                file
            }
            a.runOnUiThread {
                if (dialog.isShowing) dialog.dismiss()
                if (cancelled.get() || a.isFinishing) return@runOnUiThread
                result.onSuccess { install(a, it) }
                    .onFailure { toast(a, "Update failed: ${it.message}") }
            }
        }
    }

    private fun install(a: MainActivity, file: File) {
        if (!a.packageManager.canRequestPackageInstalls()) {
            pendingApk = file
            toast(a, "Allow Waveshelf to install updates, then go back to the app.")
            a.startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${a.packageName}")))
            return
        }
        pendingApk = null
        val uri = FileProvider.getUriForFile(a, "${a.packageName}.files", file)
        a.startActivity(
            Intent(Intent.ACTION_VIEW)
                .setDataAndType(uri, "application/vnd.android.package-archive")
                .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
        )
    }

    /** Called from onResume: continue an install after the user visited the "unknown apps" setting. */
    fun resumePendingInstall(a: MainActivity) {
        val file = pendingApk ?: return
        if (a.packageManager.canRequestPackageInstalls()) {
            install(a, file)
        } else {
            pendingApk = null
            toast(a, "The update wasn't installed. Allow installs for Waveshelf, then check for updates again in Settings.")
        }
    }

    // ------------------------------------------------------------------ helpers

    private fun open(url: String, accept: String = "application/vnd.github+json"): HttpURLConnection =
        (URL(url).openConnection() as HttpURLConnection).apply {
            connectTimeout = 15_000
            readTimeout = 30_000
            instanceFollowRedirects = true
            setRequestProperty("User-Agent", "Waveshelf-Android/${BuildConfig.VERSION_NAME}")
            setRequestProperty("Accept", accept)
        }

    @Suppress("DEPRECATION")
    private fun signers(info: PackageInfo?): Set<String> {
        if (info == null) return emptySet()
        val sigs: Array<Signature>? = if (Build.VERSION.SDK_INT >= 28) {
            info.signingInfo?.let { if (it.hasMultipleSigners()) it.apkContentsSigners else it.signingCertificateHistory }
        } else info.signatures
        return sigs?.map { MessageDigest.getInstance("SHA-256").digest(it.toByteArray()).toHex() }?.toSet() ?: emptySet()
    }

    @Suppress("DEPRECATION")
    private fun sameSigner(c: Context, apk: File): Boolean {
        val pm = c.packageManager
        val flags = if (Build.VERSION.SDK_INT >= 28) PackageManager.GET_SIGNING_CERTIFICATES else PackageManager.GET_SIGNATURES
        val archive = pm.getPackageArchiveInfo(apk.path, flags) ?: return false
        if (archive.packageName != c.packageName) return false
        val downloaded = signers(archive)
        val installed = signers(pm.getPackageInfo(c.packageName, flags))
        // If Android can't tell us, let the system installer make the final check.
        return downloaded.isEmpty() || installed.isEmpty() || downloaded.intersect(installed).isNotEmpty()
    }

    private fun ByteArray.toHex() = joinToString("") { "%02x".format(it) }

    private fun toast(c: Context, msg: String) = Toast.makeText(c, msg, Toast.LENGTH_LONG).show()
}
