package com.cadicarp.waveshelf

import android.content.Context
import android.content.SharedPreferences

object Prefs {
    fun of(c: Context): SharedPreferences = c.getSharedPreferences("waveshelf", Context.MODE_PRIVATE)

    /** The Waveshelf server this app is connected to, e.g. https://music.example.com */
    fun server(c: Context): String? = of(c).getString("server", null)

    /** Last server used, to prefill the setup screen after "Change server". */
    fun lastServer(c: Context): String? = of(c).getString("last_server", null)

    fun setServer(c: Context, url: String?) {
        val e = of(c).edit()
        if (url == null) e.remove("server") else e.putString("server", url).putString("last_server", url)
        e.apply()
    }
}
