package com.nightfury.jarvis

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.net.Uri
import org.json.JSONArray
import org.json.JSONObject

/**
 * Money memory: sends bank and UPI messages to the Pi, read-only. Only messages from bank-style sender
 * IDs (like AX-HDFCBK) that mention an amount and a debit or credit leave the phone; anything that looks
 * like an OTP or a one-time code never does. Personal messages are never read past this filter.
 */
object SmsSync {
    private val SENDER = Regex("^([A-Z]{2}-)?[A-Z0-9]{5,9}(-[A-Z])?$")
    private val MONEY = Regex("(?i)((rs\\.?|inr|₹)\\s*[\\d,]+|debited|credited)")
    private val MOVE = Regex("(?i)\\b(debited|credited|spent|paid|sent|received|withdrawn|refund)")
    private val OTP = Regex("(?i)\\b(otp|one[- ]time password|verification code|do not share|never share|cvv)\\b")
    private const val EVERY_MS = 30 * 60 * 1000L
    private var lastRun = 0L

    fun granted(context: Context) =
        context.checkSelfPermission(Manifest.permission.READ_SMS) == PackageManager.PERMISSION_GRANTED

    fun isBankMessage(address: String, body: String) =
        SENDER.matches(address.uppercase()) && looksLikeBankMessage(body)

    /** For a message shared to Jarvis by hand: an amount, a debit or credit, and nothing like an OTP. */
    fun looksLikeBankMessage(body: String) =
        MONEY.containsMatchIn(body) && MOVE.containsMatchIn(body) && !OTP.containsMatchIn(body)

    fun maybeRun(context: Context, force: Boolean = false): String? {
        if (!BuildConfig.SMS) return null
        val settings = Settings(context)
        if (!settings.smsSync || !granted(context)) return null
        if (!force && System.currentTimeMillis() - lastRun < EVERY_MS) return null
        lastRun = System.currentTimeMillis()
        val since = settings.lastSmsDateMs.takeIf { it > 0 } ?: (System.currentTimeMillis() - 30L * 86_400_000)
        val messages = JSONArray()
        var newest = since
        context.contentResolver.query(
            Uri.parse("content://sms/inbox"), arrayOf("_id", "address", "body", "date"),
            "date > ?", arrayOf(since.toString()), "date ASC",
        )?.use { c ->
            while (c.moveToNext() && messages.length() < 500) {
                val address = c.getString(1) ?: ""
                val body = c.getString(2) ?: ""
                val date = c.getLong(3)
                newest = maxOf(newest, date)
                if (isBankMessage(address, body)) {
                    messages.put(JSONObject().put("id", c.getString(0)).put("address", address)
                        .put("body", body).put("date_ms", date))
                }
            }
        }
        if (messages.length() == 0) {
            settings.lastSmsDateMs = newest
            return null
        }
        val reply = PiApi.postBytes(settings, "/sms", JSONObject().put("messages", messages).toString().toByteArray(),
            "application/json")
        if (reply.ok) settings.lastSmsDateMs = newest
        return if (reply.ok) "money: ${reply.json?.optInt("transactions")} new" else reply.error
    }
}
