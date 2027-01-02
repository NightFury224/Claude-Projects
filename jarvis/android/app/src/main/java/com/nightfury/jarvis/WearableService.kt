package com.nightfury.jarvis

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothGatt
import android.bluetooth.BluetoothGattCallback
import android.bluetooth.BluetoothGattCharacteristic
import android.bluetooth.BluetoothGattDescriptor
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothProfile
import android.bluetooth.le.ScanCallback
import android.bluetooth.le.ScanFilter
import android.bluetooth.le.ScanResult
import android.bluetooth.le.ScanSettings
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.os.Build
import android.os.Handler
import android.os.HandlerThread
import android.os.IBinder
import android.os.Looper
import android.os.ParcelUuid
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileOutputStream
import java.util.UUID

/**
 * Jarvis wearables over Bluetooth LE: the pendant (microphone) and the memory glasses (camera), both XIAO
 * ESP32-S3 Sense boards running jarvis/wearables firmware.
 *
 * - Pendant audio becomes the same 5-minute AAC chunks the phone records, and uploads the same way. While the
 *   pendant streams, the phone's own microphone rests (no double recording).
 * - Glasses photos go to the Pi's timeline (/photo); while the Pi can't be reached they wait on the phone.
 * - A button press on either bookmarks the last 5 minutes.
 * - Both follow the same switch as the phone: they record only while Jarvis is listening (not paused, not in
 *   quiet hours), and their LEDs show it.
 */
