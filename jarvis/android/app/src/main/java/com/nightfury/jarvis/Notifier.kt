package com.nightfury.jarvis

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.graphics.drawable.Icon

/** The always-visible "Listening" notification (with Pause/Resume and Stop) and problem alerts. */
object Notifier {
    const val LISTENING_ID = 1
    private const val PROBLEM_ID = 2
    private const val LISTENING = "listening"
    private const val PROBLEMS = "problems"

    fun createChannels(context: Context) {
        val manager = context.getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(
            NotificationChannel(LISTENING, "Listening", NotificationManager.IMPORTANCE_LOW).apply {
                description = "Shown the whole time Jarvis is on, with Pause and Stop"
                setShowBadge(false)
                lockscreenVisibility = Notification.VISIBILITY_PUBLIC
            },
        )
        manager.createNotificationChannel(
            NotificationChannel(PROBLEMS, "Problems", NotificationManager.IMPORTANCE_DEFAULT).apply {
                description = "When Jarvis had to stop"
            },
        )
    }

    fun listening(context: Context, title: String, text: String, paused: Boolean): Notification =
        Notification.Builder(context, LISTENING)
            .setSmallIcon(R.drawable.ic_mic)
            .setContentTitle(title)
            .setContentText(text)
            .setStyle(Notification.BigTextStyle().bigText(text))
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setShowWhen(false)
            .setVisibility(Notification.VISIBILITY_PUBLIC) // Pause works from the lock screen
            .setCategory(Notification.CATEGORY_SERVICE)
            .setContentIntent(openApp(context))
            .addAction(
                if (paused) {
                    action(context, "Resume", RecorderService.ACTION_RESUME, 1)
                } else {
                    action(context, "Pause", RecorderService.ACTION_PAUSE, 1)
                },
            )
            .addAction(action(context, "Stop", RecorderService.ACTION_STOP, 2))
            .build()

    fun problem(context: Context, text: String) {
        createChannels(context)
        val notification = Notification.Builder(context, PROBLEMS)
            .setSmallIcon(R.drawable.ic_mic)
            .setContentTitle("Jarvis stopped")
            .setContentText(text)
            .setStyle(Notification.BigTextStyle().bigText(text))
            .setContentIntent(openApp(context))
            .setAutoCancel(true)
            .build()
        context.getSystemService(NotificationManager::class.java).notify(PROBLEM_ID, notification)
    }

    private fun openApp(context: Context): PendingIntent =
        PendingIntent.getActivity(context, 0, Intent(context, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)

    private fun action(context: Context, label: String, action: String, code: Int): Notification.Action {
        val intent = Intent(context, RecorderService::class.java).setAction(action)
        val pending = PendingIntent.getService(
            context, code, intent, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
        return Notification.Action.Builder(Icon.createWithResource(context, R.drawable.ic_mic), label, pending).build()
    }
}
