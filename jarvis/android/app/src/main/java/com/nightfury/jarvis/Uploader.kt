package com.nightfury.jarvis

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.os.Build
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Sends finished chunks to the Pi, oldest first. A chunk is deleted from the phone only after the Pi
 * confirms it stored exactly those bytes, by echoing back their SHA-256.
 */
object Uploader {
    class Result(val ok: Boolean, val pending: Int, val message: String)

    @Synchronized
    fun drain(context: Context): Result {
        val settings = Settings(context)
        val files = Chunks.ready(context)
        val result = when {
            files.isEmpty() -> Result(true, 0, "nothing waiting")
            settings.token.isBlank() -> Result(false, files.size, "add the Pi's token in Jarvis")
            !networkOk(context, settings.wifiOnly) ->
                Result(false, files.size, if (settings.wifiOnly) "waiting for Wi-Fi" else "no network")
            else -> send(settings, files)
        }
        if (files.isNotEmpty()) settings.lastUpload = "${time()} – ${result.message}"
        return result
    }

    private fun send(settings: Settings, files: List<File>): Result {
        var sent = 0
        for (file in files) {
            val problem = upload(settings, file)
            if (problem != null) return Result(false, files.size - sent, problem)
            file.delete()
            sent++
        }
        return Result(true, 0, "sent $sent chunk${if (sent == 1) "" else "s"}")
    }

    /** null when the Pi confirmed the chunk, otherwise what went wrong. */
    private fun upload(settings: Settings, file: File): String? {
        val parts = file.nameWithoutExtension.split('_')
        val bytes = file.readBytes() // a 5-minute chunk is about 1.2 MB
        val sha = sha256(bytes)
        val connection = try {
            URL("${settings.serverUrl}/upload").openConnection() as HttpURLConnection
        } catch (e: Exception) {
            return "the Pi address in Jarvis isn't valid"
        }
        return try {
            connection.requestMethod = "POST"
            connection.doOutput = true
            connection.connectTimeout = 15_000
            connection.readTimeout = 60_000
            connection.setFixedLengthStreamingMode(bytes.size)
            connection.setRequestProperty("Authorization", "Bearer ${settings.token}")
            connection.setRequestProperty("Content-Type", "audio/aac")
            connection.setRequestProperty("X-Start-Ms", parts.getOrElse(0) { "0" })
            connection.setRequestProperty("X-Duration-Ms", parts.getOrElse(1) { "0" })
            connection.setRequestProperty("X-Sha256", sha)
            connection.setRequestProperty("X-Device", Build.MODEL)
            connection.outputStream.use { it.write(bytes) }
            val code = connection.responseCode
            val body = readBody(connection, code)
            when {
                code == 200 && body.contains(sha) -> null
                code == 401 -> "the Pi rejected the token"
                code == 507 -> "the Pi is low on disk space"
                else -> "the Pi answered HTTP $code"
            }
        } catch (e: IOException) {
            "can't reach the Pi – is Tailscale on? (${e.javaClass.simpleName})"
        } finally {
            connection.disconnect()
        }
    }

    /** For the "Test connection" button. Runs the network call, so not on the main thread. */
    fun health(settings: Settings): String {
        if (settings.token.isBlank()) return "Add the token from the Pi first."
        return try {
            val connection = URL("${settings.serverUrl}/health").openConnection() as HttpURLConnection
            connection.connectTimeout = 10_000
            connection.readTimeout = 10_000
            connection.setRequestProperty("Authorization", "Bearer ${settings.token}")
            val code = connection.responseCode
            val body = readBody(connection, code)
            connection.disconnect()
            val freeMb = Regex("\"free_mb\"\\s*:\\s*(\\d+)").find(body)?.groupValues?.get(1)?.toLongOrNull()
            val voice = when {
                body.contains("\"voice_enrolled\": false") -> " Your voice isn't enrolled yet: tap Teach it my voice so your lines are marked."
                body.contains("\"voice_enrolled\": true") -> " Your voice is enrolled."
                else -> ""
            }
            when (code) {
                200 -> (if (freeMb != null) "Connected. ${freeMb / 1024} GB free on the Pi." else "Connected.") + voice
                401 -> "The Pi rejected the token."
                else -> "The Pi answered HTTP $code."
            }
        } catch (e: Exception) {
            "Can't reach ${settings.serverUrl} – is Tailscale on? (${e.javaClass.simpleName})"
        }
    }

    fun networkOk(context: Context, wifiOnly: Boolean): Boolean {
        val manager = context.getSystemService(ConnectivityManager::class.java)
        val caps = manager.getNetworkCapabilities(manager.activeNetwork) ?: return false
        if (!caps.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)) return false
        return !wifiOnly || onWifi(manager)
    }

    /**
     * Is the phone on Wi-Fi (or Ethernet) underneath? With Tailscale on, the active network is the VPN, which
     * doesn't say it's unmetered, so look at the real networks instead: any non-VPN Wi-Fi or Ethernet network
     * with internet counts.
     */
    @Suppress("DEPRECATION")  // allNetworks: fine on every Android this app supports (10+)
    fun onWifi(manager: ConnectivityManager): Boolean = manager.allNetworks.any { network ->
        val c = manager.getNetworkCapabilities(network) ?: return@any false
        !c.hasTransport(NetworkCapabilities.TRANSPORT_VPN) &&
            (c.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) || c.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET)) &&
            c.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
    }

    private fun readBody(connection: HttpURLConnection, code: Int): String {
        val stream = if (code < 400) connection.inputStream else connection.errorStream
        return stream?.bufferedReader()?.use { it.readText() } ?: ""
    }

    private fun sha256(bytes: ByteArray): String =
        MessageDigest.getInstance("SHA-256").digest(bytes).joinToString("") {
            (it.toInt() and 0xff).toString(16).padStart(2, '0')
        }

    private fun time(): String = SimpleDateFormat("HH:mm", Locale.US).format(Date())
}