@SuppressLint("MissingPermission")  // asked for in MainActivity before this service starts
class WearableService : Service() {
    private lateinit var settings: Settings
    private lateinit var work: Handler
    private lateinit var thread: HandlerThread
    private val main = Handler(Looper.getMainLooper())
    private val gatts = mutableMapOf<String, BluetoothGatt>()
    private val writes = ArrayDeque<() -> Boolean>()
    private var busy = false
    private var audio: AacChunk? = null
    private var lastSeq = -1
    private val photos = mutableMapOf<Int, ByteArrayOutputStream>()
    private var lastAllowed: Boolean? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        settings = Settings(this)
        thread = HandlerThread("jarvis-wearables").also { it.start() }
        work = Handler(thread.looper)
        instance = this
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            stopAll()
            return START_NOT_STICKY
        }
        val n = notification("Looking for your pendant and glasses…")
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE)
        } else {
            startForeground(ID, n)
        }
        scan()
        main.removeCallbacks(tick)
        main.postDelayed(tick, 15_000)
        return START_STICKY
    }

    // ------------------------------------------------------------------ finding and connecting
    private fun scan() {
        val adapter = getSystemService(BluetoothManager::class.java)?.adapter ?: return status("No Bluetooth on this phone.")
        if (!adapter.isEnabled) return status("Turn on Bluetooth to connect your wearables.")
        val filters = listOf(PENDANT, GLASSES).map { ScanFilter.Builder().setServiceUuid(ParcelUuid(it)).build() }
        val scanSettings = ScanSettings.Builder().setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY).build()
        adapter.bluetoothLeScanner?.startScan(filters, scanSettings, scanner)
        main.postDelayed({ adapter.bluetoothLeScanner?.stopScan(scanner) }, 20_000)
    }

    private val scanner = object : ScanCallback() {
        override fun onScanResult(callbackType: Int, result: ScanResult) {
            val d = result.device
            if (gatts.containsKey(d.address)) return
            gatts[d.address] = d.connectGatt(this@WearableService, true, callback, BluetoothDevice.TRANSPORT_LE)
        }
    }

    private val callback = object : BluetoothGattCallback() {
        override fun onConnectionStateChange(gatt: BluetoothGatt, st: Int, newState: Int) {
            if (newState == BluetoothProfile.STATE_CONNECTED) {
                gatt.requestMtu(247)
            } else if (newState == BluetoothProfile.STATE_DISCONNECTED) {
                work.post { finishAudio() }
                lastAudioMs = 0
                status("Lost ${gatt.device.name ?: "a wearable"}; it reconnects when it's back in range.")
            }
        }

        override fun onMtuChanged(gatt: BluetoothGatt, mtu: Int, st: Int) {
            gatt.requestConnectionPriority(BluetoothGatt.CONNECTION_PRIORITY_HIGH)
            gatt.discoverServices()
        }

        override fun onServicesDiscovered(gatt: BluetoothGatt, st: Int) {
            gatt.getService(PENDANT)?.let { s ->
                subscribe(gatt, s.getCharacteristic(PENDANT_AUDIO))
                subscribe(gatt, s.getCharacteristic(PENDANT_BUTTON))
                subscribe(gatt, s.getCharacteristic(PENDANT_STATUS))
            }
            gatt.getService(GLASSES)?.let { s ->
                subscribe(gatt, s.getCharacteristic(GLASSES_PHOTO))
                subscribe(gatt, s.getCharacteristic(GLASSES_BUTTON))
                subscribe(gatt, s.getCharacteristic(GLASSES_STATUS))
            }
            lastAllowed = null
            main.post(tick)
            status("Connected: ${gatts.values.mapNotNull { it.device.name }.joinToString()}")
        }

        override fun onDescriptorWrite(gatt: BluetoothGatt, d: BluetoothGattDescriptor, st: Int) = next()

        override fun onCharacteristicWrite(gatt: BluetoothGatt, c: BluetoothGattCharacteristic, st: Int) = next()

        @Deprecated("Android 12 and older")
        override fun onCharacteristicChanged(gatt: BluetoothGatt, c: BluetoothGattCharacteristic) {
            @Suppress("DEPRECATION")
            received(c.uuid, c.value ?: return)
        }

        override fun onCharacteristicChanged(gatt: BluetoothGatt, c: BluetoothGattCharacteristic, value: ByteArray) =
            received(c.uuid, value)
    }

    /** Bluetooth allows one operation at a time: subscriptions and control writes wait their turn. */
    private fun enqueue(op: () -> Boolean) = synchronized(writes) {
        writes.addLast(op)
        if (!busy) next(fromCallback = false)
    }

    private fun next(fromCallback: Boolean = true) {
        synchronized(writes) {
            busy = false
            while (writes.isNotEmpty()) {
                if (writes.removeFirst()()) {
                    busy = true
                    return
                }
            }
        }
    }

    private fun subscribe(gatt: BluetoothGatt, c: BluetoothGattCharacteristic?) {
        c ?: return
        enqueue {
            gatt.setCharacteristicNotification(c, true)
            val d = c.getDescriptor(CCCD) ?: return@enqueue false
            if (Build.VERSION.SDK_INT >= 33) {
                gatt.writeDescriptor(d, BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE) == BluetoothGatt.GATT_SUCCESS
            } else {
                @Suppress("DEPRECATION")
                d.value = BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE
                @Suppress("DEPRECATION")
                gatt.writeDescriptor(d)
            }
        }
    }

    private fun control(service: UUID, char: UUID, text: String) {
        for (gatt in gatts.values) {
            val c = gatt.getService(service)?.getCharacteristic(char) ?: continue
            enqueue {
                val bytes = text.toByteArray()
                if (Build.VERSION.SDK_INT >= 33) {
                    gatt.writeCharacteristic(c, bytes, BluetoothGattCharacteristic.WRITE_TYPE_DEFAULT) == BluetoothGatt.GATT_SUCCESS
                } else {
                    @Suppress("DEPRECATION")
                    c.value = bytes
                    @Suppress("DEPRECATION")
                    gatt.writeCharacteristic(c)
                }
            }
        }
    }

    // ------------------------------------------------------------------ the same switch as the phone
    private fun allowed() = settings.wantRecording && !settings.manualPause && !settings.inQuietHours()

    private val tick: Runnable = object : Runnable {
        override fun run() {
            val ok = allowed()
            if (ok != lastAllowed) {
                lastAllowed = ok
                control(PENDANT, PENDANT_CONTROL, if (ok) "1" else "0")
                control(GLASSES, GLASSES_CONTROL, if (ok) "1" else "0")
                if (!ok) work.post { finishAudio() }
            }
            work.post { uploadWaitingPhotos() }
            main.postDelayed(this, 15_000)
        }
    }

    // ------------------------------------------------------------------ what arrives
    private fun received(uuid: UUID, value: ByteArray) {
        bleBytes += value.size
        when (uuid) {
            PENDANT_STATUS -> statusPacket("pendant", value)
            GLASSES_STATUS -> statusPacket("glasses", value)
            PENDANT_AUDIO -> work.post { audioPacket(value) }
            GLASSES_PHOTO -> work.post { photoPacket(value) }
            PENDANT_BUTTON, GLASSES_BUTTON -> work.post { bookmark() }
        }
    }

    /** The board's own minute report (firmware sendStatus): uptime, free memory, battery, chip temperature. */
    private fun statusPacket(device: String, p: ByteArray) {
        if (p.size < 12) return
        fun u(i: Int, n: Int): Long { var v = 0L; for (k in 0 until n) v = v or ((p[i + k].toLong() and 0xFF) shl (8 * k)); return v }
        val temp = (u(10, 2).toInt().toShort()).toInt() / 10.0
        boards[device] = JSONObject().put("ts", System.currentTimeMillis()).put("uptime_s", u(0, 4))
            .put("free_heap_kb", u(4, 4) / 1024.0).put("battery_mv", u(8, 2)).put("chip_temp_c", temp)
    }

    private fun audioPacket(packet: ByteArray) {
        if (!allowed() || packet.size <= Adpcm.HEADER) return
        lastAudioMs = System.currentTimeMillis()
        val seq = Adpcm.seq(packet)
        var chunk = audio
        if (chunk == null || System.currentTimeMillis() - chunk.startMs >= CHUNK_MS) {
            finishAudio()
            chunk = AacChunk(this).also { audio = it }
            lastSeq = -1
        }
        if (lastSeq >= 0) {   // lost packets: keep the clock right with silence (up to a second)
            val missing = ((seq - lastSeq - 1) and 0xFFFF).coerceAtMost(50)
            repeat(missing) { chunk.write(ShortArray(Adpcm.SAMPLES)) }
        }
        lastSeq = seq
        chunk.write(Adpcm.decode(packet))
    }

    private fun finishAudio() {
        audio?.finish()
        audio = null
        lastSeq = -1
    }

    private fun photoPacket(p: ByteArray) {
        if (p.isEmpty()) return
        val id = if (p.size >= 3) (p[1].toInt() and 0xFF) or ((p[2].toInt() and 0xFF) shl 8) else return
        when (p[0].toInt().toChar()) {
            'P' -> photos[id] = ByteArrayOutputStream()
            'C' -> photos[id]?.write(p, 7, p.size - 7)
            'E' -> {
                val jpeg = photos.remove(id)?.toByteArray() ?: return
                if (allowed() && jpeg.size > 1000) savePhoto(jpeg, System.currentTimeMillis())
            }
        }
    }

    private fun photoDir() = File(filesDir, "photos").apply { mkdirs() }

    private fun savePhoto(jpeg: ByteArray, takenMs: Long) {
        File(photoDir(), "$takenMs.jpg").writeBytes(jpeg)
        uploadWaitingPhotos()
    }

    private fun uploadWaitingPhotos() {
        if (!Uploader.networkOk(this, settings.wifiOnly)) return
        for (f in photoDir().listFiles()?.sortedBy { it.name } ?: return) {
            val reply = PiApi.postBytes(settings, "/photo", f.readBytes(), "image/jpeg", mapOf("X-Taken-Ms" to f.nameWithoutExtension))
            if (!reply.ok) return
            f.delete()
        }
    }

    private fun bookmark() {
        val reply = PiApi.postJson(settings, "/star", JSONObject().put("minutes", 5))
        status(if (reply.ok) "Bookmarked the last 5 minutes." else "Couldn't bookmark: ${reply.error}")
    }

    // ------------------------------------------------------------------ notification
    private fun notification(text: String): Notification {
        val manager = getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(NotificationChannel(CHANNEL, "Wearables", NotificationManager.IMPORTANCE_LOW))
        val stop = PendingIntent.getService(this, 1, Intent(this, WearableService::class.java).setAction(ACTION_STOP),
            PendingIntent.FLAG_IMMUTABLE)
        return Notification.Builder(this, CHANNEL)
            .setSmallIcon(R.drawable.ic_mic)
            .setContentTitle("Jarvis wearables")
            .setContentText(text)
            .setOngoing(true)
            .setContentIntent(PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE))
            .addAction(Notification.Action.Builder(null, "Disconnect", stop).build())
            .build()
    }

    private fun status(text: String) {
        lastStatus = text
        getSystemService(NotificationManager::class.java).notify(ID, notification(text))
    }

    private fun stopAll() {
        main.removeCallbacks(tick)
        control(PENDANT, PENDANT_CONTROL, "0")
        control(GLASSES, GLASSES_CONTROL, "0")
        main.postDelayed({
            gatts.values.forEach { it.close() }
            gatts.clear()
            work.post { finishAudio() }
            lastAudioMs = 0
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
        }, 500)
    }

    override fun onDestroy() {
        instance = null
        lastAudioMs = 0
        thread.quitSafely()
        super.onDestroy()
    }

    companion object {
        val PENDANT: UUID = UUID.fromString("6a1d1000-4a5a-4b4e-9a1e-6a6172766973")
        val PENDANT_AUDIO: UUID = UUID.fromString("6a1d1001-4a5a-4b4e-9a1e-6a6172766973")
        val PENDANT_CONTROL: UUID = UUID.fromString("6a1d1002-4a5a-4b4e-9a1e-6a6172766973")
        val PENDANT_BUTTON: UUID = UUID.fromString("6a1d1003-4a5a-4b4e-9a1e-6a6172766973")
        val GLASSES: UUID = UUID.fromString("6a1d2000-4a5a-4b4e-9a1e-6a6172766973")
        val GLASSES_PHOTO: UUID = UUID.fromString("6a1d2001-4a5a-4b4e-9a1e-6a6172766973")
        val GLASSES_CONTROL: UUID = UUID.fromString("6a1d2002-4a5a-4b4e-9a1e-6a6172766973")
        val GLASSES_BUTTON: UUID = UUID.fromString("6a1d2003-4a5a-4b4e-9a1e-6a6172766973")
        val PENDANT_STATUS: UUID = UUID.fromString("6a1d1005-4a5a-4b4e-9a1e-6a6172766973")
        val GLASSES_STATUS: UUID = UUID.fromString("6a1d2005-4a5a-4b4e-9a1e-6a6172766973")

        /** Bytes received from the wearables, and each board's latest minute report (for DeviceStats). */
        @Volatile var bleBytes = 0L
        val boards: MutableMap<String, JSONObject> = java.util.concurrent.ConcurrentHashMap()
        private val CCCD: UUID = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb")
        const val ACTION_STOP = "com.nightfury.jarvis.WEARABLES_STOP"
        private const val CHANNEL = "wearables"
        private const val ID = 3
        private const val CHUNK_MS = 5 * 60_000L

        @Volatile var lastAudioMs = 0L

        /** The pendant sent audio in the last 10 s: the phone's own microphone rests meanwhile. */
        fun streaming() = System.currentTimeMillis() - lastAudioMs < 10_000
        @Volatile var instance: WearableService? = null
        @Volatile var lastStatus = "Not connected."
    }
}

