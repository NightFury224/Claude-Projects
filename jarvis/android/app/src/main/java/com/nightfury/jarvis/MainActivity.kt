package com.nightfury.jarvis

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Typeface
import android.media.MediaRecorder
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import android.text.InputType
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Switch
import android.widget.TextView
import android.widget.Toast
import java.io.File
import kotlin.concurrent.thread
import android.provider.Settings as SystemSettings

/** One screen: status, Start/Stop, Pause/Resume, and the settings. */
class MainActivity : Activity() {
    private lateinit var settings: Settings
    private lateinit var status: TextView
    private lateinit var details: TextView
    private lateinit var startStop: Button
    private lateinit var pauseResume: Button
    private lateinit var connection: TextView
    private lateinit var usage: TextView
    private lateinit var serverField: EditText
    private lateinit var tokenField: EditText
    private lateinit var wifiOnlySwitch: Switch
    private lateinit var quietSwitch: Switch
    private lateinit var quietStartField: EditText
    private lateinit var quietEndField: EditText
    private lateinit var healthSwitch: Switch
    private lateinit var smsSwitch: Switch
    private lateinit var lifeStatus: TextView
    private lateinit var enrolButton: Button
    private lateinit var enrolStatus: TextView
    private var enrolRecorder: MediaRecorder? = null

    private val main = Handler(Looper.getMainLooper())
    private val poll = object : Runnable {
        override fun run() {
            render()
            main.postDelayed(this, 1_000)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        settings = Settings(this)
        setContentView(layout())
    }

    override fun onResume() {
        super.onResume()
        main.post(poll)
    }

    override fun onPause() {
        super.onPause()
        main.removeCallbacks(poll)
    }

    private fun layout(): View {
        val column = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(24), dp(20), dp(32))
        }
        status = label(26f, bold = true)
        details = label(15f)
        startStop = button("Start listening") { onStartStop() }
        pauseResume = button("Pause") { RecorderService.instance?.togglePause() }
        column.addView(status)
        column.addView(details)
        column.addView(row(startStop, pauseResume))
        column.addView(row(button("Upload now") { uploadNow() },
            button("Ask Jarvis") { startActivity(Intent(this, AskActivity::class.java)) }))

        column.addView(heading("Your voice"))
        column.addView(label(14f).apply {
            text = "The Pi uses your voice to mark which lines in a conversation are yours. " +
                "Tap below and talk for 30 seconds, as you normally would, in English and Hindi. " +
                "If you're stuck, read this aloud:\n\n“Hi Jarvis, this is my voice. I'm recording this so you " +
                "can tell when I'm the one speaking. Today I have classes in the morning and work in the " +
                "evening. Aaj mausam accha hai. Kal class subah nau baje hai. Ek, do, teen, chaar, paanch, " +
                "chhe, saat, aath, nau, das.”\n\nListening pauses while you record, and resumes after."
        })
        enrolButton = button("Teach it my voice (30 s)") { teachVoice() }
        enrolStatus = label(14f)
        column.addView(enrolButton)
        column.addView(enrolStatus)

        column.addView(heading("Life timeline"))
        column.addView(label(14f).apply {
            text = "Your days on one timeline on the Pi. Each part is off until you turn it on."
        })
        healthSwitch = switch("Health from your watch (Health Connect)", settings.healthSync)
        smsSwitch = switch("Money memory: bank SMS, read-only, never OTPs", settings.smsSync)
        lifeStatus = label(14f)
        column.addView(healthSwitch)
        if (BuildConfig.SMS) {
            column.addView(row(
                button(if (HealthSync.supported()) "Allow health data" else "Health needs Android 14") { allowHealth() },
                button("Allow bank SMS") { requestPermissions(arrayOf(Manifest.permission.READ_SMS), SMS_PERMISSION) }))
            column.addView(smsSwitch)
        } else {
            column.addView(button(if (HealthSync.supported()) "Allow health data" else "Health needs Android 14") { allowHealth() })
            column.addView(label(14f).apply {
                text = "Money memory: in Messages, long-press a bank SMS → Share → Jarvis, and it goes into your " +
                    "ledger (never OTPs). Automatic reading of bank SMS is in the SMS version of Jarvis, which has to " +
                    "be installed from a computer: Play Protect blocks apps that read SMS when installed from a browser."
            })
        }
        column.addView(button(if (BuildConfig.SMS) "Sync health and money now" else "Sync health now") { syncLife() })
        column.addView(lifeStatus)
        column.addView(label(14f).apply {
            text = "Location: install the OwnTracks app and set Mode: HTTP, URL: ${settings.serverUrl}/owntracks, " +
                "Authentication on, any username, and the Pi's token as the password. Share links, PDFs and notes " +
                "to Jarvis from any app's Share button."
        })

