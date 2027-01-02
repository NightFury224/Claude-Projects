"""Tests for ask, notes and the server's memory routes, with a stand-in model (no Claude needed).
Run: NO_PROXY=127.0.0.1 python3 test_ask.py"""
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

import ask
import common
import notes
import receiver
from llm import LLMError, parse_json
from memory import Memory

TOKEN = "k" * 40
MIN = 60_000


class FakeModel:
    """Records prompts; answers with whatever reply() returns."""
    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def __call__(self, prompt, cfg=None):
        self.prompts.append(prompt)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply(prompt) if callable(self.reply) else self.reply


def seed(mem, t0):
    mem.record_chunk("c1", t0, 300_000, "kept")
    ids = mem.add_segments("c1", [
        {"start_ms": t0, "end_ms": t0 + 4000, "speaker": "me", "lang": "en",
         "text": "Ravi, can you move the lab timetable to Thursday?"},
        {"start_ms": t0 + 5000, "end_ms": t0 + 9000, "speaker": "other", "lang": "en",
         "text": "Yes, Thursday at 4 in the thermal lab works."},
    ])
    mem.finalize(t0 + 30 * MIN)
    return ids


class TimeWindowTest(unittest.TestCase):
    def test_phrases(self):
        tzinfo = common.tz()
        now = datetime(2027, 1, 7, 15, 0, tzinfo=tzinfo)   # a Thursday
        day = lambda d: int(datetime(2027, 1, d, tzinfo=tzinfo).timestamp() * 1000)
        self.assertEqual(ask.time_window("what happened yesterday", now)[:2], (day(6), day(7)))
        self.assertEqual(ask.time_window("kal kya hua", now)[:2], (day(6), day(7)))
        dec28 = int(datetime(2026, 12, 28, tzinfo=tzinfo).timestamp() * 1000)  # Monday of the week before
        self.assertEqual(ask.time_window("anything last week?", now)[:2], (dec28, day(4)))
        self.assertEqual(ask.time_window("what did I say on Monday", now)[:2], (day(4), day(5)))
        self.assertEqual(ask.time_window("3 days ago", now)[:2], (day(4), day(5)))
        self.assertEqual(ask.time_window("what's Ravi's number", now), (None, None, None))


class AskTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.mem = Memory(Path(self.dir.name) / "memory.db")
        self.t0 = common.now_ms() - 2 * 3_600_000
        self.ids = seed(self.mem, self.t0)
        self.saved = ask.complete

    def tearDown(self):
        ask.complete = self.saved
        self.mem.close()
        self.dir.cleanup()

    def test_answer_cites_the_moment(self):
        fake = FakeModel(lambda p: json.dumps({"answer": f"Thursday at 4 [#{self.ids[1]}].", "cited": [self.ids[1]]}))
        ask.complete = fake
        result = ask.answer(self.mem, "When is the lab timetable meeting with Ravi?")
        self.assertIn("Thursday", result["answer"])
        self.assertEqual([c["id"] for c in result["citations"]], [self.ids[1]])
        self.assertIn("Thursday at 4 in the thermal lab", fake.prompts[0])
        self.assertIn(", you: Ravi, can you move", fake.prompts[0])
        self.assertNotIn('"work"', fake.prompts[0])   # never ask a model for hidden reasoning

    def test_model_down_still_returns_moments(self):
        ask.complete = FakeModel(LLMError("offline"))
        result = ask.answer(self.mem, "lab timetable")
        self.assertIn("couldn't reach a model", result["answer"])
        self.assertTrue(result["citations"])

    def test_nothing_in_memory(self):
        ask.complete = FakeModel(AssertionError("model must not be called"))
        self.assertEqual(ask.answer(self.mem, "passport renewal")["citations"], [])

    def test_notes_summary_facts_and_ending_a_fact(self):
        old = self.mem.add_fact("Ravi", "Ravi's lab meets on Wednesday", valid_from_ms=self.t0 - 86_400_000)
        saved = notes.complete
        notes.complete = FakeModel(lambda p: json.dumps({
            "title": "Lab timetable moved", "summary": "You asked Ravi to move the lab timetable.",
            "facts": [{"subject": "Ravi", "statement": "The lab meeting is on Thursday at 4 in the thermal lab",
                       "kind": "fact", "lines": [self.ids[1]]},
                      {"subject": "Ravi", "statement": "Ravi will book the thermal lab", "kind": "promise",
                       "due": "2027-01-07 16:00", "lines": [self.ids[1]]}],
            "ended": [f"F{old}"]}))
        try:
            conv = self.mem.unsummarized()[0]
            self.assertEqual(notes.summarise(self.mem, conv, common.config()), 2)
        finally:
            notes.complete = saved
        self.assertEqual(self.mem.conversations()[0]["title"], "Lab timetable moved")
        current = [f["statement"] for f in self.mem.facts("Ravi lab", current_only=True)]
        self.assertIn("The lab meeting is on Thursday at 4 in the thermal lab", current)
        self.assertNotIn("Ravi's lab meets on Wednesday", current)
        self.assertEqual(len(self.mem.open_promises()), 1)
        self.assertEqual(self.mem.unsummarized(), [])

    def test_rewritten_notes_dont_repeat_facts_and_drop_misheard_ones(self):
        conv = self.mem.unsummarized()[0]
        kept = self.mem.add_fact("Ravi", "The lab meeting is on Thursday at 4", conversation_id=conv["id"])
        misheard = self.mem.add_fact("Ravi", "Ravi sold the trawler", conversation_id=conv["id"])
        prompts = []
        saved = notes.complete
        notes.complete = FakeModel(lambda p: prompts.append(p) or json.dumps({
            "title": "Lab", "summary": "You talked about the lab.", "wrong": [f"F{misheard}"],
            "facts": [{"subject": "Ravi", "statement": "The lab meeting is on Thursday at 4.", "kind": "fact"},
                      {"subject": "Ravi", "statement": "the lab meeting is on thursday at 4", "kind": "fact"},
                      {"subject": "Ravi", "statement": "Ravi will bring the calibration sheet", "kind": "promise"}]}))
        try:
            self.assertEqual(notes.summarise(self.mem, conv, common.config()), 1)   # only the new promise
        finally:
            notes.complete = saved
        self.assertIn(f"[F{kept}] Ravi: The lab meeting is on Thursday at 4 (this conversation)", prompts[0])
        rows = self.mem.db.execute("SELECT id, statement FROM facts WHERE conversation_id=? ORDER BY id", (conv["id"],)).fetchall()
        self.assertEqual([r[1] for r in rows], ["The lab meeting is on Thursday at 4", "Ravi will bring the calibration sheet"])
        self.assertEqual(rows[0][0], kept)
        self.assertTrue(notes.similar("Ravi: The lab is on Thursday.", "ravi the lab is on thursday"))
        self.mem.add_fact("Ravi", "Ravi will bring the calibration sheet!", conversation_id=conv["id"])   # a repeat
        self.assertEqual(notes.dedupe_facts(self.mem), 1)
        self.assertEqual(self.mem.db.execute("SELECT COUNT(*) FROM facts WHERE conversation_id=?", (conv["id"],)).fetchone()[0], 2)
        self.assertFalse(notes.similar("Ravi: The lab is on Thursday", "Ravi: The lab is on Tuesday at 9 in room 4"))

    def test_parse_json_tolerates_fences(self):
        self.assertEqual(parse_json('```json\n{"a": 1}\n```'), {"a": 1})


class ServerRoutesTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)
        self.t0 = common.now_ms() - 2 * 3_600_000
        mem = Memory(self.home / "memory.db")
        self.ids = seed(mem, self.t0)
        # Real audio for the clip route: 10 s of tone as the kept chunk.
        audio = self.home / "audio" / "c1.aac"
        audio.parent.mkdir()
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=10",
                        "-ac", "1", "-ar", "16000", "-c:a", "aac", "-f", "adts", str(audio)], check=True)
        mem.record_chunk("c1", self.t0, 300_000, "kept", audio_path=audio)
        mem.close()
        self.server = receiver.make_server("127.0.0.1", 0, TOKEN, self.home / "inbox", 0, self.home)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.saved = ask.complete

    def tearDown(self):
        ask.complete = self.saved
        self.server.shutdown()
        self.server.server_close()
        self.dir.cleanup()

    def call(self, path, body=None, raw=None, token=TOKEN, ctype="application/json"):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.url + path, data=data, method="POST" if data is not None else "GET")
        req.add_header("Authorization", f"Bearer {token}")
        if data is not None:
            req.add_header("Content-Type", ctype)
        try:
            with urllib.request.urlopen(req) as r:
                payload = r.read()
                return r.status, (json.loads(payload) if r.headers["Content-Type"] == "application/json" else payload)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_every_route_needs_the_token(self):
        for path in ("/search?q=lab", "/conversations", "/clip?id=1", "/enrol/status"):
            self.assertEqual(self.call(path, token="bad" * 10)[0], 401, path)
        self.assertEqual(self.call("/ask", {"question": "x"}, token="bad" * 10)[0], 401)

    def test_ask(self):
        ask.complete = FakeModel(json.dumps({"answer": "Thursday at 4.", "cited": [self.ids[1]]}))
        code, body = self.call("/ask", {"question": "when is the lab meeting?"})
        self.assertEqual(code, 200)
        self.assertEqual(body["answer"], "Thursday at 4.")
        self.assertTrue(body["citations"][0]["has_audio"])

    def test_search_conversations_and_clip(self):
        code, body = self.call("/search?q=timetable")
        self.assertEqual((code, len(body["results"])), (200, 1))
        code, body = self.call("/conversations?days=1")
        self.assertEqual(len(body["conversations"]), 1)
        cid = body["conversations"][0]["id"]
        self.assertEqual(len(self.call(f"/conversation?id={cid}")[1]["lines"]), 2)
        code, clip = self.call(f"/clip?id={self.ids[1]}")
        self.assertEqual(code, 200)
        self.assertTrue(clip[:2] == b"\xff\xf1" or clip[:2] == b"\xff\xf9", "ADTS audio")

    def test_memo_text_and_forget(self):
        code, body = self.call("/memo", {"text": "Passport renewal due in March"})
        self.assertEqual(code, 200)
        self.assertEqual(len(self.call("/search?q=passport")[1]["results"]), 1)
        (self.home / "inbox").mkdir(exist_ok=True)
        waiting = self.home / "inbox" / f"{common.now_ms() - MIN}_300000.aac"
        waiting.write_bytes(b"x")
        code, body = self.call("/forget", {"minutes": 10})
        self.assertEqual(code, 200)
        self.assertEqual(body["lines_deleted"], 1)          # the memo; the 2-hour-old talk stays
        self.assertFalse(waiting.exists())
        self.assertEqual(self.call("/search?q=passport")[1]["results"], [])
        self.assertEqual(len(self.call("/search?q=timetable")[1]["results"]), 1)
        self.assertEqual(self.call("/forget", {"minutes": 0})[0], 400)

    def test_enrol(self):
        code, body = self.call("/enrol", raw=b"\xff\xf1fakeaudio", ctype="audio/aac")
        self.assertEqual(code, 200)
        self.assertTrue((self.home / "enrol" / body["stored"]).exists())
        status = self.call("/enrol/status")[1]
        self.assertEqual((status["enrolled"], status["waiting"]), (False, True))

    def test_health_reports_memory(self):
        body = self.call("/health")[1]
        self.assertEqual(body["memory"]["conversations"], 1)
        self.assertFalse(body["voice_enrolled"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
