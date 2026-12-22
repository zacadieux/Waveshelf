package com.cadicarp.waveshelf

import android.content.Context
import android.media.audiofx.Equalizer
import android.util.Log
import org.json.JSONObject

/**
 * The equalizer for music played by the app. The web page sends five gains in dB for
 * 60 Hz, 230 Hz, 910 Hz, 3.6 kHz and 14 kHz; they're mapped onto whatever bands this phone's
 * equalizer has (usually five, sometimes more or fewer) by nearest centre frequency.
 */
object Eq {
    private const val TAG = "WaveshelfEq"
    private val FREQS_HZ = intArrayOf(60, 230, 910, 3600, 14000)
    private var eq: Equalizer? = null
    private var session = 0

    fun save(c: Context, json: String) = Prefs.of(c).edit().putString("eq", json).apply()

    /** Attach to the player's audio session (again, if it changed) and apply the saved settings. */
    fun attach(c: Context, audioSession: Int) {
        if (audioSession == 0) return
        if (audioSession != session) {
            release()
            session = audioSession
        }
        apply(c)
    }

    fun apply(c: Context) {
        val saved = Prefs.of(c).getString("eq", null)
        val cfg = try { saved?.let { JSONObject(it) } } catch (_: Exception) { null }
        val on = cfg?.optBoolean("on", false) == true
        try {
            if (!on) { eq?.enabled = false; return }
            if (session == 0) return
            val e = eq ?: Equalizer(0, session).also { eq = it }
            val gains = cfg!!.optJSONArray("gains")
            val (minMb, maxMb) = e.bandLevelRange.let { it[0].toInt() to it[1].toInt() }
            for (b in 0 until e.numberOfBands) {
                val centreHz = e.getCenterFreq(b.toShort()) / 1000
                val nearest = FREQS_HZ.indices.minByOrNull { kotlin.math.abs(Math.log(FREQS_HZ[it].toDouble() / centreHz.coerceAtLeast(1))) } ?: 0
                val db = gains?.optDouble(nearest, 0.0) ?: 0.0
                e.setBandLevel(b.toShort(), (db * 100).toInt().coerceIn(minMb, maxMb).toShort())
            }
            e.enabled = true
        } catch (ex: Exception) {
            // Some phones don't allow app equalizers (or another audio app holds it): play without.
            Log.w(TAG, "Equalizer not available: ${ex.message}")
            release()
        }
    }

    fun release() {
        try { eq?.release() } catch (_: Exception) { }
        eq = null
    }
}
