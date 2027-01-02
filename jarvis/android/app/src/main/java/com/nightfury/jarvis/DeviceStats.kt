package com.nightfury.jarvis

import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.TrafficStats
import android.os.BatteryManager
import android.os.Debug
import android.os.Process
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * What Jarvis costs this phone, measured every 5 minutes while it runs and sent to the Pi's resource monitor
 * (POST /device, shown in /resources, the dashboard and the evening brief).
 *
 * Measured for Jarvis itself: CPU time, memory (PSS), data sent and received on Wi-Fi and on mobile data, storage it
 * holds (audio waiting to upload, photos), time recorded, Bluetooth data from the wearables.
 * Android doesn't let an app see its own share of the battery (only system apps may): the battery level and how
 * fast it falls while unplugged are the whole phone's. Settings → Battery → Jarvis shows Jarvis's own share.
 * Android has no per-app GPU figure either; Jarvis draws nothing itself beyond its settings screen.
 */
object DeviceStats {
    private const val EVERY_MS = 5 * 60_000L
    private const val PREFS = "device-stats"
    private const val MAX_QUEUED = 300

    /** Called about once a minute from RecorderService (a background thread); samples every 5 minutes. */
    fun maybeSample(context: Context) {
        val p = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        val now = System.currentTimeMillis()
        val last = p.getLong("at", 0)
        if (now - last < EVERY_MS) return
        val s = JSONObject().put("ts", now)
        val edit = p.edit()

        context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))?.let { b ->
            val level = b.getIntExtra(BatteryManager.EXTRA_LEVEL, -1)
            val scale = b.getIntExtra(BatteryManager.EXTRA_SCALE, 100)
            val charging = b.getIntExtra(BatteryManager.EXTRA_PLUGGED, 0) != 0
            if (level >= 0 && scale > 0) {
                val pct = 100.0 * level / scale
                s.put("battery_pct", pct)
                // the whole phone's fall while unplugged, since it was last unplugged
                if (charging || !p.contains("unplugged_pct")) {
                    edit.putFloat("unplugged_pct", pct.toFloat()).putLong("unplugged_at", now)
                }
                edit.putBoolean("charging", charging).putFloat("battery_now", pct.toFloat())
            }
            s.put("charging", if (charging) 1 else 0)
            s.put("battery_temp_c", b.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, 0) / 10.0)
            s.put("battery_mv", b.getIntExtra(BatteryManager.EXTRA_VOLTAGE, 0))
        }

        val cpuMs = Process.getElapsedCpuTime()
        val mem = Debug.MemoryInfo().also { Debug.getMemoryInfo(it) }
        s.put("pss_mb", mem.totalPss / 1024.0)
        val rx = TrafficStats.getUidRxBytes(Process.myUid())
        val tx = TrafficStats.getUidTxBytes(Process.myUid())
        val fresh = last != 0L && now - last <= 3 * EVERY_MS      // after a long gap, amounts would be lumped
        val today = day(now)
        val sameDay = p.getString("day", "") == today
        if (!sameDay) {   // today's totals start again at midnight
            edit.putString("day", today)
            for (k in listOf("cpu_s", "wifi_mb", "mobile_mb", "net_mb", "rec_s")) edit.putFloat("t_$k", 0f)
        }
        fun add(key: String, value: Double) {
            s.put("d_$key", value)
            edit.putFloat("t_$key", (if (sameDay) p.getFloat("t_$key", 0f) else 0f) + value.toFloat())
        }
        if (fresh) {
            val dCpu = cpuMs - p.getLong("cpu", cpuMs)
            if (dCpu >= 0) add("cpu_s", dCpu / 1000.0)               // negative: Jarvis was restarted
            if (rx >= 0 && tx >= 0) {
                val d = (rx - p.getLong("rx", rx)) + (tx - p.getLong("tx", tx))
                if (d >= 0) add(network(context), d / 1e6)          // negative: the phone was restarted
            }
            if (RecorderService.instance?.state() == RecorderService.Listening.ON) add("rec_s", (now - last) / 1000.0)
            val ble = WearableService.bleBytes - p.getLong("ble", WearableService.bleBytes)
            if (ble > 0) s.put("d_ble_kb", ble / 1000.0)
        }
        s.put("storage_mb", (size(context.filesDir) + size(context.cacheDir)) / 1e6)
        s.put("queued_chunks", Chunks.ready(context).size)
        edit.putLong("at", now).putLong("cpu", cpuMs).putLong("rx", rx).putLong("tx", tx)
            .putLong("ble", WearableService.bleBytes).putFloat("pss_mb", (mem.totalPss / 1024.0).toFloat())
            .putFloat("storage_mb", s.getDouble("storage_mb").toFloat())
        queue(p, edit, "phone", s)
        for ((board, status) in WearableService.boards) {
            if (status.optLong("ts") > p.getLong("sent_$board", 0)) {
                queue(p, edit, board, JSONObject(status.toString()))
                edit.putLong("sent_$board", status.optLong("ts"))
            }
        }
        edit.apply()
        send(context)
    }

    private fun network(context: Context): String {
        val cm = context.getSystemService(ConnectivityManager::class.java) ?: return "net_mb"
        if (Uploader.onWifi(cm)) return "wifi_mb"
        val mobile = cm.allNetworks.any { n ->
            cm.getNetworkCapabilities(n)?.let {
                it.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) && !it.hasTransport(NetworkCapabilities.TRANSPORT_VPN)
            } ?: false
        }
        return if (mobile) "mobile_mb" else "net_mb"
    }

    private fun queue(p: android.content.SharedPreferences, edit: android.content.SharedPreferences.Editor,
                      device: String, sample: JSONObject) {
        val arr = JSONArray(p.getString("queue_$device", "[]") ?: "[]")
        arr.put(sample)
        while (arr.length() > MAX_QUEUED) arr.remove(0)
        edit.putString("queue_$device", arr.toString())
    }

    /** Queued samples go to the Pi when uploads are allowed (Wi-Fi only if you set that). A few kB at a time. */
    private fun send(context: Context) {
        val settings = Settings(context)
        if (!Uploader.networkOk(context, settings.wifiOnly)) return
        val p = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        for (device in listOf("phone", "pendant", "glasses")) {
            val arr = JSONArray(p.getString("queue_$device", "[]") ?: "[]")
            if (arr.length() == 0) continue
            val reply = PiApi.postJson(settings, "/device", JSONObject().put("device", device).put("samples", arr))
            if (reply.ok) p.edit().putString("queue_$device", "[]").apply()
        }
    }

    /** Today on this phone, for the Jarvis screen. */
    fun summary(context: Context): String {
        val p = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        if (!p.contains("at")) return "Measured every 5 minutes while Jarvis runs; nothing yet."
        val today = p.getString("day", "") == day(System.currentTimeMillis())
        fun t(key: String) = if (today) p.getFloat("t_$key", 0f) else 0f
        val data = t("wifi_mb") + t("mobile_mb")
        val lines = mutableListOf(
            "Today Jarvis used %.1f CPU-minutes, %.0f MB of data (%.0f Wi-Fi, %.0f mobile) and recorded %.1f h."
                .format(t("cpu_s") / 60, data, t("wifi_mb"), t("mobile_mb"), t("rec_s") / 3600),
            "Memory %.0f MB; it holds %.0f MB on the phone.".format(p.getFloat("pss_mb", 0f), p.getFloat("storage_mb", 0f)),
        )
        if (p.contains("battery_now")) {
            val now = p.getFloat("battery_now", 0f)
            val hours = (System.currentTimeMillis() - p.getLong("unplugged_at", 0)) / 3_600_000.0
            val fell = p.getFloat("unplugged_pct", now) - now
            lines += if (!p.getBoolean("charging", false) && hours >= 0.5 && fell >= 0)
                "Battery %.0f%%, falling %.1f%%/h since unplugged (the whole phone; Settings → Battery shows Jarvis's share)."
                    .format(now, fell / hours)
            else "Battery %.0f%%%s.".format(now, if (p.getBoolean("charging", false)) ", charging" else "")
        }
        for ((board, s) in WearableService.boards) {
            val mv = s.optLong("battery_mv")
            lines += "${board.replaceFirstChar { it.uppercase() }}: battery ${if (mv > 0) "%.2f V".format(mv / 1000.0) else "not wired"}, " +
                "free memory %.0f kB, %.0f °C.".format(s.optDouble("free_heap_kb"), s.optDouble("chip_temp_c"))
        }
        return lines.joinToString("\n")
    }

    private fun size(dir: File?): Long = dir?.walkTopDown()?.filter { it.isFile }?.sumOf { it.length() } ?: 0L

    private fun day(ms: Long) = SimpleDateFormat("yyyy-MM-dd", Locale.US).format(Date(ms))
}
