"""Routing tests for the speech engines: each piece of speech goes to the engine for its language
(English, Hindi, Marathi), with fallbacks while models are missing. No models needed: they're stand-ins.
Run: python3 test_engines.py"""
import tempfile
import unittest
from pathlib import Path

import numpy as np

import transcriber
from common import DEFAULTS

SR = 16000


class FakeWhisper:
    """detect_language answers from a script of languages per call; transcribe says which model ran."""
    def __init__(self, name, script):
        self.name, self.script = name, script

    def detect_language(self, audio):
        probs = self.script.pop(0)
        return max(probs, key=probs.get), max(probs.values()), sorted(probs.items(), key=lambda kv: -kv[1])

    def transcribe(self, audio, **opts):
        seg = type("Seg", (), {"start": 0.0, "end": len(audio) / SR, "text": f"[{Path(self.name).name}]",
                               "no_speech_prob": 0.0, "avg_logprob": -0.1})
        return [seg], None


class FakeIndic:
    made = []

    def __init__(self, model, tokens, threads):
        FakeIndic.made.append((Path(model).name, Path(tokens).name))
        self.name = Path(model).name

    def transcribe(self, audio, regions, **_):
        return [(s, e, f"[{self.name}]") for s, e in regions]


class EnginesTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)
        self.cfg = {**DEFAULTS, "engines": dict(DEFAULTS["engines"]), "threads": 2}
        transcriber.IndicEngine = FakeIndic
        FakeIndic.made = []

    def tearDown(self):
        self.dir.cleanup()

    def engines(self, script, models=("hi", "mr")):
        folder = self.home / "models" / "indicconformer"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "indicconformer-tokens.txt").write_text("x 0\n")
        for lang in models:
            (folder / f"indicconformer-{lang}.int8.onnx").write_bytes(b"onnx")
        eng = transcriber.Engines(self.cfg, home=self.home)
        whispers = {}

        def model(name):
            return whispers.setdefault(name, FakeWhisper(name, script))
        eng._model = model
        return eng

    def test_pieces_follow_the_conversation(self):
        regions = [(0, 10), (11, 20), (21, 29), (31, 40), (70, 75)]
        self.assertEqual(transcriber.pieces(regions, 28), [[(0, 10), (11, 20)], [(21, 29), (31, 40)], [(70, 75)]])

    def test_each_piece_goes_to_its_language(self):
        audio = np.zeros(90 * SR, np.float32)
        eng = self.engines([{"mr": 0.5, "hi": 0.3, "si": 0.9},          # Sinhala isn't ours: Marathi wins
                            {"hi": 0.6, "en": 0.3, "ur": 0.1},
                            {"en": 0.8, "hi": 0.1}])
        lines = eng.transcribe_lines(audio, [(0, 20), (30, 50), (60, 80)])
        self.assertEqual([(t, lang) for _, _, t, lang in lines],
                         [("[indicconformer-mr.int8.onnx]", "mr"), ("[indicconformer-hi.int8.onnx]", "hi"),
                          ("[small]", "en")])
        self.assertEqual(lines[2][:2], (60.0, 80.0))                     # English times back on the chunk clock
        self.assertEqual(FakeIndic.made, [("indicconformer-mr.int8.onnx", "indicconformer-tokens.txt"),
                                          ("indicconformer-hi.int8.onnx", "indicconformer-tokens.txt")])

    def test_languages_by_share_of_speech(self):
        audio = np.zeros(90 * SR, np.float32)
        eng = self.engines([{"mr": 0.9}, {"en": 0.9}])
        lang, lines = eng.transcribe(audio, [(0, 25), (40, 50)])
        self.assertEqual((lang, len(lines)), ("mr+en", 2))
        self.assertEqual(len(lines[0]), 3)                               # callers still get (start, end, text)

    def test_fallbacks_while_models_are_missing(self):
        audio = np.zeros(30 * SR, np.float32)
        eng = self.engines([{"mr": 0.9}], models=("hi",))                # Marathi file not installed
        self.assertEqual(eng.transcribe_lines(audio, [(0, 10)])[0][2], "[small]")
        (self.home / "models" / "apex-ct2-int8").mkdir(parents=True)
        eng = self.engines([{"mr": 0.9}], models=("hi",))
        self.assertEqual(eng.transcribe_lines(audio, [(0, 10)])[0][2], "[apex-ct2-int8]")

    def test_old_apex_setting_still_works(self):
        (self.home / "models" / "apex-ct2-int8").mkdir(parents=True)
        self.cfg["engines"] = {"en": {"model": "small"},
                               "hi": {"model": "models/apex-ct2-int8", "language": "en", "per_turn": True}}
        eng = self.engines([{"mr": 0.7, "hi": 0.2}])                    # no "mr" engine: Marathi isn't a choice
        lines = eng.transcribe_lines(np.zeros(30 * SR, np.float32), [(0, 5), (6, 12)])
        self.assertEqual({(t, lang) for _, _, t, lang in lines}, {("[apex-ct2-int8]", "hi")})


if __name__ == "__main__":
    unittest.main(verbosity=1)
