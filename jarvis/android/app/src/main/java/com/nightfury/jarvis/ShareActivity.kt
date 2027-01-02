package com.nightfury.jarvis

import android.app.Activity
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.provider.OpenableColumns
import android.widget.Toast
import org.json.JSONArray
import org.json.JSONObject
import java.security.MessageDigest
import kotlin.concurrent.thread

/**
 * "Share to Jarvis" from any app: a link goes to your library (its main text is kept), other text
 * becomes a note, a PDF, image or document goes to your library, audio becomes a voice memo.
 */
class ShareActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val settings = Settings(applicationContext)
        val text = intent?.getStringExtra(Intent.EXTRA_TEXT)?.trim()
        @Suppress("DEPRECATION")
        val stream = intent?.getParcelableExtra<Uri>(Intent.EXTRA_STREAM)
        val type = intent?.type ?: ""
        thread {
            val reply = when {
                stream != null -> sendFile(settings, stream, type)
                text != null && Regex("^https?://\\S+$").matches(text) ->
                    PiApi.postJson(settings, "/library/link", JSONObject().put("url", text), 60_000)
                text != null && SmsSync.looksLikeBankMessage(text) -> {   // a bank SMS shared from Messages
                    val id = "share-" + MessageDigest.getInstance("SHA-256").digest(text.toByteArray())
                        .joinToString("") { "%02x".format(it) }.take(16)
                    val message = JSONObject().put("id", id).put("address", "shared").put("body", text)
                        .put("date_ms", System.currentTimeMillis())
                    PiApi.postJson(settings, "/sms", JSONObject().put("messages", JSONArray().put(message)))
                }
                text != null && text.isNotEmpty() -> PiApi.postJson(settings, "/memo", JSONObject().put("text", text))
                else -> null
            }
            runOnUiThread {
                val message = when {
                    reply == null -> "Nothing to share."
                    reply.ok && text != null && stream == null && SmsSync.looksLikeBankMessage(text) ->
                        if ((reply.json?.optInt("transactions") ?: 0) > 0) "Added to your money memory." else "Already in your money memory."
                    reply.ok -> if (stream != null && type.startsWith("audio/")) "Saved as a voice memo." else "Saved to Jarvis."
                    else -> "Couldn't save: ${reply.error}"
                }
                Toast.makeText(this, message, Toast.LENGTH_LONG).show()
                finish()
            }
        }
    }

    private fun sendFile(settings: Settings, uri: Uri, type: String): PiApi.Reply {
        val bytes = contentResolver.openInputStream(uri)?.use { it.readBytes() }
            ?: return PiApi.Reply(0, null, "couldn't read the file")
        if (type.startsWith("audio/")) return PiApi.postBytes(settings, "/memo", bytes, type)
        var name = "shared"
        contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use {
            if (it.moveToFirst()) name = it.getString(0) ?: name
        }
        return PiApi.postBytes(settings, "/library", bytes, type.ifEmpty { "application/octet-stream" },
            mapOf("X-Filename" to name))
    }
}
