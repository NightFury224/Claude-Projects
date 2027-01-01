package com.nightfury.jarvis

import android.content.Context
import java.io.File
import java.util.Locale

/**
 * Audio chunks on the phone. A chunk is written in recording/ and moved to ready/ only once it is
 * complete, so the uploader never sees a half-written file. Names are "<start ms>_<duration ms>.aac".
 *
 * The audio is AAC in ADTS framing: every frame stands alone, so a chunk cut short by a crash or by
 * Android killing the app still plays up to the moment it stopped.
 */
object Chunks {
    const val SAMPLE_RATE = 16_000
    const val BIT_RATE = 32_000

    fun recordingDir(context: Context): File = File(context.filesDir, "recording").apply { mkdirs() }

    private fun readyDir(context: Context): File = File(context.filesDir, "ready").apply { mkdirs() }

    fun ready(context: Context): List<File> =
        readyDir(context).listFiles { file -> file.name.endsWith(".aac") }?.sortedBy { it.name } ?: emptyList()

    /** Moves a finished chunk to ready/. A tiny file means the mic delivered no audio: it is dropped. */
    fun finish(context: Context, file: File, startMs: Long, endMs: Long) {
        if (!file.exists()) return
        if (file.length() < 2_000) {
            file.delete()
            return
        }
        val duration = (endMs - startMs).coerceAtLeast(0L)
        if (file.renameTo(File(readyDir(context), "${startMs}_$duration.aac"))) {
            Settings(context).addRecorded(duration)
        }
    }

    /** Chunks left in recording/ when the app was killed mid-chunk. Kept; length worked out from size. */
    fun recoverOrphans(context: Context) {
        recordingDir(context).listFiles()?.forEach { file ->
            val start = file.nameWithoutExtension.toLongOrNull()
            if (start == null) {
                file.delete()
            } else {
                finish(context, file, start, start + file.length() * 8_000L / BIT_RATE)
            }
        }
    }

    fun describe(ms: Long): String {
        val minutes = ms / 60_000
        return if (minutes >= 60) String.format(Locale.US, "%d h %d min", minutes / 60, minutes % 60) else "$minutes min"
    }
}
