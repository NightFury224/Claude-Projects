"""Tests for the desk voice. The intent and wording tests always run; the end-to-end test (synthetic speech
through the real wake word, voice detection and Whisper) needs the desk models and piper-tts:
    JARVIS_HOME=dir-with-models/desk python3 test_desk.py"""
import io
import os
import time
import unittest
import wave

import numpy as np

import desk

HAVE_MODELS = (desk.MODELS / desk.KWS_DIR).exists() and (desk.MODELS / desk.DEFAULTS["voice_en"]).exists()


class IntentTest(unittest.TestCase):
    def test_intents(self):
        self.assertEqual(desk.intent("Set a timer for 10 minutes."), ("timer", 600))
        self.assertEqual(desk.intent("das minute ka timer laga do"), ("timer", 600))
        self.assertEqual(desk.intent("timer for 30 seconds"), ("timer", 30))
        self.assertEqual(desk.intent("What's the time?"), ("time", None))
        self.assertEqual(desk.intent("kitne baje hai"), ("time", None))
        self.assertEqual(desk.intent("Remember that the DAQ key is in drawer 3."), ("remember", "the DAQ key is in drawer 3"))
        self.assertIsNone(desk.intent("What did Ravi say about the two minute test?"))

    def test_spoken(self):
        self.assertEqual(desk.spoken("**You** agreed on Thursday [#12] [F3]. Then paid ₹120 [X]. Three. Four. Five."),
                         "You agreed on Thursday. Then paid ₹120. Three. Four.")
        self.assertEqual(desk.spoken("आपकी मीटिंग चार बजे है। [#4] दूसरा।"), "आपकी मीटिंग चार बजे है। दूसरा।")


@unittest.skipUnless(HAVE_MODELS, "needs the desk models (JARVIS_HOME with models/desk)")
class EndToEndTest(unittest.TestCase):
    def test_wake_word_then_question(self):
        try:
            from piper_tts import PiperVoice
        except ImportError:
            from piper import PiperVoice
        v = PiperVoice.load(str(desk.MODELS / desk.DEFAULTS["voice_en"]))

        def say(text):
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                v.synthesize_wav(text, w)
            buf.seek(0)
            with wave.open(buf) as w:
                x = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
                return desk.resample(x, w.getframerate())
        gap = lambda s: np.zeros(int(desk.SR * s), np.float32)
        audio = np.concatenate([gap(1), say("Hey Jarvis."), gap(0.6), say("Set a timer for two minutes."), gap(2),
                                say("Some other talk in the room."), gap(1), say("OK Jarvis."), gap(0.5),
                                say("What did I decide about the trolley test?"), gap(2.5)])
        spoken, asked = [], []
        d = desk.Desk(speak=spoken.append, answer=lambda q: asked.append(q) or "Thursday at 4 [#12].", chime=lambda: None)
        d.cfg["threads"] = 4
        d.load()
        n = d.listen(audio[i:i + 1600] for i in range(0, len(audio), 1600))
        for t in d.timers:
            t.cancel()
        self.assertEqual(n, 2)
        self.assertEqual(spoken[0], "Timer set for 2 minutes.")
        self.assertIn("trolley test", asked[0].lower())


if __name__ == "__main__":
    unittest.main(verbosity=1)
