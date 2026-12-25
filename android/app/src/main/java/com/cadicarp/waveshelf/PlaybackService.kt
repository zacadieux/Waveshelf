package com.cadicarp.waveshelf

import android.app.PendingIntent
import android.content.Intent
import android.media.AudioManager
import android.os.Handler
import android.os.Looper
import androidx.media3.common.AudioAttributes
import androidx.media3.common.C
import androidx.media3.common.ForwardingPlayer
import androidx.media3.common.MediaItem
import androidx.media3.common.Player
import androidx.media3.exoplayer.ExoPlayer
import android.os.Bundle
import androidx.media3.session.CommandButton
import androidx.media3.session.DefaultMediaNotificationProvider
import androidx.media3.session.SessionCommand
import androidx.media3.session.SessionResult
import com.google.common.collect.ImmutableList
import com.google.common.util.concurrent.Futures
import com.google.common.util.concurrent.ListenableFuture
import androidx.media3.session.MediaSession
import androidx.media3.session.MediaSessionService

/**
 * Keeps music playing in the background and owns the media notification, lock-screen,
 * headphone, Bluetooth and car controls.
 *
 * The web player (running in the app's WebView) decides what plays next, so "next" and
 * "previous" presses from those controls are forwarded to it through [onRemoteCommand].
 */
class PlaybackService : MediaSessionService() {

    companion object {
        /** The running service, so the page's equalizer changes can reach it. */
        @Volatile var current: PlaybackService? = null

        private val SKIP_30 = SessionCommand("waveshelf.SKIP_30", Bundle.EMPTY)
        private val BACK_15 = SessionCommand("waveshelf.BACK_15", Bundle.EMPTY)

        /** Set by MainActivity while the Waveshelf page is loaded. Returns true if the page handled it. */
        var onRemoteCommand: ((String) -> Boolean)? = null

        /** After another app took the audio, resume once it's been quiet this long... */
        private const val QUIET_MS = 1_200L
        /** ...but only within this long of being interrupted (after that, leave it paused). */
        private const val RESUME_WINDOW_MS = 45_000L
    }

    private var session: MediaSession? = null

    // ------------------------------------------------------------------ resume after an interruption
    // Brief interruptions (most notification sounds, navigation prompts) only duck or pause the music
    // for a moment, and ExoPlayer resumes by itself. Some apps instead take the audio outright for a short
    // sound, which Android treats like another music app starting: playback stops for good. For those, watch
    // for the other sound to finish and resume, unless another music/video app keeps playing or the
    // listener pauses or presses play themselves.
    private val main = Handler(Looper.getMainLooper())
    private val audioManager by lazy { getSystemService(AudioManager::class.java) }
    private var interruptedAt = 0L
    private var quietSince = 0L
    private var exoRef: ExoPlayer? = null
    private val resumeWatch = object : Runnable {
        override fun run() {
            val exo = exoRef ?: return
            val now = System.currentTimeMillis()
            if (interruptedAt == 0L || exo.playWhenReady) return
            if (now - interruptedAt > RESUME_WINDOW_MS) { interruptedAt = 0L; return }
            if (audioManager?.isMusicActive == true) {
                quietSince = 0L  // something else is still playing
            } else if (quietSince == 0L) {
                quietSince = now
            } else if (now - quietSince >= QUIET_MS) {
                interruptedAt = 0L
                exo.play()  // asks Android for the audio again
                return
            }
            main.postDelayed(this, 400L)
        }
    }
    private val interruptionListener = object : Player.Listener {
        override fun onPlayWhenReadyChanged(playWhenReady: Boolean, reason: Int) {
            main.removeCallbacks(resumeWatch)
            if (!playWhenReady && reason == Player.PLAY_WHEN_READY_CHANGE_REASON_AUDIO_FOCUS_LOSS) {
                interruptedAt = System.currentTimeMillis()
                quietSince = 0L
                main.postDelayed(resumeWatch, 800L)
            } else {
                interruptedAt = 0L  // playing again, or paused on purpose (button, headphones unplugged)
            }
        }
    }

    override fun onCreate() {
        super.onCreate()
        val exo = ExoPlayer.Builder(this)
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(C.USAGE_MEDIA)
                    .setContentType(C.AUDIO_CONTENT_TYPE_MUSIC)
                    .build(),
                /* handleAudioFocus = */ true
            )
            .setHandleAudioBecomingNoisy(true) // pause when headphones are unplugged
            .setWakeMode(C.WAKE_MODE_NETWORK)
            .build()
        exoRef = exo
        exo.addListener(interruptionListener)
        current = this
        // Equalizer: follows the player's audio session (it changes when playback restarts).
        exo.addListener(object : Player.Listener {
            override fun onAudioSessionIdChanged(audioSessionId: Int) = Eq.attach(this@PlaybackService, audioSessionId)
        })
        Eq.attach(this, exo.audioSessionId)

