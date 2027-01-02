package com.nightfury.jarvis

import android.app.NotificationManager
import android.app.Service
import android.content.ComponentName
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.MediaRecorder
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.service.quicksettings.TileService
import java.io.File
import java.util.Calendar

/**
 * Listens in the foreground: records the microphone in 5-minute chunks, honours Pause and quiet hours,
 * and uploads finished chunks to the Pi in the background. It records only while its notification
 * is showing (Android also shows its own green microphone dot).
 *
 * Recorder calls all happen on the main thread; uploads run on a thread of their own.
 */
class RecorderService : Service() {
    enum class Listening { ON, PAUSED, QUIET, UNAVAILABLE }

    private lateinit var settings: Settings
    private val main = Handler(Looper.getMainLooper())
    private lateinit var uploadThread: HandlerThread
    private lateinit var uploads: Handler
    private var recorder: MediaRecorder? = null
    private var chunkFile: File? = null
    private var chunkStart = 0L
    private var wakeLock: PowerManager.WakeLock? = null
    private var shown = ""
    private var uploadDelay = RETRY_MIN_MS

    @Volatile
    private var foreground = false

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        settings = Settings(this)
        Notifier.createChannels(this)
        uploadThread = HandlerThread("jarvis-upload").also { it.start() }
        uploads = Handler(uploadThread.looper)
        Chunks.recoverOrphans(this)
        instance = this
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val action = intent?.action
        if (action == ACTION_STOP) {
            stopEverything()
            return START_NOT_STICKY
        }
        if (!foreground && !goForeground()) return START_NOT_STICKY
        when (action) {
            ACTION_PAUSE -> pause()
            ACTION_RESUME -> resume()
            else -> begin()
        }
        return START_STICKY
    }

    /** Becomes a foreground service. Android refuses this from the background on newer versions, so a
     *  refusal stops cleanly with a notification instead of crashing. */
    private fun goForeground(): Boolean = try {
        val notification = Notifier.listening(this, "Jarvis", "Starting…", paused = false)
        if (Build.VERSION.SDK_INT >= 30) {
            startForeground(Notifier.LISTENING_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE)
        } else {
            startForeground(Notifier.LISTENING_ID, notification)
        }
        foreground = true
        main.removeCallbacks(tick)
        main.post(tick)
        uploads.removeCallbacks(phoneTask)
        uploads.postDelayed(phoneTask, 20_000L)
        scheduleUpload(0)
        true
    } catch (e: Exception) {
        Notifier.problem(this, "Android didn't let Jarvis start listening in the background. Open Jarvis and tap Start.")
        stopSelf()
        false
    }

    private fun begin() {
        settings.wantRecording = true
        if (recorder == null && !settings.manualPause && !settings.inQuietHours()) startChunk()
        refresh()
    }

    fun togglePause() {
        if (recorder != null) pause() else resume()
    }

    fun pause() {
        settings.manualPause = true
        stopChunk()
        refresh()
    }

    /** Resuming by hand during quiet hours records anyway, for the rest of the day. */
    fun resume() {
        settings.manualPause = false
        if (settings.inQuietHours()) settings.quietOverrideDay = Settings.day(Calendar.getInstance())
        if (recorder == null) startChunk()
        refresh()
    }

    fun stopEverything() {
        settings.wantRecording = false
        stopChunk()
        main.removeCallbacks(tick)
        foreground = false
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
        instance = null
        requestTileUpdate()
    }

    fun state(): Listening = when {
        recorder != null -> Listening.ON
        settings.manualPause -> Listening.PAUSED
        settings.inQuietHours() -> Listening.QUIET
        else -> Listening.UNAVAILABLE
    }

    fun currentChunkMs(): Long = if (recorder != null) System.currentTimeMillis() - chunkStart else 0L

    private fun startChunk(): Boolean {
        val start = System.currentTimeMillis()
        val file = File(Chunks.recordingDir(this), "$start.aac")
        val r = if (Build.VERSION.SDK_INT >= 31) MediaRecorder(this) else @Suppress("DEPRECATION") MediaRecorder()
        return try {
            // VOICE_RECOGNITION is the source Android tunes for speech-to-text.
            r.setAudioSource(MediaRecorder.AudioSource.VOICE_RECOGNITION)
            r.setOutputFormat(MediaRecorder.OutputFormat.AAC_ADTS)
            r.setAudioEncoder(MediaRecorder.AudioEncoder.AAC)
            r.setAudioChannels(1)
            r.setAudioSamplingRate(Chunks.SAMPLE_RATE)
            r.setAudioEncodingBitRate(Chunks.BIT_RATE)
            r.setOutputFile(file.absolutePath)
            r.setOnErrorListener { _, _, _ ->
                main.post {
                    stopChunk()
                    refresh()
                }
            }
            r.prepare()
            r.start()
            recorder = r
            chunkFile = file
            chunkStart = start
            holdWakeLock(true)
            true
        } catch (e: Exception) {
            r.release()
            file.delete()
            false
        }
    }

    private fun stopChunk() {
        val r = recorder ?: return
        recorder = null
        try {
            r.stop()
        } catch (e: RuntimeException) {
            // stop() throws when no audio arrived at all; Chunks.finish drops the empty file.
        }
        r.release()
        holdWakeLock(false)
        chunkFile?.let { Chunks.finish(this, it, chunkStart, System.currentTimeMillis()) }
        chunkFile = null
        scheduleUpload(0)
    }

    /** Every 15 s: start a new chunk every 5 minutes, follow quiet hours, and retry a busy microphone. */
    private val tick = object : Runnable {
        override fun run() {
            val quiet = settings.inQuietHours()
            when {
                recorder != null && quiet -> stopChunk()
                recorder != null && WearableService.streaming() -> stopChunk()   // the pendant hears you better
                recorder != null && System.currentTimeMillis() - chunkStart >= CHUNK_MS -> {
                    stopChunk()
                    startChunk()
                }
                recorder == null && settings.wantRecording && !settings.manualPause && !quiet &&
                    !WearableService.streaming() -> startChunk()
            }
            refresh()
            main.postDelayed(this, TICK_MS)
        }
    }

    fun refresh() {
        val state = state()
        val pending = Chunks.ready(this).size
        val today = Chunks.describe(settings.recordedTodayMs() + currentChunkMs())
        val (title, text) = when (state) {
            Listening.ON -> "Listening" to "$today today · $pending waiting to upload"
            Listening.PAUSED -> "Paused" to "Nothing is being recorded. Resume to listen again."
            Listening.QUIET -> "Quiet hours until ${Settings.formatMinutes(settings.quietEnd)}" to
                "Nothing is being recorded. Resume to record anyway."
            Listening.UNAVAILABLE -> "Microphone unavailable" to "A call or another app may be using it. Retrying…"
        }
        val full = "$text\nLast upload: ${settings.lastUpload}"
        if (foreground && title + full != shown) {
            shown = title + full
            getSystemService(NotificationManager::class.java)
                .notify(Notifier.LISTENING_ID, Notifier.listening(this, title, full, paused = state != Listening.ON))
        }
        requestTileUpdate()
    }

    private fun requestTileUpdate() {
        TileService.requestListeningState(this, ComponentName(this, JarvisTile::class.java))
    }

    private val uploadTask = Runnable {
        val result = Uploader.drain(this)
        try {  // the life timeline rides on the same loop; each sync does nothing unless on, allowed and due
            HealthSync.maybeRun(this)
            SmsSync.maybeRun(this)
        } catch (e: Exception) {
            // a failed sync is retried next time; recording and uploads are never held up by it
        }
        uploadDelay = if (result.ok) RETRY_MIN_MS else (uploadDelay * 2).coerceAtMost(RETRY_MAX_MS)
        main.post { refresh() }
        if (foreground) scheduleUpload(if (result.pending == 0) IDLE_UPLOAD_MS else uploadDelay)
    }

    /** About once a minute while Jarvis is on: tasks you approved for the phone (PhoneHands). */
    private val phoneTask: Runnable = object : Runnable {
        override fun run() {
            try {
                PhoneHands.poll(this@RecorderService)
            } catch (e: Exception) {
                // the next round tries again; recording is never held up by it
            }
            try {
                DeviceStats.maybeSample(this@RecorderService)   // what Jarvis costs the phone, every 5 minutes
            } catch (e: Exception) {
                // measuring never gets in the way of recording
            }
            if (foreground) uploads.postDelayed(this, PHONE_POLL_MS)
        }
    }

    private fun scheduleUpload(delayMs: Long) {
        uploads.removeCallbacks(uploadTask)
        uploads.postDelayed(uploadTask, delayMs)
    }

    /** Keeps the CPU awake while recording, so the 5-minute chunk timer still runs with the screen off. */
    private fun holdWakeLock(hold: Boolean) {
        if (hold && wakeLock == null) {
            wakeLock = getSystemService(PowerManager::class.java)
                .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "jarvis:recording")
                .apply {
                    setReferenceCounted(false)
                    acquire()
                }
        } else if (!hold) {
            wakeLock?.let { if (it.isHeld) it.release() }
            wakeLock = null
        }
    }

    override fun onDestroy() {
        stopChunk()
        main.removeCallbacksAndMessages(null)
        uploadThread.quitSafely() // a pending final upload still runs first
        foreground = false
        instance = null
        requestTileUpdate()
        super.onDestroy()
    }

    companion object {
        const val ACTION_PAUSE = "com.nightfury.jarvis.PAUSE"
        const val ACTION_RESUME = "com.nightfury.jarvis.RESUME"
        const val ACTION_STOP = "com.nightfury.jarvis.STOP"
        private const val CHUNK_MS = 5 * 60_000L
        private const val TICK_MS = 15_000L
        private const val RETRY_MIN_MS = 60_000L
        private const val RETRY_MAX_MS = 30 * 60_000L
        private const val IDLE_UPLOAD_MS = 5 * 60_000L
        private const val PHONE_POLL_MS = 60_000L

        /** The running service, if any. The activity and the tile talk to it directly. */
        @Volatile
        var instance: RecorderService? = null
            private set
    }
}
