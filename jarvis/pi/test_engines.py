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


class FieldFixesTest(EnginesTest):
    """Fixes from the first real recordings on the Pi (2 Jan 2027)."""

    def test_whisper_never_guesses_at_higher_temperatures(self):
        self.assertEqual(transcriber.FIXED["temperature"], 0.0)

    def test_hallucination_filter(self):
        seg = lambda lp=-0.3, ns=0.05: type("S", (), {"avg_logprob": lp, "no_speech_prob": ns})
        H = transcriber.hallucinated
        self.assertTrue(H("Thank you.", seg(ns=0.3)))                      # subtitle stock phrase over noise
        self.assertFalse(H("Thank you.", seg()))                           # said clearly: kept
        self.assertTrue(H("Thank you.", seg(), strict=True))               # Whisper unsure of the language: dropped
        self.assertTrue(H("so so so so and then", seg()))                  # a word repeated
        self.assertTrue(H("yes yes no yes yes", seg()))                    # one word is most of the line
        self.assertTrue(H("We will now discuss the quarterly figures", seg(lp=-1.5)))
        self.assertFalse(H("We will now discuss the quarterly figures", seg(lp=-1.2)))   # quiet, but real
        self.assertTrue(H("We will now discuss the quarterly figures", seg(lp=-0.8), strict=True))
        self.assertFalse(H("We will now discuss the quarterly figures", seg(lp=-0.8)))

    def test_unsure_language_makes_english_strict(self):
        audio = np.zeros(30 * SR, np.float32)
        eng = self.engines([{"en": 0.3, "hi": 0.1, "ja": 0.6}])            # mostly not our languages: media, noise
        calls = []
        eng._run = lambda key, a, group, strict=False: calls.append((key, strict)) or []
        eng.transcribe_lines(audio, [(0, 10)])
        self.assertEqual(calls, [("en", True)])
        eng = self.engines([{"en": 0.9}])
        eng._run = lambda key, a, group, strict=False: calls.append((key, strict)) or []
        eng.transcribe_lines(audio, [(0, 10)])
        self.assertEqual(calls[-1], ("en", False))

    def test_marathi_wins_when_whisper_leans_to_hindi(self):
        audio = np.zeros(10 * SR, np.float32)
        # Ved's Marathi test sentences on the Pi: Hindi ahead, Marathi close behind.
        self.assertEqual(self.engines([{"hi": 0.45, "mr": 0.35, "en": 0.1}]).detect(audio, [(0, 5)])[0], "mr")
        self.assertEqual(self.engines([{"hi": 0.50, "mr": 0.15, "en": 0.03}]).detect(audio, [(0, 5)])[0], "mr")
        # Hindi: on FLEURS Marathi never reached 0.1 of Hindi's probability.
        self.assertEqual(self.engines([{"hi": 0.85, "mr": 0.08, "en": 0.05}]).detect(audio, [(0, 5)])[0], "hi")
        self.assertEqual(self.engines([{"hi": 1.0}]).detect(audio, [(0, 5)])[0], "hi")
        # English against Hindi and Marathi together.
        self.assertEqual(self.engines([{"en": 0.45, "hi": 0.3, "mr": 0.25}]).detect(audio, [(0, 5)])[0], "mr")
        self.assertEqual(self.engines([{"en": 0.6, "hi": 0.3, "mr": 0.05}]).detect(audio, [(0, 5)])[0], "en")

    def test_long_devanagari_lines_are_not_loops(self):
        # 55 different words in Devanagari: a real line (UTF-8 bytes made this look like a loop before)
        words = ["\u0915\u0932", "\u0938\u0941\u092c\u0939", "\u092e\u0941\u091d\u0947", "\u092c\u0948\u0902\u0915",
                 "\u091c\u093e\u0928\u093e", "\u0939\u0948", "\u0909\u0938\u0915\u0947", "\u092c\u093e\u0926",
                 "\u092e\u0948\u0902", "\u0932\u0948\u092c", "\u092e\u0947\u0902", "\u092a\u094d\u0930\u094b\u092b\u0947\u0938\u0930",
                 "\u0938\u0947", "\u092e\u093f\u0932\u0942\u0901\u0917\u093e", "\u0906\u091c", "\u0938\u0902\u0927\u094d\u092f\u093e\u0915\u093e\u0933\u0940",
                 "\u0918\u0930\u0940", "\u0932\u0935\u0915\u0930", "\u092f\u0947\u0923\u093e\u0930", "\u0915\u093e\u0930\u0923"]
        line = " ".join(words[(i * 7) % len(words)] + ("\u093e" if i % 3 else "") for i in range(55))
        self.assertLess(transcriber.compression_ratio(line), 2.4)
        self.assertFalse(transcriber.hallucinated(line, None))
        self.assertTrue(transcriber.hallucinated(" ".join(words[:4]) * 8, None))      # a real loop still goes

    def test_related_languages_keep_unclear_indic_speech_off_english(self):
        audio = np.zeros(10 * SR, np.float32)
        # pocket Marathi: Whisper says "Javanese" (unclear), English tops our three, but Nepali/Bengali say Indic
        self.assertEqual(self.engines([{"jw": 0.6, "en": 0.08, "hi": 0.05, "mr": 0.04, "ne": 0.1, "bn": 0.05}])
                         .detect(audio, [(0, 5)])[0], "mr")
        # English stays English
        self.assertEqual(self.engines([{"en": 0.5, "hi": 0.2, "ur": 0.2, "mr": 0.02}]).detect(audio, [(0, 5)])[0], "en")
        # Urdu is spoken Hindi: it keeps Hindi from the Marathi bias
        self.assertEqual(self.engines([{"hi": 0.3, "ur": 0.4, "mr": 0.1}]).detect(audio, [(0, 5)])[0], "hi")
        eng = self.engines([{"jw": 0.6, "en": 0.3}])
        eng.detect(audio, [(0, 5)])
        self.assertEqual(eng.last_top, "jw 0.60, en 0.30")

    def test_detector_takes_speech_either_pass_finds(self):
        from voice import detector_input, merge_regions
        self.assertEqual(merge_regions([(5.0, 7.0), (0.0, 2.0), (1.5, 3.0), (3.2, 4.0), (9.0, 9.5)]),
                         [(0.0, 4.0), (5.0, 7.0), (9.0, 9.5)])
        x = (0.01 * np.sin(2 * np.pi * 300 * np.arange(SR) / SR)).astype(np.float32)
        self.assertIs(detector_input(x), x)                                  # the recording as it is
        self.assertGreater(float(np.max(np.abs(detector_input(x, level=True)))), 0.05)

    def test_stray_leading_marks_are_dropped(self):
        self.assertEqual(transcriber.clean_indic("\u0901 \u092f\u093e\u0930"), "\u092f\u093e\u0930")
        self.assertEqual(transcriber.clean_indic("\u092e\u0940 \u0918\u0930\u0940"), "\u092e\u0940 \u0918\u0930\u0940")

    def test_quiet_sentence_next_to_a_loud_one_is_lifted(self):
        from voice import agc
        t = np.arange(4 * SR) / SR
        loud = 0.5 * np.sin(2 * np.pi * 200 * t[:2 * SR])
        quiet = 0.005 * np.sin(2 * np.pi * 200 * t[:2 * SR])
        out = agc(np.concatenate([loud, quiet]).astype(np.float32))
        lifted = np.sqrt(np.mean(out[int(2.75 * SR):] ** 2)) / np.sqrt(np.mean(quiet ** 2))
        self.assertGreater(lifted, 8)                                         # ~20 dB up, though the chunk peaks high
        self.assertLessEqual(float(np.max(np.abs(out))), 0.991)
        self.assertAlmostEqual(float(np.max(np.abs(out[:2 * SR]))), 0.5, places=3)   # the loud sentence is untouched

    def test_turns_keep_speakers_apart(self):
        from voice import split_by_speaker
        regions = [(0.0, 10.0)]
        scored = [(0.0, 2.0, 0.1), (2.0, 4.0, 0.1), (4.0, 6.0, 0.8), (6.0, 8.0, 0.1), (8.0, 10.0, 0.1)]
        split = split_by_speaker(regions, scored, 0.4)
        self.assertEqual(split, [(0.0, 4.0, "other"), (4.0, 6.0, "me"), (6.0, 10.0, "other")])
        self.assertEqual(transcriber.turns(None, split, limit=20), [(0.0, 4.0), (4.0, 6.0), (6.0, 10.0)])
        self.assertEqual(transcriber.turns(None, [(0.0, 4.0), (4.1, 6.0)], limit=20), [(0.0, 6.0)])  # no labels: merged
        self.assertEqual(transcriber.pieces(split, 28), [split])

    def test_idle_models_are_let_go(self):
        eng = self.engines([{"mr": 0.9}])
        eng.transcribe_lines(np.zeros(10 * SR, np.float32), [(0, 5)])
        mr = next(m for m in eng.models if m.endswith("mr.int8.onnx"))
        eng.models["small"], eng.used["small"] = object(), 0               # idle for ages, but it picks languages
        eng.used[mr] -= 3600
        self.assertEqual([Path(m).name for m in eng.release_idle(900)], ["indicconformer-mr.int8.onnx"])
        self.assertNotIn(mr, eng.models)
        self.assertIn("small", eng.models)                                  # the language picker stays

    def test_quiet_audio_is_levelled_for_the_detector(self):
        from voice import levelled, loudness
        quiet = (0.01 * np.sin(np.arange(SR) / 5)).astype(np.float32)
        self.assertAlmostEqual(float(np.max(np.abs(levelled(quiet)))), 0.08, places=2)   # capped at 8x (18 dB)
        loud = (0.9 * np.sin(np.arange(SR) / 5)).astype(np.float32)
        self.assertIs(levelled(loud), loud)
        self.assertAlmostEqual(loudness(loud)[0], -0.9, places=0)

    def test_relabel_after_enrolment(self):
        import memory
        mem = memory.Memory(self.home / "memory.db", me_min_ms=0)
        mem.add_segments("1798900000000_30000", [
            {"start_ms": 1798900000000, "end_ms": 1798900004000, "speaker": "?", "text": "a"},
            {"start_ms": 1798900010000, "end_ms": 1798900014000, "speaker": "?", "text": "b"}])
        audio_file = self.home / "c.aac"
        audio_file.write_bytes(b"x")
        mem.record_chunk("1798900000000_30000", 1798900000000, 30000, "kept", 8000, 0, "hi", audio_file, None, None)
        mem.close()
        t = transcriber.Transcriber(self.cfg, self.home)
        t.voice = type("V", (), {"me": 1, "label_windows": lambda self, a, r: [(0, 4, 0.8), (10, 14, 0.1)]})()
        saved = transcriber.decode, transcriber.speech_regions
        transcriber.decode = lambda p: np.zeros(30 * SR, np.float32)
        transcriber.speech_regions = lambda a, **k: [(0, 4), (10, 14)]
        try:
            self.assertEqual(t.relabel(), 2)
        finally:
            transcriber.decode, transcriber.speech_regions = saved
        self.assertEqual([r[0] for r in t.mem.db.execute("SELECT speaker FROM segments ORDER BY id")], ["me", "other"])
        self.assertEqual(t.mem.db.execute("SELECT me_ms FROM chunks").fetchone()[0], 4000)
        # a better voice print: every kept line is marked again, not only "?" ones
        t.voice = type("V", (), {"me": 1, "label_windows": lambda self, a, r: [(0, 4, 0.8), (10, 14, 0.7)]})()
        transcriber.decode = lambda p: np.zeros(30 * SR, np.float32)
        transcriber.speech_regions = lambda a, **k: [(0, 4), (10, 14)]
        try:
            self.assertEqual(t.relabel(), 0)
            self.assertEqual(t.relabel(every_line=True), 1)
        finally:
            transcriber.decode, transcriber.speech_regions = saved
        self.assertEqual([r[0] for r in t.mem.db.execute("SELECT speaker FROM segments ORDER BY id")], ["me", "me"])
        t.mem.close()

    def test_short_lines_need_more_words_when_the_language_is_unsure(self):
        audio = np.zeros(10 * SR, np.float32)
        eng = self.engines([{"jw": 0.7, "mr": 0.2, "en": 0.05}])
        eng.models.clear()
        engine = type("I", (), {"transcribe": lambda self, a, r: [(0, 2, "\u091c\u0939\u0930 \u0915\u093f"),
                                                                   (3, 9, "\u092e\u0940 \u0906\u091c \u0918\u0930\u0940 \u0932\u0935\u0915\u0930 \u092f\u0947\u0923\u093e\u0930")]})()
        mr = eng.resolve(self.cfg["engines"]["mr"]["model"])
        eng.models[mr] = engine
        self.assertEqual(len(eng.transcribe_lines(audio, [(0, 9)])), 1)               # Whisper unsure: 2 words go
        eng = self.engines([{"mr": 0.9}])
        eng.models[eng.resolve(self.cfg["engines"]["mr"]["model"])] = engine
        self.assertEqual(len(eng.transcribe_lines(audio, [(0, 9)])), 2)               # sure: both kept