        column.addView(heading("Wearables"))
        column.addView(label(14f).apply {
            text = "The Jarvis pendant (microphone) and memory glasses (camera) connect over Bluetooth. They record only " +
                "while Jarvis is listening (not paused, not in quiet hours), their light shows it, and the button " +
                "bookmarks the moment. While the pendant streams, the phone's microphone rests."
        })
        val wearStatus = label(14f).apply { text = WearableService.lastStatus }
        column.addView(row(
            button("Connect wearables") {
                if (Build.VERSION.SDK_INT >= 31) {
                    requestPermissions(arrayOf(Manifest.permission.BLUETOOTH_SCAN, Manifest.permission.BLUETOOTH_CONNECT), BLE_PERMISSION)
                } else {
                    requestPermissions(arrayOf(Manifest.permission.ACCESS_FINE_LOCATION), BLE_PERMISSION)
                }
            },
            button("Disconnect") {
                startService(Intent(this, WearableService::class.java).setAction(WearableService.ACTION_STOP))
                wearStatus.text = "Disconnected."
            }))
        column.addView(wearStatus)

        column.addView(heading("Hands"))
        column.addView(label(14f).apply {
            text = "Alarms, timers and directions you ask Jarvis for (Telegram /alarm, /timer, /navigate) arrive as a " +
                "notification: tap it to run. Do Not Disturb can switch by itself (/dnd on, or a rule like \"during " +
                "meetings\") once you allow it here."
        })
        column.addView(button("Allow Do Not Disturb control") {
            startActivity(Intent(android.provider.Settings.ACTION_NOTIFICATION_POLICY_ACCESS_SETTINGS))
        })

        column.addView(heading("Pi"))
        serverField = field("http://pi5.….ts.net:8770", settings.serverUrl, password = false)
        tokenField = field("Token from the Pi", settings.token, password = true)
        wifiOnlySwitch = switch("Upload on Wi-Fi only", settings.wifiOnly)
        connection = label(14f)
        column.addView(serverField)
        column.addView(tokenField)
        column.addView(wifiOnlySwitch)
        column.addView(button("Test connection") { testConnection() })
        column.addView(connection)

        column.addView(heading("Quiet hours"))
        column.addView(label(14f).apply {
            text = "Nothing is recorded in this window, every day — for example school hours. " +
                "Tapping Resume during it records anyway, for the rest of that day."
        })
        quietSwitch = switch("Use quiet hours", settings.quietEnabled)
        quietStartField = field("From, e.g. 08:00", Settings.formatMinutes(settings.quietStart), password = false)
        quietEndField = field("Until, e.g. 15:00", Settings.formatMinutes(settings.quietEnd), password = false)
        column.addView(quietSwitch)
        column.addView(row(quietStartField, quietEndField))

