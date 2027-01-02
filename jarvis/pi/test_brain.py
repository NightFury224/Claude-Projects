"""Tests for Brain 2. Search by meaning needs the e5 model: JARVIS_E5_MODEL=folder (skipped without it).
Run: python3 test_brain.py"""
import json
import os
import tempfile
import unittest
from pathlib import Path

import brain
import common
from memory import Memory

E5 = Path(os.environ.get("JARVIS_E5_MODEL", ""))
MIN = 60_000


def lines(mem, t0, texts, speaker="me"):
    ids = mem.add_segments("c", [{"start_ms": t0 + i * 10_000, "end_ms": t0 + i * 10_000 + 5000, "speaker": speaker,
                                  "lang": "en", "text": t} for i, t in enumerate(texts)])
    mem.finalize(t0 + 60 * MIN)
    return ids


class BrainTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.mem = brain.ensure(Memory(Path(self.dir.name) / "memory.db", me_min_ms=0))
        self.t0 = common.now_ms() - 5 * 3_600_000

    def tearDown(self):
        self.mem.close()
        self.dir.cleanup()

    def test_entities_pages_and_graph(self):
        m = self.mem
        ids = lines(m, self.t0, ["Ravi and Priya will review the lab timetable"])
        cid = m.segment(ids[0])["conversation_id"]
        ravi = brain.upsert_entity(m, "person", "Ravi", aliases=["Ravi Kumar"], role="labmate")
        priya = brain.upsert_entity(m, "person", "Priya")
        lab = brain.upsert_entity(m, "place", "Thermal lab")
        for e in (ravi, priya, lab):
            brain.link(m, e, conversation_id=cid)
        fid = m.add_fact("Ravi", "Ravi books the thermal lab on Thursdays", valid_from_ms=self.t0)
        brain.link(m, ravi, fact_id=fid)
        m.add_fact("Lab", "Send Ravi the calibration data", kind="promise")
        self.assertEqual(brain.upsert_entity(m, "person", "ravi"), ravi)             # same person, any case
        self.assertEqual(brain.find_entity(m, "Ravi Kumar")["id"], ravi)             # by alias
        p = brain.page(m, "Ravi")
        self.assertEqual(p["role"], "labmate")
        self.assertEqual(len(p["conversations"]), 1)
        self.assertIn("Ravi books the thermal lab on Thursdays", [f["statement"] for f in p["facts"]])
        self.assertEqual([x["statement"] for x in p["promises"]], ["Send Ravi the calibration data"])
        self.assertEqual({r["name"] for r in p["related"]}, {"Priya", "Thermal lab"})
        self.assertEqual([e["name"] for e in brain.entities_in(m, "What did Ravi Kumar say?")], ["Ravi"])

    def test_vault_core_procedures(self):
        m = self.mem
        brain.vault_add(m, "Passport", "Z1234567", "expires 2031")
        self.assertEqual(brain.vault_list(m)[0]["value"], "Z1234567")
        brain.set_core(m, "work", "Joins Accenture AI & Data in July")
        self.assertEqual(brain.core_profile(m), {"work": "Joins Accenture AI & Data in July"})
        brain.add_procedure(m, "Reset the lab DAQ", "1. Power off 2. Hold reset 3. Reload config")
        self.assertEqual(len(brain.procedures(m, "how do I reset the DAQ")), 1)

    def test_words_only_search_still_works_and_stars_boost(self):
        m = self.mem
        ids = lines(m, self.t0, ["the exam schedule is out", "exam hall is B-204"])
        base = [r["id"] for r in brain.search(m, "exam")]
        self.assertEqual(set(base), set(ids))
        brain.star(m, [ids[1]])
        self.assertEqual(brain.search(m, "exam")[0]["id"], ids[1])

    def test_ideas_recur_and_brag(self):
        m = self.mem
        a = brain.add_idea(m, "An app that tracks lab equipment bookings", self.t0)
        b = brain.add_idea(m, "app that tracks lab equipment bookings for students", self.t0 + MIN)
        self.assertEqual(a, b)
        self.assertEqual(brain.ideas(m, recurring_only=True)[0]["mentions"], 2)
        brain.add_brag(m, "2027-01-02", "Shipped the Jarvis transcriber")
        self.assertEqual(len(brain.brag_entries(m, "2027-01-01")), 1)

    def test_quiet_kinds(self):
        m = self.mem
        for i in range(6):
            cid = brain.add_card(m, "2027-01-02", "weather", "Rain", "Carry an umbrella")
            brain.card_feedback(m, cid, -1)
        cid = brain.add_card(m, "2027-01-02", "promise", "Due today", "Send Ravi the data")
        brain.card_feedback(m, cid, 1)
        self.assertEqual(brain.quiet_kinds(m), {"weather"})

    @unittest.skipUnless((E5 / "model_quantized.onnx").exists(), "needs the e5 model")
    def test_search_by_meaning_across_scripts(self):
        import embed
        emb = embed.Embedder(E5)
        m = self.mem
        self.assertTrue(m.vec, "sqlite-vec loaded")
        ids = lines(m, self.t0, ["kal lab mein thermocouple calibrate kiya", "we bought vegetables at the market",
                                 "the cricket match was on TV"])
        self.assertEqual(brain.index_missing(m, emb), 3)
        self.assertEqual(brain.index_missing(m, emb), 0)                             # nothing left to do
        hits = brain.search(m, "what happened in the laboratory yesterday", emb=emb)
        self.assertEqual(hits[0]["id"], ids[0])                                      # no shared words at all
        self.assertEqual(brain.search(m, "what happened in the laboratory yesterday")[:1], [])  # words alone: none



