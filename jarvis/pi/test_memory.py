"""Tests for the memory store. Run: python3 test_memory.py"""
import tempfile
import unittest
from pathlib import Path

from memory import Memory, fts_query

MIN = 60_000
T0 = 1_767_225_600_000  # 1 Jan 2026 00:00 UTC


def line(t_min, text, speaker="me", secs=5, lang="en"):
    start = T0 + int(t_min * MIN)
    return {"start_ms": start, "end_ms": start + secs * 1000, "speaker": speaker, "text": text, "lang": lang}


class MemoryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.m = Memory(Path(self.dir.name) / "memory.db")

    def tearDown(self):
        self.m.close()
        self.dir.cleanup()

    def test_conversation_with_me_is_kept_and_searchable(self):
        self.m.record_chunk("c1", T0, 300_000, "kept", audio_path="/a/c1.aac")
        self.m.add_segments("c1", [line(0, "Let's meet Ravi on Thursday about the lab timetable"),
                                   line(1, "Sure, Thursday works", speaker="other")])
        self.assertEqual(self.m.search("timetable"), [])          # not final yet: invisible
        self.assertEqual(self.m.finalize(T0 + 20 * MIN), [])      # kept: no audio to delete
        hits = self.m.search("lab timetable")
        self.assertEqual(len(hits), 1)
        self.assertIn("Ravi", hits[0]["text"])

    def test_conversation_without_me_is_deleted_with_its_audio(self):
        self.m.record_chunk("c2", T0, 300_000, "kept", audio_path="/a/c2.aac")
        self.m.add_segments("c2", [line(0, "Strangers talking about cricket", speaker="other"),
                                   line(1, "More cricket", speaker="other")])
        self.assertEqual(self.m.finalize(T0 + 20 * MIN), ["/a/c2.aac"])
        self.assertEqual(self.m.search("cricket"), [])
        self.assertEqual(self.m.stats()["lines"], 0)
        self.assertEqual(self.m.audio_for("c2")["status"], "dropped")

    def test_too_little_of_me_does_not_count(self):
        self.m.record_chunk("c3", T0, 300_000, "kept", audio_path="/a/c3.aac")
        self.m.add_segments("c3", [line(0, "hmm", secs=1), line(0.5, "long talk by others", speaker="other")])
        self.assertEqual(self.m.finalize(T0 + 20 * MIN), ["/a/c3.aac"])

    def test_gap_splits_conversations_and_open_ones_wait(self):
        self.m.add_segments("c4", [line(0, "first chat about exams")])
        self.m.add_segments("c5", [line(10, "second chat about lunch")])
        self.assertEqual(len(self.m.db.execute("SELECT * FROM conversations").fetchall()), 2)
        self.m.finalize(T0 + 11 * MIN)                            # first closes; second still open
        self.assertEqual(len(self.m.conversations()), 1)
        self.assertEqual(self.m.search("lunch"), [])

    def test_a_chunk_shared_by_a_kept_conversation_keeps_its_audio(self):
        self.m.record_chunk("c6", T0, 300_000, "kept", audio_path="/a/c6.aac")
        self.m.add_segments("c6", [line(0, "others only", speaker="other"),
                                   line(4.9, "me later in the same chunk", secs=5)])
        # 4.9 min later is past the 3-minute gap: two conversations, one kept, one dropped
        self.assertEqual(self.m.finalize(T0 + 30 * MIN), [])
        self.assertEqual(self.m.audio_for("c6")["audio_path"], "/a/c6.aac")

    def test_notes_are_always_searchable(self):
        self.m.add_note("Remember: passport renewal due in March", T0, source="telegram")
        self.assertEqual(len(self.m.search("passport")), 1)

    def test_hindi_and_hinglish_search(self):
        self.m.add_segments("c7", [line(0, "कल लैब में मीटिंग है", lang="hi"),
                                   line(1, "kal lab mein meeting hai", lang="hi")])
        self.m.finalize(T0 + 20 * MIN)
        self.assertEqual(len(self.m.search("मीटिंग")), 1)
        self.assertEqual(len(self.m.search("meeting")), 1)

    def test_facts_have_time_and_can_end(self):
        old = self.m.add_fact("Ravi", "Ravi is in the robotics lab", valid_from_ms=T0)
        self.m.add_fact("Ravi", "Ravi moved to the thermal lab", valid_from_ms=T0 + 10 * MIN)
        self.m.end_fact(old, T0 + 10 * MIN)
        current = self.m.facts("Ravi", current_only=True)
        self.assertEqual([f["statement"] for f in current], ["Ravi moved to the thermal lab"])
        self.assertEqual(len(self.m.facts("Ravi")), 2)

    def test_promises(self):
        self.m.add_fact("Notes", "I'll send Priya the notes", kind="promise", due_ms=T0 + MIN)
        self.assertEqual(len(self.m.open_promises()), 1)

    def test_forget_a_time_range(self):
        self.m.record_chunk("c8", T0, 300_000, "kept", audio_path="/a/c8.aac")
        self.m.add_segments("c8", [line(0, "something private")])
        self.m.finalize(T0 + 20 * MIN)
        n, paths = self.m.forget(T0 - MIN, T0 + 10 * MIN)
        self.assertEqual((n, paths), (1, ["/a/c8.aac"]))
        self.assertEqual(self.m.search("private"), [])

    def test_audio_expiry_keeps_transcripts(self):
        self.m.record_chunk("c9", T0, 300_000, "kept", audio_path="/a/c9.aac")
        self.m.add_segments("c9", [line(0, "kept words")])
        self.m.finalize(T0 + 20 * MIN)
        self.assertEqual(self.m.expire_audio(T0 + 1), ["/a/c9.aac"])
        self.assertEqual(len(self.m.search("kept words")), 1)

    def test_query_building_is_safe(self):
        self.assertEqual(fts_query('what did "Ravi" say ) OR (*'), '"ravi"*')
        self.assertEqual(fts_query("the and of"), "")


if __name__ == "__main__":
    unittest.main(verbosity=1)
