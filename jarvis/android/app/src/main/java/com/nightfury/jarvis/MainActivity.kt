package com.nightfury.jarvis

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Typeface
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
    private lateinit var serverField: EditText
    private lateinit var tokenField: EditText
    private lateinit var wifiOnlySwitch: Switch
    private lateinit var quietSwitch: Switch
    private lateinit var quietStartField: EditText
    private lateinit var quietEndField: EditText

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
        column.addView(button("Upload now") { uploadNow() })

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
    }
}
