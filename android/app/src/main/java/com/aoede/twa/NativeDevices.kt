package com.aoede.twa

import android.os.Handler
import android.os.Looper
import android.widget.LinearLayout
import java.util.UUID
import org.json.JSONObject

/** Device-local opt-ins. Never accept remote controls in a party or during Wrapped. */
class NativeDevices(private val ui: NativeUi) {
    private val api get() = ui.api
    private val player get() = ui.player
    private val prefs = ui.activity.getSharedPreferences(MainActivity.PREFS, 0)
    private val handler = Handler(Looper.getMainLooper())
    private val id = UUID.randomUUID().toString()
    private var running = false
    private var busy = false
    private var refreshing = false
    private fun key(feature: String) = feature + ":" + ui.library.scope()
    private fun enabled(feature: String) = api.hasCredentials && api.scope.isNotBlank() &&
        prefs.getBoolean(key(feature), false)

    fun settings(panel: LinearLayout) {
        ui.toggle("Aoede Connect · allow remote playback", enabled("connect"), panel) {
            prefs.edit().putBoolean(key("connect"), it).apply()
            start()
        }
        ui.button("Playback devices", panel) {
            if (!enabled("connect")) ui.toast("Enable Aoede Connect on both devices")
            else exchange(show = true)
        }
        ui.toggle("Refresh offline playlists automatically", enabled("smartOffline"), panel) {
            prefs.edit().putBoolean(key("smartOffline"), it).apply()
            if (it) refresh(true)
        }
        ui.label("Checks saved playlists on Wi-Fi. Keeps existing files.", 13, panel, ui.muted)
    }

    private val poll = object : Runnable {
        override fun run() {
            if (!running || !api.hasCredentials || api.scope.isBlank()) return
            if (enabled("connect") && player.canConnect && !busy) exchange()
            refresh(false)
            handler.postDelayed(this, if (enabled("connect")) 5000L else 60000L)
        }
    }

    fun start() {
        stop()
        running = true
        handler.postDelayed(poll, 2000)
    }

    fun stop() {
        running = false
        handler.removeCallbacksAndMessages(null)
    }

    private fun exchange(target: String = "", action: String = "", show: Boolean = false, expected: Long = 0) {
        if (!running || !player.canConnect || !enabled("connect")) return
        val scope = api.scope
        val current = player.current
        val payload = JSONObject().put("device", id).put("platform", "Android")
            .put("track", current?.let { NativeTrack.localId(it) } ?: 0)
            .put("position", player.position.coerceAtLeast(0)).put("playing", player.playing)
        if (action.isNotEmpty()) payload.put("target", target).put("action", action).put("expected", expected)
        busy = true
        api.execute({ api.request("/api/playback/devices", "POST", payload) }) { result, _ ->
            busy = false
            if (!running || scope != api.scope || !enabled("connect") || !player.canConnect) return@execute
            if (result !is JSONObject) {
                if (show || action.isNotEmpty()) ui.toast("Device unavailable. Refresh and retry.")
                return@execute
            }
            val command = result.optString("command")
            if (command in listOf("play", "pause", "nexttrack", "previoustrack"))
                player.command(command)
            result.optJSONObject("track")?.let { song ->
                val track = NativeTrack.localId(song)
                player.play(listOf(song), at = result.optLong("position"))
                if (result.optBoolean("playing")) {
                    fun confirm(tries: Int) {
                        if (!running || scope != api.scope || player.current?.let { NativeTrack.localId(it) } != track) return
                        if (player.playing) exchange(target, "pause", expected = track)
                        else if (tries > 0) handler.postDelayed({ confirm(tries - 1) }, 300)
                    }
                    confirm(25)
                }
            }
            if (show) ui.sheet("Aoede Connect") { body, dialog ->
                val devices = result.getJSONArray("devices")
                if (devices.length() == 0) ui.label("Open another enabled device on this account.", 14, body)
                for (i in 0 until devices.length()) {
                    val peer = devices.getJSONObject(i)
                    ui.label(peer.getString("name") + " · " + peer.optString("title"), 16, body)
                    val actions = listOf("Play here" to "take", "Play" to "play", "Pause" to "pause",
                        "Previous" to "previoustrack", "Next" to "nexttrack")
                    for ((label, op) in actions) ui.button(label, body) {
                        dialog.dismiss()
                        exchange(peer.getString("device"), op, expected = peer.optLong("track"))
                    }
                }
            }
        }
    }

    private fun refresh(force: Boolean) {
        if (refreshing || !enabled("smartOffline")) return
        val stamp = key("lastRefresh")
        val now = System.currentTimeMillis()
        if (!force && now - prefs.getLong(stamp, 0) < 1800000) return
        val network = ui.activity.getSystemService(android.content.Context.CONNECTIVITY_SERVICE) as android.net.ConnectivityManager
        if (network.isActiveNetworkMetered) return
        val scope = ui.library.scope()
        refreshing = true
        prefs.edit().putLong(stamp, now).apply()
        api.execute({
            if (ui.library.list("pending", scope).isNotEmpty()) return@execute emptyList<JSONObject>()
            val needed = linkedMapOf<String, JSONObject>()
            for (record in ui.library.list("collection", scope)) {
                if (!enabled("smartOffline") || scope != ui.library.scope() || network.isActiveNetworkMetered) break
                val key = record.optString("_native_record_id")
                if (key.toLongOrNull()?.let { it > 0 } != true) continue
                val updated = runCatching { api.request(NativeTrack.collectionPath(key)) as JSONObject }.getOrNull() ?: continue
                if (!updated.has("tracks") || ui.library.get("collection", key, scope) == null) continue
                val tracks = NativeTrack.items(updated).filter { NativeTrack.localId(it) > 0 }
                val existing = ui.library.audioFiles(tracks.map(NativeTrack::reference), scope)
                for (song in tracks) {
                    val ref = NativeTrack.reference(song)
                    if (ref !in existing && ui.library.get("download", ref, scope) == null) needed[ref] = song
                }
                ui.library.put("collection", key, updated, scope)
            }
            needed.values.toList()
        }) { value, _ ->
            refreshing = false
            if (running && enabled("smartOffline") && scope == ui.library.scope() && !network.isActiveNetworkMetered) {
                val songs = (value as? List<*>)?.filterIsInstance<JSONObject>().orEmpty()
                if (songs.isNotEmpty()) ui.download(songs, single = false)
            }
        }
    }
}
