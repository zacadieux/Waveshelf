package com.cadicarp.waveshelf

import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.webkit.JavascriptInterface
import androidx.media3.common.C
import androidx.media3.common.MediaItem
import androidx.media3.common.MediaMetadata
import androidx.media3.common.PlaybackException
import androidx.media3.common.Player
import androidx.media3.session.MediaController
import org.json.JSONObject

/**
 * Exposed to the Waveshelf page as `window.WaveshelfAndroid`.
 *
 * The page keeps its own queue, shuffle and repeat logic; it hands each song to Android to play
 * (plus a hint of what comes next, so the next song starts gaplessly even with the screen off).
 * Player events are sent back to the page through `window.__wsNative.emit(type, state)`.
 */
class NativeBridge(private val activity: MainActivity) {

    companion object {
        private const val FADE_MS = 8_000L
    }

    private val main = Handler(Looper.getMainLooper())
    private var controller: MediaController? = null
    private val pending = ArrayDeque<(MediaController) -> Unit>()
    private var metadataSent = false

    @Volatile
    private var stateJson = "{}"

    /** Volume for each queued song (volume leveling), applied when Android moves on to it by itself. */
    private val itemVolume = HashMap<String, Float>()

    // ------------------------------------------------------------------ sleep timer
    private var sleepFadeFrom = -1f
    private var sleepAt = 0L
    private val sleepTick = object : Runnable {
        override fun run() {
            val c = controller ?: return
            val left = sleepAt - System.currentTimeMillis()
            if (left > FADE_MS) {
                main.postDelayed(this, (left - FADE_MS).coerceAtMost(60_000L))
                return
            }
            if (left > 0) {  // fade out over the last few seconds
                if (sleepFadeFrom < 0f) sleepFadeFrom = c.volume
                c.volume = sleepFadeFrom * left / FADE_MS
                main.postDelayed(this, 250L)
                return
            }
            c.pause()
            if (sleepFadeFrom >= 0f) c.volume = sleepFadeFrom
            sleepFadeFrom = -1f
            sleepAt = 0L
            emit("sleep")
        }
    }

    /** Sends progress to the page: twice a second when visible, every 5 s in the background. */
    private val ticker = object : Runnable {
        override fun run() {
            val c = controller
            if (c != null && c.playWhenReady) emit("timeupdate")
            main.postDelayed(this, if (activity.isVisible) 500L else 5000L)
        }
    }

    fun onControllerReady(c: MediaController) {
        controller = c
        c.addListener(playerListener)
        while (pending.isNotEmpty()) pending.removeFirst().invoke(c)
        updateState()
        main.removeCallbacks(ticker)
        main.post(ticker)
    }

    fun release() {
        main.removeCallbacks(ticker)
        main.removeCallbacks(sleepTick)
        controller?.removeListener(playerListener)
        controller = null
    }

    private fun withPlayer(block: (MediaController) -> Unit) {
        main.post {
            val c = controller
            if (c != null) block(c) else pending.addLast(block)
        }
    }

    // ------------------------------------------------------------------ called from the page

    @JavascriptInterface
    fun isAndroidApp(): Boolean = true

    /** Equalizer settings from the page: {"on": true, "gains": [dB x5]}. Kept for the next start too. */
    @JavascriptInterface
    fun setEq(json: String) {
        Eq.save(activity, json)
        PlaybackService.current?.refreshEq()
    }

    @JavascriptInterface
    fun appVersion(): String = BuildConfig.VERSION_NAME

    @JavascriptInterface
    fun state(): String = stateJson

    /** {url, meta:{title, artist, album, artwork}, next:{url, meta}|null} — loads paused. */
    @JavascriptInterface
    fun load(json: String) = withPlayer { c ->
        val o = JSONObject(json)
        val items = mutableListOf(mediaItem(o))
        o.optJSONObject("next")?.let { items.add(mediaItem(it)) }
        if (o.has("volume")) c.volume = o.optDouble("volume", 1.0).toFloat().coerceIn(0f, 1f)
        metadataSent = false
        c.playWhenReady = false
        c.setMediaItems(items, 0, 0L)
        c.prepare()
    }

    /** Replace whatever is queued after the current song with the page's next song (or nothing). */
    @JavascriptInterface
    fun setNext(json: String?) = withPlayer { c ->
        if (c.mediaItemCount == 0) return@withPlayer
        val idx = c.currentMediaItemIndex
        if (c.mediaItemCount > idx + 1) c.removeMediaItems(idx + 1, c.mediaItemCount)
        if (idx > 0) c.removeMediaItems(0, idx) // drop songs that already finished
        if (!json.isNullOrBlank() && json != "null") c.addMediaItem(mediaItem(JSONObject(json)))
    }

    @JavascriptInterface
    fun play() = withPlayer { c ->
        if (c.playbackState == Player.STATE_IDLE) c.prepare()
        c.play()
    }

    @JavascriptInterface
    fun pause() = withPlayer { it.pause() }

    /** The page counts time from the start of the file; a song cut to skip its silent start begins later. */
    @JavascriptInterface
    fun seek(seconds: Double) = withPlayer { c ->
        val skip = clipStart[c.currentMediaItem?.mediaId] ?: 0L
        c.seekTo(((seconds * 1000).toLong() - skip).coerceAtLeast(0))
    }

    /** Lets the page know this app version skips songs' silent ends itself. */
    @JavascriptInterface
    fun canClip(): Boolean = true

