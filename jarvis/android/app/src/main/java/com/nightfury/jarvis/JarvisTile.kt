package com.nightfury.jarvis

import android.app.PendingIntent
import android.content.Intent
import android.os.Build
import android.service.quicksettings.Tile
import android.service.quicksettings.TileService

/**
 * Quick Settings tile: tap to pause or resume listening. Works from the lock screen, so the
 * microphone can be muted without unlocking the phone. When Jarvis is off it opens the app instead,
 * because Android only lets a microphone service start from the app itself.
 */
class JarvisTile : TileService() {
    override fun onStartListening() {
        render()
    }

    override fun onClick() {
        val service = RecorderService.instance
        if (service != null) {
            service.togglePause()
            render()
        } else if (isLocked) {
            unlockAndRun { openApp() }
        } else {
            openApp()
        }
    }

    private fun openApp() {
        val intent = Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        if (Build.VERSION.SDK_INT >= 34) {
            startActivityAndCollapse(
                PendingIntent.getActivity(this, 0, intent, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT),
            )
        } else {
            @Suppress("DEPRECATION")
            startActivityAndCollapse(intent)
        }
    }

    private fun render() {
        val tile = qsTile ?: return
        val state = RecorderService.instance?.state()
        tile.state = if (state == RecorderService.Listening.ON) Tile.STATE_ACTIVE else Tile.STATE_INACTIVE
        tile.subtitle = when (state) {
            RecorderService.Listening.ON -> "Listening"
            RecorderService.Listening.PAUSED -> "Paused"
            RecorderService.Listening.QUIET -> "Quiet hours"
            RecorderService.Listening.UNAVAILABLE -> "Mic busy"
            null -> "Off"
        }
        tile.updateTile()
    }
}
