package com.cadicarp.waveshelf

import android.app.PendingIntent
import android.content.Intent
import androidx.media3.common.AudioAttributes
import androidx.media3.common.C
import androidx.media3.common.ForwardingPlayer
import androidx.media3.common.Player
import androidx.media3.exoplayer.ExoPlayer
import androidx.media3.session.DefaultMediaNotificationProvider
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
        /** Set by MainActivity while the Waveshelf page is loaded. Returns true if the page handled it. */
        var onRemoteCommand: ((String) -> Boolean)? = null
    }

    private var session: MediaSession? = null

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
        session = MediaSession.Builder(this, player).setSessionActivity(openApp).build()

        setMediaNotificationProvider(
            DefaultMediaNotificationProvider.Builder(this).build().apply {
                setSmallIcon(R.drawable.ic_stat_waveshelf)
            }
        )
    }

    override fun onGetSession(controllerInfo: MediaSession.ControllerInfo): MediaSession? = session

    override fun onTaskRemoved(rootIntent: Intent?) {
        // Swiping the app away keeps music going if it's playing; otherwise shut down.
        val p = session?.player
        if (p == null || !p.playWhenReady || p.mediaItemCount == 0) stopSelf()
    }

    override fun onDestroy() {
        session?.run {
            player.release()
            release()
        }
        session = null
        super.onDestroy()
    }
}
