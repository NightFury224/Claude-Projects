package com.nightfury.jarvis

import android.content.Context
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Locale

/** What the user sets, plus a little running state, kept in SharedPreferences. */
class Settings(context: Context) {
    private val prefs = context.applicationContext.getSharedPreferences("jarvis", Context.MODE_PRIVATE)

    /** Where the Pi's receiver listens, over Tailscale. */
    var serverUrl: String
        get() = prefs.getString("server_url", DEFAULT_SERVER) ?: DEFAULT_SERVER
        set(value) {
            prefs.edit().putString("server_url", value.trim().trimEnd('/')).apply()
        }

    /** The token the receiver printed when it first ran (~/.config/jarvis/token on the Pi). */
    var token: String
        get() = prefs.getString("token", "") ?: ""
        set(value) {
            prefs.edit().putString("token", value.trim()).apply()
        }

    var wifiOnly: Boolean
        get() = prefs.getBoolean("wifi_only", true)
        set(value) {
            prefs.edit().putBoolean("wifi_only", value).apply()
        }

    /** Quiet hours: nothing is recorded in this window (e.g. school hours). Minutes after midnight. */
    var quietEnabled: Boolean
        get() = prefs.getBoolean("quiet_enabled", false)
        set(value) {
            prefs.edit().putBoolean("quiet_enabled", value).apply()
        }
    var quietStart: Int
        get() = prefs.getInt("quiet_start", 8 * 60)
        set(value) {
            prefs.edit().putInt("quiet_start", value).apply()
        }
    var quietEnd: Int
        get() = prefs.getInt("quiet_end", 15 * 60)
        set(value) {
            prefs.edit().putInt("quiet_end", value).apply()
        }

    /** The day the user resumed by hand during quiet hours: quiet hours are skipped for the rest of it. */
    var quietOverrideDay: String
        get() = prefs.getString("quiet_override_day", "") ?: ""
        set(value) {
            prefs.edit().putString("quiet_override_day", value).apply()
        }

    /** True from Start until Stop, whether or not it is paused. */
    var wantRecording: Boolean
        get() = prefs.getBoolean("want_recording", false)
        set(value) {
            prefs.edit().putBoolean("want_recording", value).apply()
        }

    var manualPause: Boolean
        get() = prefs.getBoolean("manual_pause", false)
        set(value) {
            prefs.edit().putBoolean("manual_pause", value).apply()
        }

    /** Life timeline: sleep, steps and heart rate from Health Connect (Android 14+). Off until you turn it on. */
    var healthSync: Boolean
        get() = prefs.getBoolean("health_sync", false)
        set(value) {
            prefs.edit().putBoolean("health_sync", value).apply()
        }
    var lastHealthSyncMs: Long
        get() = prefs.getLong("last_health_sync", 0L)
        set(value) {
            prefs.edit().putLong("last_health_sync", value).apply()
        }

    /** Money memory: bank and UPI SMS only, never OTPs, read-only. Off until you turn it on. */
    var smsSync: Boolean
        get() = prefs.getBoolean("sms_sync", false)
        set(value) {
            prefs.edit().putBoolean("sms_sync", value).apply()
        }
    var lastSmsDateMs: Long
        get() = prefs.getLong("last_sms_date", 0L)
        set(value) {
            prefs.edit().putLong("last_sms_date", value).apply()
        }

    var lastUpload: String
        get() = prefs.getString("last_upload", "not yet") ?: "not yet"
        set(value) {
            prefs.edit().putString("last_upload", value).apply()
        }

    fun inQuietHours(now: Calendar = Calendar.getInstance()): Boolean {
        if (!quietEnabled || quietStart == quietEnd) return false
        if (quietOverrideDay == day(now)) return false
        val minute = now.get(Calendar.HOUR_OF_DAY) * 60 + now.get(Calendar.MINUTE)
        return if (quietStart < quietEnd) {
            minute in quietStart until quietEnd
        } else {
            minute >= quietStart || minute < quietEnd // a window that crosses midnight
        }
    }

    /** Adds a finished chunk's length to today's total. */
    fun addRecorded(ms: Long) {
        val today = day(Calendar.getInstance())
        val base = if (prefs.getString("recorded_day", "") == today) prefs.getLong("recorded_ms", 0) else 0L
        prefs.edit().putString("recorded_day", today).putLong("recorded_ms", base + ms).apply()
    }

    fun recordedTodayMs(): Long =
        if (prefs.getString("recorded_day", "") == day(Calendar.getInstance())) prefs.getLong("recorded_ms", 0) else 0L

    companion object {
        const val DEFAULT_SERVER = "http://pi5.tail6fb6c6.ts.net:8770"

        fun day(calendar: Calendar): String = SimpleDateFormat("yyyy-MM-dd", Locale.US).format(calendar.time)

        fun formatMinutes(minutes: Int): String = String.format(Locale.US, "%02d:%02d", minutes / 60, minutes % 60)

        /** "08:00" or "8.30" → minutes after midnight, or null if it isn't a valid time. */
        fun parseMinutes(text: String): Int? {
            val match = Regex("""^\s*(\d{1,2})[:.](\d{2})\s*$""").find(text) ?: return null
            val hours = match.groupValues[1].toInt()
            val minutes = match.groupValues[2].toInt()
            return if (hours in 0..23 && minutes in 0..59) hours * 60 + minutes else null
        }
    }
}
