package com.nightfury.jarvis

import org.json.JSONObject
import java.io.File
import java.io.IOException
import java.net.HttpURLConnection
import java.net.URL

/** Calls to the Jarvis server on the Pi (over Tailscale). Network calls: never on the main thread. */
object PiApi {
    class Reply(val code: Int, val json: JSONObject?, val error: String?) {
        val ok get() = code == 200 && json != null
    }

    fun headers(settings: Settings) = mapOf("Authorization" to "Bearer ${settings.token}")

    fun clipUrl(settings: Settings, segmentId: Int) = "${settings.serverUrl}/clip?id=$segmentId"

    fun get(settings: Settings, path: String, timeoutMs: Int = 20_000): Reply =
        request(settings, "GET", path, null, null, timeoutMs)

    fun postJson(settings: Settings, path: String, body: JSONObject, timeoutMs: Int = 30_000): Reply =
        request(settings, "POST", path, body.toString().toByteArray(), "application/json", timeoutMs)

    fun postAudio(settings: Settings, path: String, file: File): Reply =
        request(settings, "POST", path, file.readBytes(), "audio/aac", 60_000)

    fun postBytes(settings: Settings, path: String, bytes: ByteArray, type: String, headers: Map<String, String> = emptyMap()): Reply =
        request(settings, "POST", path, bytes, type, 120_000, headers)

    private fun request(
        settings: Settings, method: String, path: String, body: ByteArray?, type: String?, timeoutMs: Int,
        headers: Map<String, String> = emptyMap(),
    ): Reply {
        if (settings.token.isBlank()) return Reply(0, null, "Add the Pi's token in Jarvis first.")
        val connection = try {
            URL(settings.serverUrl + path).openConnection() as HttpURLConnection
        } catch (e: Exception) {
            return Reply(0, null, "The Pi address in Jarvis isn't valid.")
        }
        return try {
            connection.requestMethod = method
            connection.connectTimeout = 15_000
            connection.readTimeout = timeoutMs
            connection.setRequestProperty("Authorization", "Bearer ${settings.token}")
            headers.forEach { (k, v) -> connection.setRequestProperty(k, v) }
            if (body != null) {
                connection.doOutput = true
                connection.setRequestProperty("Content-Type", type)
                connection.setFixedLengthStreamingMode(body.size)
                connection.outputStream.use { it.write(body) }
            }
            val code = connection.responseCode
            val stream = if (code < 400) connection.inputStream else connection.errorStream
            val text = stream?.bufferedReader()?.use { it.readText() } ?: ""
            val json = try { JSONObject(text) } catch (e: Exception) { null }
            val error = when {
                code == 200 -> null
                code == 401 -> "The Pi rejected the token."
                json?.optString("error")?.isNotBlank() == true -> json.optString("error")
                else -> "The Pi answered HTTP $code."
            }
            Reply(code, json, error)
        } catch (e: IOException) {
            Reply(0, null, "Can't reach the Pi – is Tailscale on? (${e.javaClass.simpleName})")
        } finally {
            connection.disconnect()
        }
    }
}
