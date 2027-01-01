package com.nightfury.jarvis

import android.app.Activity
import android.app.AlertDialog
import android.content.Intent
import android.graphics.Typeface
import android.media.AudioAttributes
import android.media.MediaPlayer
import android.net.Uri
import android.os.Bundle
import android.speech.RecognizerIntent
import android.text.InputType
import android.view.View
import android.widget.Button
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import org.json.JSONObject
import kotlin.concurrent.thread

/**
 * Ask your memory. The Pi finds the moments that answer the question and a model answers from only
 * those; each moment it used is listed, and tapping one plays it while the Pi still keeps its audio.
 */
class AskActivity : Activity() {
    private lateinit var settings: Settings
    private lateinit var question: EditText
    private lateinit var askButton: Button
    private lateinit var answer: TextView
    private lateinit var moments: LinearLayout
    private var player: MediaPlayer? = null

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        settings = Settings(this)
        setContentView(layout())
        intent?.getStringExtra(Intent.EXTRA_TEXT)?.let { question.setText(it) }
    }

    override fun onDestroy() {
        player?.release()
        player = null
        super.onDestroy()
    }

    private fun layout(): View {
        val column = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(20), dp(24), dp(20), dp(32))
        }
        column.addView(label(24f, bold = true).apply { text = "Ask Jarvis" })
        column.addView(label(14f).apply {
            text = "About anything you said or heard: \"What did Ravi say about the lab timetable?\", " +
                "\"What did I promise yesterday?\", \"Kal kya decide hua?\""
        })
        question = EditText(this).apply {
            hint = "Your question"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE or
                InputType.TYPE_TEXT_FLAG_CAP_SENTENCES
            minLines = 2
        }
        column.addView(question)
        askButton = button("Ask") { ask() }
        column.addView(row(askButton, button("🎤 Speak") { speak() }, button("Remember this") { remember() }))
        answer = label(17f)
        column.addView(answer)
        moments = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        column.addView(moments)

        column.addView(label(19f, bold = true).apply {
            text = "Privacy"
            setPadding(0, dp(28), 0, dp(4))
        })
        column.addView(label(14f).apply {
            text = "Said something that shouldn't be kept? This deletes everything from the last 10 minutes on " +
                "the Pi: audio, transcripts and notes, including audio still waiting to be transcribed. " +
                "(On Telegram: /forget N for any number of minutes.)"
        })
        column.addView(button("Forget the last 10 minutes") { confirmForget() })
        return ScrollView(this).apply { addView(column) }
    }

    private fun ask() {
        val q = question.text.toString().trim()
        if (q.isEmpty()) return toast("Type or speak a question first.")
        askButton.isEnabled = false
        answer.text = "Thinking… (a minute at most)"
        moments.removeAllViews()
        thread {
            val reply = PiApi.postJson(settings, "/ask", JSONObject().put("question", q), timeoutMs = 240_000)
            runOnUiThread {
                askButton.isEnabled = true
                if (!reply.ok) {
                    answer.text = reply.error ?: "Something went wrong."
                    return@runOnUiThread
                }
                val json = reply.json!!
                answer.text = json.optString("answer")
                val cites = json.optJSONArray("citations")
                for (i in 0 until (cites?.length() ?: 0)) addMoment(cites!!.getJSONObject(i))
            }
        }
    }

    private fun addMoment(c: JSONObject) {
        val who = when {
            c.optString("source") != "audio" -> "note"
            c.optString("speaker") == "me" -> "you"
            else -> "someone else"
        }
        val playable = c.optBoolean("has_audio")
        val view = label(15f).apply {
            text = "${if (playable) "▶ " else ""}${c.optString("time")} · $who\n“${c.optString("text")}”"
            setPadding(dp(8), dp(10), dp(8), dp(10))
            if (playable) setOnClickListener { play(c.optInt("id")) }
        }
        moments.addView(view)
    }

    private fun play(id: Int) {
        player?.release()
        player = MediaPlayer().apply {
            setAudioAttributes(AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
            try {
                setDataSource(this@AskActivity, Uri.parse(PiApi.clipUrl(settings, id)), PiApi.headers(settings))
                setOnPreparedListener { it.start() }
                setOnErrorListener { _, _, _ ->
                    toast("Couldn't play that moment (its audio may have been deleted after 3 days).")
                    true
                }
                prepareAsync()
            } catch (e: Exception) {
                toast("Couldn't play that moment.")
            }
        }
    }

    private fun speak() {
        val intent = Intent(RecognizerIntent.ACTION_RECOGNIZE_SPEECH)
            .putExtra(RecognizerIntent.EXTRA_LANGUAGE_MODEL, RecognizerIntent.LANGUAGE_MODEL_FREE_FORM)
            .putExtra(RecognizerIntent.EXTRA_LANGUAGE, "en-IN")
            .putExtra(RecognizerIntent.EXTRA_PROMPT, "Ask Jarvis")
        try {
            startActivityForResult(intent, SPEECH)
        } catch (e: Exception) {
            toast("No speech recogniser on this phone; type the question instead.")
        }
    }

    @Deprecated("Activity result API needs a library; this stays dependency-free.")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != SPEECH || resultCode != RESULT_OK) return
        val heard = data?.getStringArrayListExtra(RecognizerIntent.EXTRA_RESULTS)?.firstOrNull() ?: return
        question.setText(heard)
        ask()
    }

    private fun remember() {
        val note = question.text.toString().trim()
        if (note.isEmpty()) return toast("Type what to remember in the box first.")
        thread {
            val reply = PiApi.postJson(settings, "/memo", JSONObject().put("text", note))
            runOnUiThread {
                if (reply.ok) {
                    toast("Saved to memory.")
                    question.setText("")
                } else {
                    toast(reply.error ?: "Couldn't save it.")
                }
            }
        }
    }

    private fun confirmForget() {
        AlertDialog.Builder(this)
            .setTitle("Forget the last 10 minutes?")
            .setMessage("Audio and transcripts from the last 10 minutes are deleted from the Pi. This can't be undone.")
            .setPositiveButton("Delete") { _, _ -> forget(10) }
            .setNegativeButton("Cancel", null)
            .show()
    }

    private fun forget(minutes: Int) {
        thread {
            // Chunks still on the phone from that time are deleted too, so they are never uploaded.
            val cutoff = System.currentTimeMillis() - minutes * 60_000L
            var local = 0
            for (f in Chunks.ready(this)) {
                val start = f.nameWithoutExtension.substringBefore('_').toLongOrNull() ?: continue
                val length = f.nameWithoutExtension.substringAfter('_').toLongOrNull() ?: 0L
                if (start + length >= cutoff && f.delete()) local++
            }
            val reply = PiApi.postJson(settings, "/forget", JSONObject().put("minutes", minutes))
            runOnUiThread {
                if (reply.ok) {
                    val j = reply.json!!
                    toast("Deleted ${j.optInt("lines_deleted")} lines and ${j.optInt("audio_deleted") + local} audio files.")
                } else {
                    toast("Deleted $local chunks on the phone. The Pi: ${reply.error}")
                }
            }
        }
    }

    private fun label(size: Float, bold: Boolean = false) = TextView(this).apply {
        textSize = size
        if (bold) setTypeface(typeface, Typeface.BOLD)
        setPadding(0, dp(6), 0, dp(6))
        setTextIsSelectable(false)
    }

    private fun button(text: String, onClick: () -> Unit) = Button(this).apply {
        this.text = text
        setOnClickListener { onClick() }
    }

    private fun row(vararg views: View) = LinearLayout(this).apply {
        orientation = LinearLayout.HORIZONTAL
        views.forEach { addView(it, LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f)) }
    }

    private fun dp(value: Int) = (value * resources.displayMetrics.density).toInt()

    private fun toast(text: String) = Toast.makeText(this, text, Toast.LENGTH_LONG).show()

    companion object {
        private const val SPEECH = 7
    }
}