    @JavascriptInterface
    fun setVolume(volume: Double) = withPlayer { it.volume = volume.toFloat().coerceIn(0f, 1f) }

    /** Stop playing (with a short fade) after this many seconds; 0 cancels. Runs even with the screen off. */
    @JavascriptInterface
    fun sleepIn(seconds: Double) = withPlayer { c ->
        main.removeCallbacks(sleepTick)
        if (sleepAt != 0L && sleepFadeFrom >= 0f) c.volume = sleepFadeFrom  // cancelled mid-fade
        sleepFadeFrom = -1f
        sleepAt = if (seconds > 0) System.currentTimeMillis() + (seconds * 1000).toLong() else 0L
        if (sleepAt != 0L) main.post(sleepTick)
    }

    @JavascriptInterface
    fun setRate(rate: Double) = withPlayer { it.setPlaybackSpeed(rate.toFloat().coerceIn(0.5f, 3f)) }

    @JavascriptInterface
    fun stop() = withPlayer { it.stop(); it.clearMediaItems() }

    @JavascriptInterface
    fun checkForUpdates() {
        main.post { Updater.check(activity, manual = true) }
    }

    @JavascriptInterface
    fun setAdminAlerts(on: Boolean) {
        main.post { activity.setAdminAlerts(on) }
    }

    /** The page told the admin about these accounts already. */
    @JavascriptInterface
    fun accountsTold(json: String) {
        val arr = org.json.JSONArray(json)
        AccountAlerts.markTold(activity, (0 until arr.length()).map { arr.getInt(it) })
    }

    @JavascriptInterface
    fun changeServer() {
        main.post { activity.changeServer() }
    }

    // ------------------------------------------------------------------ player -> page

    private val playerListener = object : Player.Listener {
        override fun onPlayWhenReadyChanged(playWhenReady: Boolean, reason: Int) {
            emit(if (playWhenReady) "play" else "pause")
        }

        override fun onPlaybackStateChanged(playbackState: Int) {
            when (playbackState) {
                Player.STATE_READY -> if (!metadataSent) {
                    metadataSent = true
                    emit("loadedmetadata")
                }
                Player.STATE_ENDED -> emit("ended")
                else -> updateState()
            }
        }

        override fun onMediaItemTransition(mediaItem: MediaItem?, reason: Int) {
            if (reason == Player.MEDIA_ITEM_TRANSITION_REASON_AUTO ||
                reason == Player.MEDIA_ITEM_TRANSITION_REASON_REPEAT
            ) {
                metadataSent = true
                // volume leveling for the song Android just moved on to (the page may be asleep)
                mediaItem?.mediaId?.let { id -> itemVolume[id]?.let { v -> if (sleepAt == 0L) controller?.volume = v } }
                emit("advanced")
            }
        }

        override fun onPlayerError(error: PlaybackException) {
            emit("error")
        }
    }

    /** Must be called on the main thread. */
    fun emit(type: String) {
        updateState()
        activity.webView?.evaluateJavascript(
            "window.__wsNative&&window.__wsNative.emit(${JSONObject.quote(type)},$stateJson)", null
        )
    }

    private fun updateState() {
        val c = controller ?: return
        val dur = c.duration
        val skip = clipStart[c.currentMediaItem?.mediaId] ?: 0L  // report times from the start of the file
        stateJson = JSONObject()
            .put("src", c.currentMediaItem?.mediaId ?: "")
            .put("pos", (c.currentPosition + skip) / 1000.0)
            .put("dur", if (dur == C.TIME_UNSET) -1.0 else (dur + skip) / 1000.0)
            .put("paused", !c.playWhenReady)
            .put("buffering", c.playbackState == Player.STATE_BUFFERING)
            .toString()
    }

    private val clipStart = HashMap<String, Long>()  // mediaId -> ms skipped at its start

    private fun mediaItem(o: JSONObject): MediaItem {
        val url = o.getString("url")
        if (o.has("volume")) {
            if (itemVolume.size > 200) itemVolume.clear()
            itemVolume[url] = o.optDouble("volume", 1.0).toFloat().coerceIn(0f, 1f)
        }
        val meta = o.optJSONObject("meta") ?: JSONObject()
        val md = MediaMetadata.Builder()
            .setTitle(meta.optString("title").ifEmpty { null })
            .setArtist(meta.optString("artist").ifEmpty { null })
            .setAlbumTitle(meta.optString("album").ifEmpty { null })
        meta.optString("artwork").ifEmpty { null }?.let { md.setArtworkUri(Uri.parse(activity.authorize(it))) }
        val b = MediaItem.Builder()
            .setMediaId(url)
            .setUri(activity.authorize(url))
            .setMediaMetadata(md.build())
        // {start, end} in seconds: play only that part (skips the song's silent start and end)
        val clip = o.optJSONObject("clip")
        if (clip != null) {
            val startMs = (clip.optDouble("start", 0.0) * 1000).toLong().coerceAtLeast(0)
            val endMs = (clip.optDouble("end", 0.0) * 1000).toLong()
            val cfg = MediaItem.ClippingConfiguration.Builder().setStartPositionMs(startMs)
            if (endMs > startMs + 1000) cfg.setEndPositionMs(endMs)
            b.setClippingConfiguration(cfg.build())
            if (clipStart.size > 200) clipStart.clear()
            clipStart[url] = startMs
        } else clipStart.remove(url)
        return b.build()
    }
}
