package com.nightfury.jarvis

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.provider.AlarmClock
import org.json.JSONObject

/**
 * The phone hand: tasks you approved on the Pi (alarms, timers, navigation, links, Do Not Disturb) are picked up
 * about once a minute. Android only lets an app open another app from your tap, so alarms, timers, navigation and
 * links arrive as a notification you tap. Do Not Disturb switches by itself once you've given Jarvis access
 * (Jarvis screen -> Allow Do Not Disturb control). Nothing here reads SMS, notifications or the screen.
 */
object PhoneHands {
    private const val CHANNEL = "actions"
    private var nextId = 100

    fun poll(context: Context) {
        val settings = Settings(context)
        if (settings.token.isBlank()) return
        val reply = PiApi.get(settings, "/phone/tasks")
        val tasks = reply.json?.optJSONArray("tasks") ?: return
        createChannel(context)
        for (i in 0 until tasks.length()) {
            val t = tasks.getJSONObject(i)
            val (ok, result) = try {
                run(context, t)
            } catch (e: Exception) {
                false to (e.message ?: "failed")
            }
            PiApi.postJson(settings, "/phone/tasks/ack", JSONObject().put("id", t.getInt("id")).put("ok", ok).put("result", result))
        }
    }

    fun dndAllowed(context: Context) =
        context.getSystemService(NotificationManager::class.java).isNotificationPolicyAccessGranted

    private fun run(context: Context, t: JSONObject): Pair<Boolean, String> {
        val manager = context.getSystemService(NotificationManager::class.java)
        return when (t.optString("do")) {
            "dnd_on", "dnd_off" -> {
                if (!manager.isNotificationPolicyAccessGranted) return false to "no Do Not Disturb access yet"
                manager.setInterruptionFilter(
                    if (t.optString("do") == "dnd_on") NotificationManager.INTERRUPTION_FILTER_PRIORITY
                    else NotificationManager.INTERRUPTION_FILTER_ALL,
                )
                true to t.optString("do")
            }
            "alarm" -> tapToRun(context, "Set alarm %02d:%02d".format(t.getInt("hour"), t.getInt("minute")) + label(t),
                Intent(AlarmClock.ACTION_SET_ALARM)
                    .putExtra(AlarmClock.EXTRA_HOUR, t.getInt("hour"))
                    .putExtra(AlarmClock.EXTRA_MINUTES, t.getInt("minute"))
                    .putExtra(AlarmClock.EXTRA_MESSAGE, t.optString("label", "Jarvis"))
                    .putExtra(AlarmClock.EXTRA_SKIP_UI, true))
            "timer" -> tapToRun(context, "Start a ${minutes(t.getInt("seconds"))} timer" + label(t),
                Intent(AlarmClock.ACTION_SET_TIMER)
                    .putExtra(AlarmClock.EXTRA_LENGTH, t.getInt("seconds"))
                    .putExtra(AlarmClock.EXTRA_MESSAGE, t.optString("label", "Jarvis"))
                    .putExtra(AlarmClock.EXTRA_SKIP_UI, true))
            "navigate" -> tapToRun(context, "Navigate to ${t.getString("to")}",
                Intent(Intent.ACTION_VIEW, Uri.parse("geo:0,0?q=" + Uri.encode(t.getString("to")))))
            "open" -> {
                val url = t.getString("url")
                if (!url.startsWith("https://") && !url.startsWith("http://")) return false to "only web links"
                tapToRun(context, "Open $url", Intent(Intent.ACTION_VIEW, Uri.parse(url)))
            }
            else -> false to "unknown task"
        }
    }

    private fun label(t: JSONObject) = t.optString("label").let { if (it.isBlank()) "" else " ($it)" }

    private fun minutes(seconds: Int) = if (seconds >= 60) "${seconds / 60} min" else "$seconds s"

    private fun tapToRun(context: Context, title: String, intent: Intent): Pair<Boolean, String> {
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        val id = nextId++
        val pending = PendingIntent.getActivity(context, id, intent, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val notification = Notification.Builder(context, CHANNEL)
            .setSmallIcon(R.drawable.ic_mic)
            .setContentTitle(title)
            .setContentText("From Jarvis. Tap to do it.")
            .setContentIntent(pending)
            .setAutoCancel(true)
            .setCategory(Notification.CATEGORY_REMINDER)
            .build()
        context.getSystemService(NotificationManager::class.java).notify(id, notification)
        return true to "shown; runs when you tap it"
    }

    private fun createChannel(context: Context) {
        context.getSystemService(NotificationManager::class.java).createNotificationChannel(
            NotificationChannel(CHANNEL, "Actions you asked for", NotificationManager.IMPORTANCE_HIGH).apply {
                description = "Alarms, timers and directions you asked Jarvis for: tap to run"
            },
        )
    }
}