class NightlyTest(unittest.TestCase):
    """Reflection, briefs, exam and voice-note routing, with a stand-in model."""
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        os.environ["JARVIS_HOME"] = self.dir.name
        import importlib
        import exam
        import reflect
        self.reflect, self.exam = reflect, exam
        exam.HOME = Path(self.dir.name)                     # questions file in the test folder
        self.cfg = common.config()
        self.mem = brain.ensure(Memory(Path(self.dir.name) / "memory.db", me_min_ms=0))
        from datetime import datetime, timedelta
        self.day = (datetime.now(common.tz(self.cfg)) - timedelta(days=1)).strftime("%Y-%m-%d")
        lo, _ = reflect.day_bounds(self.day, self.cfg)
        self.ids = lines(self.mem, lo + 10 * 3_600_000, ["Ravi, I'll send you the calibration data tomorrow",
                                                          "Sure, and book the thermal lab for Thursday"])
        cid = self.mem.segment(self.ids[0])["conversation_id"]
        self.mem.set_summary(cid, "Calibration data", "You promised Ravi the calibration data.")
        brain.link(self.mem, brain.upsert_entity(self.mem, "person", "Ravi"), conversation_id=cid)
        self.mem.add_fact("Ravi", "Send Ravi the calibration data", kind="promise", due_ms=common.now_ms() - 60_000)

    def tearDown(self):
        self.mem.close()
        self.dir.cleanup()

    def test_reflection_writes_pages_core_cards(self):
        seen = []
        def fake(prompt, cfg=None):
            seen.append(prompt)
            return json.dumps({"reflections": ["You spent the day on lab calibration."],
                               "pages": [{"name": "Ravi", "summary": "Your labmate; waiting on calibration data."}],
                               "core": [{"key": "DDP", "value": "Works on thermocouple calibration"}],
                               "anticipate": [{"question": "What do I owe Ravi?", "answer": "The calibration data.",
                                               "cites": ["#1"]}],
                               "cards": [{"kind": "promise", "title": "Calibration data for Ravi",
                                          "body": "You said you'd send it today."}]})
        self.reflect.complete = fake
        out = self.reflect.reflect(self.mem, self.day, self.cfg)
        self.assertEqual((out["reflections"], out["cards"]), (1, 1))
        self.assertIn("Calibration data", seen[0])
        self.assertIn("open promise", seen[0])
        self.assertEqual(brain.page(self.mem, "Ravi")["summary"], "Your labmate; waiting on calibration data.")
        self.assertEqual(brain.core_profile(self.mem)["DDP"], "Works on thermocouple calibration")
        self.assertTrue(brain.search_reflections(self.mem, "owe Ravi"))             # anticipated answer stored

    def test_briefs(self):
        import brief
        brain.add_card(self.mem, brief.datetime.now(common.tz(self.cfg)).strftime("%Y-%m-%d"), "promise",
                       "Calibration data", "Send it today")
        sent = []
        n = brief.morning(self.mem, self.cfg, out=lambda text, buttons=None: sent.append((text, buttons)))
        self.assertEqual(n, 1)
        self.assertIn("Send Ravi the calibration data", sent[0][0])                  # due promise
        self.assertEqual([b[0] for b in sent[1][1]], ["👍", "👎"])
        self.assertEqual(brain.unsent_cards(self.mem), [])
        brain.add_brag(self.mem, self.day, "Calibrated the thermocouple rig")
        sent.clear()
        brief.weekly(self.mem, self.cfg, out=lambda text, buttons=None: sent.append(text))
        self.assertIn("Calibrated the thermocouple rig", sent[0])

    def test_exam(self):
        import ask
        self.exam.add("What did I promise Ravi?", "The calibration data")
        self.exam.add("What is my passport number?", "not in memory")
        self.assertEqual([q["ability"] for q in self.exam.load()], ["detail", "abstention"])
        ask.complete = lambda p, cfg=None: json.dumps({"answer": "The calibration data.", "cited": []})
        self.exam.complete = lambda p, cfg=None: json.dumps({"correct": "passport" not in p, "note": "ok"})
        correct, results = self.exam.run(self.mem, self.cfg)
        self.assertEqual((correct, len(results)), (1, 2))
        self.assertIn("Memory exam: 1/2", self.exam.report(correct, results))

    def test_voice_note_routing(self):
        from transcriber import route_memo
        t = common.now_ms()
        self.assertEqual(route_memo(self.mem, "Brag: fixed the DAQ timing bug", t, self.cfg), "brag")
        self.assertEqual(route_memo(self.mem, "idea, a booking app for lab equipment", t, self.cfg), "idea")
        self.assertIsNone(route_memo(self.mem, "bragging rights aside, nothing", t, self.cfg))
        self.assertEqual(brain.brag_entries(self.mem)[-1]["text"], "fixed the DAQ timing bug")
        self.assertEqual(brain.ideas(self.mem)[0]["text"], "a booking app for lab equipment")


if __name__ == "__main__":
    unittest.main(verbosity=1)
