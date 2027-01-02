"""Tests for M7 on the Pi: photos from the glasses (timeline, search, answers, retention, the opt-in
descriptions), bookmarks that reach lines transcribed later, and the /photo routes.
Run: NO_PROXY=127.0.0.1 python3 test_wearables.py"""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import ask
import brain
import common
import photos
import receiver
import timeline
from memory import Memory

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 2000 + b"\xff\xd9"


class PhotoTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)
        self.mem = photos.ensure(brain.ensure(timeline.ensure(Memory(self.home / "memory.db", me_min_ms=0))))
        self.cfg = common.config()

    def tearDown(self):
        self.mem.close()
        self.dir.cleanup()

    def test_photos_on_the_timeline_and_in_answers(self):
        now = int(time.time() * 1000)
        pid = photos.add(self.mem, JPEG, now, cfg=self.cfg, home=self.home, ocr=lambda p: "ROOM 204 PSYCHROMETRY LAB")
        self.assertTrue(Path(photos.get(self.mem, pid)["path"]).exists())
        with self.assertRaises(ValueError):
            photos.add(self.mem, b"not a jpeg", now, cfg=self.cfg, home=self.home, ocr=None)
        items = timeline.day_items(self.mem, now - 3_600_000, now + 3_600_000, self.cfg)
        self.assertEqual([i["detail"] for i in items if i["type"] == "photo"], ["ROOM 204 PSYCHROMETRY LAB"])
        self.assertEqual(photos.search(self.mem, "psychrometry")[0]["id"], pid)
        _, _, _, _, extra = ask.gather(self.mem, "which room was the psychrometry lab", self.cfg, None)
        self.assertEqual([p["id"] for p in extra["photos"]], [pid])
        self.assertIn("text in it: ROOM 204", ask._render([], [], [], self.cfg, extra))

    def test_descriptions_only_when_turned_on(self):
        pid = photos.add(self.mem, JPEG, None, cfg=self.cfg, home=self.home, ocr=None)
        calls = []
        run = lambda prompt, tools, cwd, **kw: calls.append((tools, kw["allow"], sorted(p.name for p in Path(cwd).iterdir()))) \
            or "Keys on the desk next to a blue mug."
        self.assertEqual(photos.describe_pending(self.mem, self.cfg, run), 0)
        self.assertEqual(calls, [])                                           # off by default: nothing leaves the Pi
        cfg = {**self.cfg, "photos": {"describe": True}}
        self.assertEqual(photos.describe_pending(self.mem, cfg, run), 1)
        self.assertEqual(calls[0], ("Read", "Read(*)", ["photo.jpg"]))        # only that one photo in reach
        self.assertEqual(photos.search(self.mem, "keys")[0]["id"], pid)

    def test_retention_keeps_bookmarked_moments(self):
        day = 86_400_000
        now = int(time.time() * 1000)
        old = photos.add(self.mem, JPEG, now - 10 * day, cfg=self.cfg, home=self.home, ocr=None)
        kept = photos.add(self.mem, JPEG, now - 9 * day, cfg=self.cfg, home=self.home, ocr=None)
        new = photos.add(self.mem, JPEG, now - day, cfg=self.cfg, home=self.home, ocr=None)
        with self.mem.db:
            self.mem.db.execute("INSERT INTO bookmarks(start_ms, end_ms, created_ms) VALUES (?,?,?)",
                                (now - 9 * day - 60_000, now - 9 * day + 60_000, now))
        self.assertEqual(photos.cleanup(self.mem, self.cfg, now), 1)
        self.assertEqual([p["id"] for p in photos.between(self.mem, 0, now + 1)], [kept, new])
        self.assertIsNone(photos.get(self.mem, old))

    def test_bookmark_before_transcription(self):
        brain.star_recent(self.mem, 5)                                        # the pendant button, audio still on its way
        now = int(time.time() * 1000)
        self.mem.add_segments("c", [{"start_ms": now - 120_000, "end_ms": now - 110_000, "speaker": "me",
                                     "text": "the heater setpoint is 45 degrees"}])
        self.assertEqual(self.mem.db.execute("SELECT COUNT(*) FROM stars").fetchone()[0], 0)
        self.assertEqual(brain.apply_bookmarks(self.mem), 1)                  # starred once transcribed
        self.assertEqual(brain.apply_bookmarks(self.mem), 0)

    def test_routes(self):
        server = receiver.make_server("127.0.0.1", 0, "k" * 40, self.home / "inbox", 0, self.home)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        auth = {"Authorization": "Bearer " + "k" * 40}
        try:
            req = urllib.request.Request(base + "/photo", data=JPEG, headers={**auth, "Content-Type": "image/jpeg",
                                                                             "X-Taken-Ms": "1798900000000"})
            with urllib.request.urlopen(req) as r:
                pid = json.load(r)["id"]
            with urllib.request.urlopen(urllib.request.Request(f"{base}/photo?id={pid}", headers=auth)) as r:
                self.assertEqual((r.headers["Content-Type"], r.read()), ("image/jpeg", JPEG))
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(f"{base}/photo?id={pid}")                # never without the token
            with self.assertRaises(urllib.error.HTTPError):
                urllib.request.urlopen(urllib.request.Request(base + "/photo", data=b"nope", headers=auth))
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=1)
