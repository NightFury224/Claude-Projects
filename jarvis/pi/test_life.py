"""Tests for the Beyond builds: lab journal, drills, interviews, radar, prototypes, joining checklist.
The model and Claude Code runs are stand-ins. Run: NO_PROXY=127.0.0.1 python3 test_life.py"""
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import brain
import common
import library
import life
import receiver
import research
from memory import Memory

MIN = 60_000


class LifeTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)
        research.HOME = library.HOME = self.home
        self.mem = life.ensure(library.ensure(brain.ensure(Memory(self.home / "memory.db", me_min_ms=0))))
        self.cfg = common.config()

    def tearDown(self):
        self.mem.close()
        self.dir.cleanup()

    def test_lab_journal_and_ddp_draft(self):
        life.lab_entry(self.mem, "Ran the rig at 3 L/min, effectiveness 0.72")
        seen = []
        life.complete = lambda p, cfg=None: seen.append(p) or json.dumps({"subject": "DDP week 1", "body": "I ran the rig..."})
        draft = life.ddp_weekly(self.mem, self.cfg)
        self.assertEqual(draft["subject"], "DDP week 1")
        self.assertIn("effectiveness 0.72", seen[0])
        self.assertIn("2027-06-23", seen[0])

    def test_spaced_repetition(self):
        item = {"ease": 2.5, "reps": 0, "interval_days": 0}
        e, r, i = life.schedule(item, 5)
        self.assertEqual((r, i), (1, 1))
        e, r, i = life.schedule({"ease": e, "reps": r, "interval_days": i}, 5)
        self.assertEqual((r, i), (2, 6))
        e, r, i = life.schedule({"ease": e, "reps": r, "interval_days": i}, 4)
        self.assertEqual((r, i), (3, round(6 * e)))
        self.assertEqual(life.schedule({"ease": 2.5, "reps": 3, "interval_days": 15}, 1)[1:], (0, 1))   # a miss: tomorrow

    def test_drill_round_trip(self):
        life.complete = lambda p, cfg=None: json.dumps({"question": "What does a LEFT JOIN keep?",
                                                        "answer": "All rows of the left table, with matches or nulls."}) \
            if "practice question" in p else json.dumps({"grade": 4, "feedback": "Right; mention nulls."})
        item = life.next_drill(self.mem, self.cfg)
        self.assertIn("LEFT JOIN", item["question"])
        self.assertEqual(life.next_drill(self.mem, self.cfg)["id"], item["id"])      # due today until answered
        r = life.answer_drill(self.mem, item["id"], "all left rows", self.cfg)
        self.assertEqual((r["grade"], r["next_in_days"]), (4, 1))
        self.assertNotEqual(life.next_drill(self.mem, self.cfg)["id"], item["id"])   # a new question next

    def test_interview_and_problem_board(self):
        m = self.mem
        iid = life.interview_start(m, "Canteen owner")
        m.add_segments("c", [{"start_ms": common.now_ms(), "end_ms": common.now_ms() + 4000, "speaker": "other",
                              "text": "Bills take me two hours every night"}])
        life.interview_stop(m, iid)
        life.complete = lambda p, cfg=None: json.dumps({"person": None, "pains": ["billing takes two hours"],
                                                        "quotes": [{"line": 1, "text": "Bills take me two hours every night"}],
                                                        "themes": ["Time spent", "billing"], "follow_up": "ask about tools"})
        self.assertIn("billing takes two hours", life.interview_analyse(m, iid, self.cfg)["pains"])
        n, themes = life.problem_board(m)
        self.assertEqual((n, {t["theme"] for t in themes}), (1, {"time spent", "billing"}))
        self.assertEqual(themes[0]["people"], ["Canteen owner"])

    def test_radar_with_stand_in(self):
        m = self.mem
        self.assertIsNone(research.radar(m, self.cfg, run=lambda *a, **k: "x"))       # no topics yet
        life.kv_set(m, "radar_topics", ["Lab equipment booking in Indian colleges", "AI tutoring in Hindi"])
        calls = []
        def fake(prompt, tools, cwd, **kw):
            calls.append((prompt, tools))
            return "# Report\nCompetitors: ... Sources: https://example.org"
        research.radar(m, self.cfg, run=fake)
        research.radar(m, self.cfg, run=fake)
        self.assertEqual(calls[0][1], "WebSearch,WebFetch")
        self.assertIn("Lab equipment booking", calls[0][0])
        self.assertIn("AI tutoring in Hindi", calls[1][0])                           # topics take turns
        self.assertEqual(len([d for d in library.documents(m) if d["collection"] == "radar"]), 2)
        self.assertEqual([c["kind"] for c in brain.unsent_cards(m)], ["radar", "radar"])

    def test_prototype_build_and_serving(self):
        m = self.mem
        life.queue_build(m, "A page that splits a restaurant bill between friends")
        def fake(prompt, tools, cwd, **kw):
            self.assertEqual(kw.get("allow"), "Write(*),Edit(*),Read(*),Glob(*)")  # writes only inside its folder
            (Path(cwd) / "index.html").write_text("<h1>Split the bill</h1>")
            return "built"
        out = research.build(m, self.cfg, run=fake)
        self.assertTrue(out["ok"])
        b = life.builds(m)[0]
        self.assertEqual(b["status"], "ready")
        (self.home / "secret.txt").write_text("TOKEN")
        server = receiver.make_server("127.0.0.1", 0, "q" * 40, self.home / "inbox", 0, self.home)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        try:
            with urllib.request.urlopen(f"{base}/p/{b['key']}/index.html") as r:
                self.assertIn(b"Split the bill", r.read())
            for bad in (f"/p/{b['key']}/../../secret.txt", f"/p/{b['key']}/%2e%2e/%2e%2e/secret.txt", "/p/wrongwrongwrongwrong/index.html"):
                with self.assertRaises(urllib.error.HTTPError):
                    urllib.request.urlopen(base + bad)
        finally:
            server.shutdown()
            server.server_close()

    def test_joining_checklist(self):
        m = self.mem
        life.kv_set(m, "joining_date", "2027-07-15")
        a = life.joining_add(m, "Submit documents on the portal")
        life.joining_add(m, "Background verification form")
        life.joining_done(m, a)
        j = life.joining_list(m, self.cfg)
        self.assertEqual(j["date"], "2027-07-15")
        self.assertGreater(j["days_left"], 100)
        self.assertEqual([i["done"] for i in j["items"]], [0, 1])


if __name__ == "__main__":
    unittest.main(verbosity=1)