class LabelsAndLinesTest(EnginesTest):
    """Third run on the Pi (2 Jan 2027): the owner's lines marked "other"; old lines kept their mistakes."""

    def test_a_near_miss_next_to_you_is_you(self):
        from voice import marks, speaker_for
        scored = [(179.9, 181.9, 0.52), (181.9, 183.9, 0.38), (183.9, 185.9, -0.01)]     # the Pi's quiet sentence 1
        self.assertEqual([m[2] for m in marks(scored, 0.4)], ["me", "me", "other"])
        self.assertEqual(speaker_for(179.9, 184.9, scored, 0.4), "me")
        self.assertEqual([m[2] for m in marks([(0, 2, 0.38), (2, 4, 0.1)], 0.4)], ["other", "other"])  # alone: no
        self.assertEqual([m[2] for m in marks([(0, 2, 0.6), (2, 4, 0.30)], 0.4)], ["me", "other"])     # too far under
        self.assertEqual([m[2] for m in marks([(0, 2, 0.6), (5, 7, 0.38)], 0.4)], ["me", "other"])     # not touching

    def test_one_low_window_inside_your_sentence_is_you(self):
        from voice import marks, speaker_for, split_by_speaker
        scored = [(252.4, 254.4, 0.42), (254.4, 256.4, 0.08), (256.4, 258.4, 0.49), (258.4, 260.0, 0.02)]  # the Pi's
        self.assertEqual([m[2] for m in marks(scored, 0.4)], ["me", "me", "me", "other"])
        self.assertEqual(split_by_speaker([(252.4, 260.0)], scored, 0.4), [(252.4, 258.4, "me"), (258.4, 260.0, "other")])
        # a reply of yours inside someone else's talk stays yours; a long stretch of someone else stays theirs
        self.assertEqual([m[2] for m in marks([(0, 2, 0.1), (2, 4, 0.6), (4, 6, 0.1)], 0.4)], ["other", "me", "other"])
        long_other = [(0, 2, 0.7), (2, 4, 0.1), (4, 6, 0.1), (6, 8, 0.7)]
        self.assertEqual([m[2] for m in marks(long_other, 0.4)], ["me", "other", "other", "me"])
        # a short word between windows takes the nearest window's label; far from any, "?"
        self.assertEqual(speaker_for(258.5, 258.8, [(252.4, 254.4, 0.6), (255.0, 258.0, 0.6)], 0.4), "me")
        self.assertEqual(speaker_for(300.0, 300.5, scored, 0.4), "?")

    def test_english_lines_cut_at_long_gaps_and_speaker_changes(self):
        W = lambda s, e, w: type("W", (), {"start": s, "end": e, "word": w})
        seg = type("S", (), {"start": 0.0, "end": 20.0, "text": " a b c d", "words": [
            W(0.0, 1.0, " a"), W(1.1, 2.0, " b"), W(9.6, 10.5, " c"), W(10.6, 11.5, " d")]})
        self.assertEqual(transcriber.split_line(seg, 132.0, [(132.0, 152.0)]),
                         [(132.0, 134.0, "a b"), (141.6, 143.5, "c d")])              # 7.6 s silence: two lines
        seg = type("S", (), {"start": 0.0, "end": 4.0, "text": " a b c", "words": [
            W(0.0, 1.0, " a"), W(1.1, 2.0, " b"), W(2.1, 3.0, " c")]})
        self.assertEqual(transcriber.split_line(seg, 0.0, [(0.0, 2.0, "other"), (2.0, 4.0, "me")]),
                         [(0.0, 2.0, "a b"), (2.1, 3.0, "c")])                       # the voice changes
        plain = type("S", (), {"start": 1.0, "end": 2.0, "text": " x "})
        self.assertEqual(transcriber.split_line(plain, 10.0, [(10, 12)]), [(11.0, 12.0, "x")])

    def test_running_service_picks_up_a_new_voice_print(self):
        t = transcriber.Transcriber(self.cfg, self.home)
        loaded = []
        t.voice = type("V", (), {"me": None, "load": lambda self, p: loaded.append(p)})()
        np.save(t.voiceprint_path, np.ones(4))
        t._reload_voiceprint()
        self.assertEqual(loaded, [])                       # the print it started with
        import os
        os.utime(t.voiceprint_path, (1, 1))
        t._reload_voiceprint()
        self.assertEqual(loaded, [t.voiceprint_path])
        t.mem.close()

    def test_retranscribe_replaces_a_chunks_lines_and_keeps_its_conversation(self):
        import memory
        mem = memory.Memory(self.home / "memory.db", me_min_ms=0)
        from common import local
        audio_file = self.home / "audio" / local(1798900000000, self.cfg).strftime("%Y-%m-%d") / "1798900000000_30000.aac"
        audio_file.parent.mkdir(parents=True)
        audio_file.write_bytes(b"x")
        mem.record_chunk("1798900000000_30000", 1798900000000, 30000, "kept", 8000, 0, "hi", audio_file, None, None)
        mem.add_segments("1798900000000_30000", [{"start_ms": 1798900001000, "end_ms": 1798900003000, "speaker": "?",
                                                  "text": "old"}])
        conv = mem.db.execute("SELECT id FROM conversations").fetchone()[0]
        mem.db.execute("UPDATE conversations SET summarized_ms=1")
        mem.db.commit()
        mem.close()
        t = transcriber.Transcriber(self.cfg, self.home)
        t.voice = None
        saved = transcriber.decode, transcriber.speech_regions
        transcriber.decode = lambda p: np.zeros(30 * SR, np.float32)
        transcriber.speech_regions = lambda a, **k: [(1, 3), (5, 9)]
        t.engines.transcribe_lines = lambda a, r: [(1, 3, "new one", "hi"), (5, 9, "new two", "hi")]
        try:
            self.assertEqual(t.retranscribe(), (1, 1, 2))
        finally:
            transcriber.decode, transcriber.speech_regions = saved
        rows = t.mem.db.execute("SELECT conversation_id, text FROM segments ORDER BY start_ms").fetchall()
        self.assertEqual([r[1] for r in rows], ["new one", "new two"])
        self.assertEqual({r[0] for r in rows}, {conv})                                   # same conversation
        self.assertIsNone(t.mem.db.execute("SELECT summarized_ms FROM conversations").fetchone()[0])  # notes redone
        self.assertTrue(audio_file.exists())                                             # audio stays where it was
        self.assertEqual(t.mem.db.execute("SELECT audio_path FROM chunks").fetchone()[0], str(audio_file))
        t.mem.close()

    def test_forget_and_replace_mark_vectors_stale(self):
        import memory
        mem = memory.Memory(self.home / "memory.db", me_min_ms=0)
        mem.db.execute("CREATE TABLE IF NOT EXISTS vec_done(kind TEXT, item_id INTEGER, PRIMARY KEY(kind, item_id))")
        ids = mem.add_segments("c1", [{"start_ms": 1000, "end_ms": 2000, "speaker": "me", "text": "private"},
                                      {"start_ms": 900_000, "end_ms": 901_000, "speaker": "me", "text": "later"}])
        mem.db.executemany("INSERT INTO vec_done VALUES ('segments', ?)", [(i,) for i in ids])
        mem.db.commit()
        mem.forget(0, 5000)
        self.assertEqual([r[0] for r in mem.db.execute("SELECT item_id FROM vec_done")], [ids[1]])
        self.assertEqual([tuple(r) for r in mem.db.execute("SELECT kind, item_id FROM vec_stale")], [("segments", ids[0])])
        mem.drop_chunk_lines("c1")
        self.assertEqual(mem.db.execute("SELECT COUNT(*) FROM vec_done").fetchone()[0], 0)
        mem.close()


if __name__ == "__main__":
    unittest.main(verbosity=1)