/** 16 kHz mono PCM -> AAC-LC in ADTS frames, written like the phone's own chunks (recording/ then ready/). */
class AacChunk(private val context: Context) {
    val startMs = System.currentTimeMillis()
    private val file = File(Chunks.recordingDir(context), "$startMs.aac")
    private val out = FileOutputStream(file)
    private val codec: MediaCodec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_AUDIO_AAC).apply {
        val format = MediaFormat.createAudioFormat(MediaFormat.MIMETYPE_AUDIO_AAC, Chunks.SAMPLE_RATE, 1).apply {
            setInteger(MediaFormat.KEY_AAC_PROFILE, MediaCodecInfo.CodecProfileLevel.AACObjectLC)
            setInteger(MediaFormat.KEY_BIT_RATE, Chunks.BIT_RATE)
            setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 16_384)
        }
        configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        start()
    }
    private val info = MediaCodec.BufferInfo()
    private var samples = 0L

    fun write(pcm: ShortArray) {
        var offset = 0
        while (offset < pcm.size) {
            val i = codec.dequeueInputBuffer(10_000)
            if (i < 0) {
                drain()
                continue
            }
            val buf = codec.getInputBuffer(i) ?: continue
            buf.clear()
            buf.order(java.nio.ByteOrder.LITTLE_ENDIAN)   // PCM 16-bit little-endian, as the encoder expects
            val n = minOf(pcm.size - offset, buf.remaining() / 2)
            for (k in 0 until n) buf.putShort(pcm[offset + k])
            codec.queueInputBuffer(i, 0, n * 2, samples * 1_000_000 / Chunks.SAMPLE_RATE, 0)
            samples += n
            offset += n
            drain()
        }
    }

    private fun drain(end: Boolean = false) {
        var waits = 0
        while (true) {
            val o = codec.dequeueOutputBuffer(info, if (end) 10_000 else 0)
            if (o == MediaCodec.INFO_TRY_AGAIN_LATER) {
                if (!end || ++waits > 100) return      // nothing ready now (or the end never came: give up)
                continue
            }
            if (o < 0) continue                        // format or buffers changed: ask again
            val buf = codec.getOutputBuffer(o)
            if (buf != null && info.size > 0 && info.flags and MediaCodec.BUFFER_FLAG_CODEC_CONFIG == 0) {
                val frame = ByteArray(info.size)
                buf.position(info.offset)
                buf.get(frame)
                out.write(adts(frame.size))
                out.write(frame)
            }
            codec.releaseOutputBuffer(o, false)
            if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) return
        }
    }

    fun finish() {
        try {
            val i = codec.dequeueInputBuffer(10_000)
            if (i >= 0) codec.queueInputBuffer(i, 0, 0, samples * 1_000_000 / Chunks.SAMPLE_RATE, MediaCodec.BUFFER_FLAG_END_OF_STREAM)
            drain(end = true)
        } catch (e: Exception) {
            // keep what was written: every ADTS frame stands alone
        }
        codec.stop()
        codec.release()
        out.close()
        Chunks.finish(context, file, startMs, startMs + samples * 1000 / Chunks.SAMPLE_RATE)
    }

    /** The 7-byte ADTS header: AAC-LC, 16 kHz (index 8), mono. */
    private fun adts(payload: Int): ByteArray {
        val len = payload + 7
        return byteArrayOf(0xFF.toByte(), 0xF1.toByte(), ((1 shl 6) or (8 shl 2)).toByte(),
            ((1 shl 6) or (len shr 11)).toByte(), ((len and 0x7FF) shr 3).toByte(), (((len and 7) shl 5) or 0x1F).toByte(),
            0xFC.toByte())
    }
}
