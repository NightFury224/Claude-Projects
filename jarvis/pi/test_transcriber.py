"""End-to-end test of the transcriber on real speech. Needs faster-whisper, sherpa-onnx, ffmpeg,
the Whisper `small` model and the speaker model. Run with the test audio folder:
    JARVIS_TEST_AUDIO=dir JARVIS_SPEAKER_MODEL=path [JARVIS_INDIC_MODELS=dir] python3 test_transcriber.py
The folder holds lecture_en.wav (one speaker, English) and hindi.wav (another speaker, Hindi)."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

AUDIO = Path(os.environ.get("JARVIS_TEST_AUDIO", ""))
MODEL = Path(os.environ.get("JARVIS_SPEAKER_MODEL", ""))
import time
T0 = (int(time.time() * 1000) - 3 * 3_600_000) // 1000 * 1000  # recent: audio isn't expired
MIN = 60_000


def cut(src, start_s, length_s, dest):
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-ss", str(start_s), "-t", str(length_s),
                    "-i", str(src), "-ac", "1", "-ar", "16000",
                    "-c:a", "libopus" if str(dest).endswith(".ogg") else "aac", "-b:a", "32k", str(dest)],
                   check=True)


@unittest.skipUnless((AUDIO / "lecture_en.wav").exists() and MODEL.exists(), "needs test audio and model")
class TranscriberTest(unittest.TestCase):
    def make(self, **settings):
        self.dir = tempfile.TemporaryDirectory()
        home = Path(self.dir.name)
        (home / "models").mkdir()
        shutil.copy(MODEL, home / "models" / MODEL.name)
        apex = Path(os.environ.get("JARVIS_APEX_MODEL", ""))
        if (apex / "model.bin").exists():      # the earlier Hindi engine, the fallback for IndicConformer
            (home / "models" / "apex-ct2-int8").symlink_to(apex)
        indic = Path(os.environ.get("JARVIS_INDIC_MODELS", ""))
        if (indic / "indicconformer-hi.int8.onnx").exists():   # the Hindi and Marathi engines
            (home / "models" / "indicconformer").symlink_to(indic)
        import common
        cfg = common.config()
        cfg.update(speaker_model=f"models/{MODEL.name}", threads=4, **settings)
        from transcriber import Transcriber
        self.t = Transcriber(cfg, home=home)
        return self.t, home

    def tearDown(self):
        self.t.mem.close()
        self.dir.cleanup()

    def test_keeps_everything_by_default(self):
        """The default since Jan 2027: everything heard is kept, even talk you only listen to."""
        t, home = self.make()
        lecture, hindi = AUDIO / "lecture_en.wav", AUDIO / "hindi.wav"
        # Transcribed straight away, before any voice print: lines are unlabelled ("?").
        cut(hindi, 0, 30, home / "inbox" / f"{T0}_30000.aac")
        self.assertTrue(t.step())
        # Enrol: "you" are the lecturer. Then a briefing by someone else, with you barely speaking,
        # and 20 minutes later a talk by you alone.
        cut(lecture, 60, 45, home / "enrol" / "me.aac")
        cut(hindi, 40, 30, home / "inbox" / f"{T0 + 20 * MIN}_30000.aac")
        cut(lecture, 0, 30, home / "inbox" / f"{T0 + 40 * MIN}_30000.aac")
        while t.step():
            pass
        t.mem.finalize(T0 + 90 * MIN)
        stats = t.mem.stats()
        self.assertEqual(stats["conversations"], 3, stats)          # nothing deleted
        self.assertEqual(stats["chunks_dropped"], 0, stats)
        self.assertEqual(list((home / "pending").iterdir()), [])     # nothing parked
        convs = sorted(t.mem.conversations(), key=lambda c: c["start_ms"])
        speakers = [{l["speaker"] for l in t.mem.conversation(c["id"])["lines"]} for c in convs]
        self.assertEqual(speakers[0], {"other"})                      # before enrolment, re-marked once it exists
        self.assertNotIn("me", speakers[1])                           # someone else talking
        self.assertIn("me", speakers[2])                              # you
        self.assertEqual(len(list((home / "audio").rglob("*.aac"))), 3)

    def test_keep_only_my_conversations_option(self):
        """keep_all_speech off: the earlier rule, kept as an option."""
        t, home = self.make(keep_all_speech=False, require_voiceprint=True)
        lecture, hindi = AUDIO / "lecture_en.wav", AUDIO / "hindi.wav"
        # Nothing happens before the voice print exists: audio waits.
        cut(lecture, 0, 40, home / "inbox" / f"{T0}_40000.aac")
        self.assertFalse(t.step())
        self.assertTrue((home / "inbox" / f"{T0}_40000.aac").exists())
        # Enrol from the app's folder: "you" are the lecturer.
        cut(lecture, 60, 45, home / "enrol" / "me.aac")
        t.step()
        self.assertTrue((home / "voiceprint.npy").exists())
        # Strangers talk, then you join straight after: their lead-in belongs to your conversation.
        cut(hindi, 0, 30, home / "inbox" / f"{T0 + 60 * MIN}_30000.aac")
        cut(lecture, 100, 30, home / "inbox" / f"{T0 + 60 * MIN + 31000}_30000.aac")
        # A chunk of strangers 20 minutes later, and a silent one after that.
        cut(hindi, 0, 40, home / "inbox" / f"{T0 + 20 * MIN}_40000.aac")
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
                        "-t", "30", "-c:a", "aac", str(home / "inbox" / f"{T0 + 40 * MIN}_30000.aac")], check=True)
        # A voice memo from Telegram.
        cut(lecture, 110, 15, home / "memos" / f"{T0 + 5 * MIN}_telegram.ogg")
        while t.step():
            pass
        t.mem.finalize(T0 + 90 * MIN)
        stats = t.mem.stats()
        self.assertEqual(stats["conversations"], 2, stats)          # only the ones you spoke in
        self.assertEqual(stats["chunks_silent"], 1, stats)
        self.assertEqual(stats["chunks_dropped"], 1, stats)         # the strangers alone: gone
        joined = t.mem.conversations()[0]                           # newest first
        langs = {l["lang"] for l in t.mem.conversation(joined["id"])["lines"]}
        self.assertEqual(langs, {"hi", "en"}, "the strangers' lead-in is part of your conversation")
        kept = t.mem.conversations()[1]
        lines = t.mem.conversation(kept["id"])["lines"]
        self.assertGreaterEqual(sum(1 for l in lines if l["speaker"] == "me") / len(lines), 0.8)
        self.assertTrue(t.mem.search("moist air"), "lecture words are searchable")
        self.assertFalse(any(l["lang"] == "hi" for l in t.mem.between(0, T0 + 50 * MIN)))
        self.assertEqual(len(list((home / "audio").rglob("*.aac"))), 3)   # strangers-only audio deleted
        self.assertEqual(list((home / "pending").iterdir()), [])
        notes = [r for r in t.mem.between(0, T0 + 99 * MIN) if r["source"].startswith("memo")]
        self.assertEqual(len(notes), 1)
        self.assertTrue((home / "memos" / "done" / f"{T0 + 5 * MIN}_telegram.json").exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
