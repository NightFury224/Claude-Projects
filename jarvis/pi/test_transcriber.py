"""End-to-end test of the transcriber on real speech. Needs faster-whisper, sherpa-onnx, ffmpeg,
the Whisper `small` model and the speaker model. Run with the test audio folder:
    JARVIS_TEST_AUDIO=dir JARVIS_SPEAKER_MODEL=path python3 test_transcriber.py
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
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        home = Path(cls.dir.name)
        (home / "models").mkdir()
        shutil.copy(MODEL, home / "models" / MODEL.name)
        apex = Path(os.environ.get("JARVIS_APEX_MODEL", ""))
        if (apex / "model.bin").exists():      # the real Hindi engine; without it, small stands in
            (home / "models" / "apex-ct2-int8").symlink_to(apex)
        import common
        cfg = common.config()
        cfg["speaker_model"] = f"models/{MODEL.name}"
        cfg["threads"] = 4
        from transcriber import Transcriber
        cls.t = Transcriber(cfg, home=home)
        cls.home = home

    @classmethod
    def tearDownClass(cls):
        cls.t.mem.close()
        cls.dir.cleanup()

    def test_full_flow(self):
        t, home = self.t, self.home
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