        column.addView(button("Save settings") { save() })
        column.addView(heading("Resources"))
        usage = label(14f)
        column.addView(usage)
        column.addView(label(14f).apply {
            text = "Every 5 minutes while Jarvis runs, it measures what it costs this phone and sends it to the Pi " +
                "(with the Pi, laptop and wearables: Telegram /resources, or the dashboard's Resources tab)."
        })
        column.addView(heading("Reliability"))
        column.addView(button("Let Jarvis run in the background") { askBatteryExemption() })
        column.addView(label(14f).apply {
            text = "Realme closes background apps aggressively. Also allow Jarvis under Settings → Apps → " +
                "Jarvis → Battery → Allow background activity."
        })
        return ScrollView(this).apply { addView(column) }
    }

    private fun render() {
        val service = RecorderService.instance
        val state = service?.state()
        status.text = when (state) {
            RecorderService.Listening.ON -> "● Listening"
            RecorderService.Listening.PAUSED -> "Paused"
            RecorderService.Listening.QUIET -> "Quiet hours"
            RecorderService.Listening.UNAVAILABLE -> "Microphone unavailable"
            null -> "Off"
        }
        startStop.text = if (service == null) "Start listening" else "Stop"
        pauseResume.isEnabled = service != null
        pauseResume.text = if (state == RecorderService.Listening.ON) "Pause" else "Resume"
        val pending = Chunks.ready(this)
        val today = Chunks.describe(settings.recordedTodayMs() + (service?.currentChunkMs() ?: 0L))
        details.text = "Recorded today: $today\n" +
            "Waiting to upload: ${pending.size} (${pending.sumOf { it.length() } / 1024} KB)\n" +
            "Last upload: ${settings.lastUpload}"
        usage.text = DeviceStats.summary(this)
    }

    private fun onStartStop() {
        val service = RecorderService.instance
        if (service != null) {
            service.stopEverything()
            return
        }
        val missing = mutableListOf<String>()
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            missing.add(Manifest.permission.RECORD_AUDIO)
        }
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            missing.add(Manifest.permission.POST_NOTIFICATIONS)
        }
        if (missing.isEmpty()) startService() else requestPermissions(missing.toTypedArray(), PERMISSIONS)
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults)
        if (requestCode == ENROL_PERMISSION) {
            if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) teachVoice()
            return
        }
        if (requestCode == BLE_PERMISSION) {
            if (grantResults.isNotEmpty() && grantResults.all { it == PackageManager.PERMISSION_GRANTED }) {
                startForegroundService(Intent(this, WearableService::class.java))
                toast("Looking for your pendant and glasses. Their status is in the Jarvis wearables notification.")
            } else {
                toast("Jarvis needs Bluetooth permission to reach your wearables.")
            }
            return
        }
        if (requestCode != PERMISSIONS) return
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) {
            startService()
        } else {
            toast("Jarvis needs the microphone permission to listen.")
        }
    }

    private fun startService() {
        settings.manualPause = false
        startForegroundService(Intent(this, RecorderService::class.java))
    }

    private fun save(): Boolean {
        val start = Settings.parseMinutes(quietStartField.text.toString())
        val end = Settings.parseMinutes(quietEndField.text.toString())
        if (start == null || end == null) {
            toast("Quiet hours need times like 08:00 and 15:00.")
            return false
        }
        settings.serverUrl = serverField.text.toString()
        settings.token = tokenField.text.toString()
        settings.wifiOnly = wifiOnlySwitch.isChecked
        settings.quietEnabled = quietSwitch.isChecked
        settings.quietStart = start
        settings.quietEnd = end
        settings.healthSync = healthSwitch.isChecked
        settings.smsSync = BuildConfig.SMS && smsSwitch.isChecked
        RecorderService.instance?.refresh()
        toast("Saved")
        return true
    }

    private fun testConnection() {
        if (!save()) return
        connection.text = "Checking…"
        thread {
            val message = Uploader.health(Settings(applicationContext))
            runOnUiThread { connection.text = message }
        }
    }

    private fun uploadNow() {
        thread {
            val result = Uploader.drain(applicationContext)
            runOnUiThread {
                toast(result.message.replaceFirstChar { it.uppercase() })
                render()
            }
        }
    }

    private fun allowHealth() {
        if (!HealthSync.supported()) {
            toast("Health Connect without extra libraries needs Android 14 or newer.")
            return
        }
        requestPermissions(HealthSync.PERMISSIONS, HEALTH_PERMISSION)
    }

    private fun syncLife() {
        if (!save()) return
        lifeStatus.text = "Syncing…"
        thread {
            val results = listOfNotNull(
                try { HealthSync.maybeRun(applicationContext, force = true) } catch (e: Exception) { "health: ${e.message}" },
                try { SmsSync.maybeRun(applicationContext, force = true) } catch (e: Exception) { "money: ${e.message}" },
            )
            runOnUiThread {
                lifeStatus.text = results.joinToString("\n").ifEmpty {
                    "Nothing to send (turn a switch on, allow it, and Save)."
                }
            }
        }
    }

    private fun teachVoice() {
        if (enrolRecorder != null) return
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), ENROL_PERMISSION)
            return
        }
        if (settings.token.isBlank()) {
            toast("Add the Pi's address and token, and save, first.")
            return
        }
        val service = RecorderService.instance
        val wasListening = service?.state() == RecorderService.Listening.ON
        if (wasListening) service?.togglePause()   // one recorder at a time on the microphone
        val file = File(cacheDir, "enrol.aac")
        val r = if (Build.VERSION.SDK_INT >= 31) MediaRecorder(this) else @Suppress("DEPRECATION") MediaRecorder()
        try {
            r.setAudioSource(MediaRecorder.AudioSource.VOICE_RECOGNITION)
            r.setOutputFormat(MediaRecorder.OutputFormat.AAC_ADTS)
            r.setAudioEncoder(MediaRecorder.AudioEncoder.AAC)
            r.setAudioChannels(1)
            r.setAudioSamplingRate(Chunks.SAMPLE_RATE)
            r.setAudioEncodingBitRate(Chunks.BIT_RATE)
            r.setOutputFile(file.absolutePath)
            r.prepare()
            r.start()
        } catch (e: Exception) {
            r.release()
            if (wasListening) RecorderService.instance?.togglePause()
            toast("Couldn't use the microphone (is a call or another app using it?).")
            return
        }
        enrolRecorder = r
        enrolButton.isEnabled = false
        enrolStatus.text = ""
        var left = ENROL_SECONDS
        main.post(object : Runnable {
            override fun run() {
                if (left > 0) {
                    enrolButton.text = "Keep talking… $left s"
                    left--
                    main.postDelayed(this, 1_000)
                } else {
                    finishEnrol(file, wasListening)
                }
            }
        })
    }

    private fun finishEnrol(file: File, resume: Boolean) {
        try {
            enrolRecorder?.stop()
        } catch (e: Exception) {
            // stop() throws if nothing was captured; the Pi will say there wasn't enough speech
        }
        enrolRecorder?.release()
        enrolRecorder = null
        if (resume) RecorderService.instance?.togglePause()
        enrolButton.text = "Teach it my voice (30 s)"
        enrolStatus.text = "Sending to the Pi…"
        val appSettings = Settings(applicationContext)
        thread {
            val sent = PiApi.postAudio(appSettings, "/enrol", file)
            file.delete()
            if (!sent.ok) {
                runOnUiThread {
                    enrolStatus.text = sent.error
                    enrolButton.isEnabled = true
                }
                return@thread
            }
            val stored = sent.json!!.optString("stored")
            runOnUiThread { enrolStatus.text = "The Pi is learning your voice…" }
            var message = "The Pi hasn't finished yet. Tap Test connection in a minute to check."
            for (i in 0 until 40) {
                Thread.sleep(3_000)
                val j = PiApi.get(appSettings, "/enrol/status").json ?: continue
                if (j.optString("file") == stored) {
                    message = if (j.optBoolean("ok")) {
                        "Learned your voice from ${j.optInt("seconds")} s of speech. From now on your own " +
                            "lines are marked as yours."
                    } else {
                        "That didn't work: ${j.optString("error")} Try again, talking the whole 30 seconds."
                    }
                    break
                }
            }
            runOnUiThread {
                enrolStatus.text = message
                enrolButton.isEnabled = true
            }
        }
    }

    private fun askBatteryExemption() {
        val power = getSystemService(PowerManager::class.java)
        if (power.isIgnoringBatteryOptimizations(packageName)) {
            toast("Already allowed.")
        } else {
            startActivity(
                Intent(SystemSettings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName")),
            )
        }
    }

    private fun label(size: Float, bold: Boolean = false) = TextView(this).apply {
        textSize = size
        if (bold) setTypeface(typeface, Typeface.BOLD)
        setPadding(0, dp(6), 0, dp(6))
    }

    private fun heading(text: String) = label(19f, bold = true).apply {
        this.text = text
        setPadding(0, dp(24), 0, dp(4))
    }

    private fun button(text: String, onClick: () -> Unit) = Button(this).apply {
        this.text = text
        setOnClickListener { onClick() }
    }

    private fun field(hint: String, value: String, password: Boolean) = EditText(this).apply {
        this.hint = hint
        setText(value)
        setSingleLine(true)
        inputType = if (password) {
            InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_PASSWORD
        } else {
            InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
        }
    }

    private fun switch(text: String, checked: Boolean) = Switch(this).apply {
        this.text = text
        isChecked = checked
        setPadding(0, dp(8), 0, dp(8))
    }

    private fun row(vararg views: View) = LinearLayout(this).apply {
        orientation = LinearLayout.HORIZONTAL
        views.forEach { addView(it, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)) }
    }

    private fun dp(value: Int) = (value * resources.displayMetrics.density).toInt()

    private fun toast(text: String) = Toast.makeText(this, text, Toast.LENGTH_SHORT).show()

    companion object {
        private const val PERMISSIONS = 1
        private const val ENROL_PERMISSION = 2
        private const val HEALTH_PERMISSION = 3
        private const val SMS_PERMISSION = 4
        private const val BLE_PERMISSION = 5
        private const val ENROL_SECONDS = 30
    }
}