        val extraCommands = setOf(
            Player.COMMAND_SEEK_TO_NEXT, Player.COMMAND_SEEK_TO_NEXT_MEDIA_ITEM,
            Player.COMMAND_SEEK_TO_PREVIOUS, Player.COMMAND_SEEK_TO_PREVIOUS_MEDIA_ITEM
        )
        val player = object : ForwardingPlayer(exo) {
            override fun getAvailableCommands(): Player.Commands =
                super.getAvailableCommands().buildUpon().addAll(*extraCommands.toIntArray()).build()

            override fun isCommandAvailable(command: Int): Boolean =
                command in extraCommands || super.isCommandAvailable(command)

            override fun seekToNext() {
                if (onRemoteCommand?.invoke("nexttrack") != true) super.seekToNext()
            }

            override fun seekToNextMediaItem() {
                if (onRemoteCommand?.invoke("nexttrack") != true) super.seekToNextMediaItem()
            }

            override fun seekToPrevious() {
                if (onRemoteCommand?.invoke("previoustrack") != true) super.seekToPrevious()
            }

            override fun seekToPreviousMediaItem() {
                if (onRemoteCommand?.invoke("previoustrack") != true) super.seekToPreviousMediaItem()
            }
        }

        val openApp = PendingIntent.getActivity(
            this, 0,
            Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        val callback = object : MediaSession.Callback {
            override fun onConnect(session: MediaSession, controller: MediaSession.ControllerInfo): MediaSession.ConnectionResult =
                MediaSession.ConnectionResult.AcceptedResultBuilder(session)
                    .setAvailableSessionCommands(
                        MediaSession.ConnectionResult.DEFAULT_SESSION_COMMANDS.buildUpon().add(SKIP_30).add(BACK_15).build())
                    .build()

            override fun onCustomCommand(
                session: MediaSession, controller: MediaSession.ControllerInfo, customCommand: SessionCommand, args: Bundle
            ): ListenableFuture<SessionResult> {
                when (customCommand.customAction) {
                    SKIP_30.customAction -> skipBy(30_000L)
                    BACK_15.customAction -> skipBy(-15_000L)
                }
                return Futures.immediateFuture(SessionResult(SessionResult.RESULT_SUCCESS))
            }
        }
        session = MediaSession.Builder(this, player).setSessionActivity(openApp).setCallback(callback).build()
        // Podcast episodes get back-15 and forward-30 buttons in the notification and on the lock screen.
        exo.addListener(object : Player.Listener {
            override fun onMediaItemTransition(mediaItem: MediaItem?, reason: Int) = updateButtons(mediaItem)
        })

        setMediaNotificationProvider(
            DefaultMediaNotificationProvider.Builder(this).build().apply {
                setSmallIcon(R.drawable.ic_stat_waveshelf)
            }
        )
    }

    override fun onGetSession(controllerInfo: MediaSession.ControllerInfo): MediaSession? = session

    private val skipButton by lazy {
        CommandButton.Builder(CommandButton.ICON_SKIP_FORWARD_30)
            .setDisplayName("Skip forward 30 seconds")
            .setCustomIconResId(R.drawable.ic_skip30)
            .setSessionCommand(SKIP_30)
            .build()
    }
    private val backButton by lazy {
        CommandButton.Builder(CommandButton.ICON_SKIP_BACK_15)
            .setDisplayName("Back 15 seconds")
            .setCustomIconResId(R.drawable.ic_back15)
            .setSessionCommand(BACK_15)
            .build()
    }
    private var showingSkip = false

    private fun updateButtons(item: MediaItem?) {
        val episode = item?.mediaId?.contains("/api/episodes/") == true
        if (episode == showingSkip) return
        showingSkip = episode
        session?.setCustomLayout(if (episode) ImmutableList.of(backButton, skipButton) else ImmutableList.of())
    }

    private fun skipBy(ms: Long) {
        val p = exoRef ?: return
        val end = p.duration.takeIf { it != C.TIME_UNSET && it > 0 } ?: Long.MAX_VALUE
        p.seekTo(minOf(p.currentPosition + ms, end - 1_000L).coerceAtLeast(0L))
    }

    override fun onTaskRemoved(rootIntent: Intent?) {
        // Swiping the app away keeps music going if it's playing; otherwise shut down.
        val p = session?.player
        if (p == null || !p.playWhenReady || p.mediaItemCount == 0) stopSelf()
    }

    fun refreshEq() = main.post { exoRef?.let { Eq.attach(this, it.audioSessionId) } }

    override fun onDestroy() {
        if (current === this) current = null
        Eq.release()
        main.removeCallbacks(resumeWatch)
        exoRef?.removeListener(interruptionListener)
        exoRef = null
        session?.run {
            player.release()
            release()
        }
        session = null
        super.onDestroy()
    }
}
