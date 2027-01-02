"""Tests for the life timeline (places, health, money, laptop) and the library. Run: python3 test_timeline.py"""
import base64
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
import receiver
import timeline as tl
from memory import Memory

MIN = 60_000
LAB = (19.1334, 72.9133)
HOSTEL = (19.1290, 72.9170)        # about 650 m away


def track(mem, start_ms, where, minutes, step_min=2, notify=None):
    for i in range(0, minutes + 1, step_min):
        tl.ingest_owntracks(mem, {"_type": "location", "lat": where[0] + 0.00001 * (i % 3), "lon": where[1],
                                  "tst": (start_ms + i * MIN) // 1000, "acc": 15}, notify=notify)


SMS = {
    "hdfc_upi": "Sent Rs.250.00 From HDFC Bank A/C *1234 To ZOMATO On 02/01/27 Ref 401234567890 Not You? Call 18002586161",
    "sbi_upi": "Dear UPI user A/C X5678 debited by 1500.0 on date 02Jan27 trf to RAHUL KUMAR Refno 401298765432. If not u? call 1800111109. -SBI",
    "icici_salary": "ICICI Bank Acct XX901 credited with Rs 25,000.00 on 01-Jan-27; NEFT-EMPLOYER PVT LTD. Avl Bal Rs 1,02,345.60.",
    "axis_card": "Rs.1,299.00 spent on your Axis Bank Card no. XX4321 at AMAZON PAY INDIA on 02-01-27 10:22:31 IST. Avl Limit: Rs 45,000",
    "refund": "Refund of Rs 499 credited to your A/c XX1234 from MYNTRA. Ref 7766554433",
    "otp": "123456 is your OTP for txn of Rs 500 at FLIPKART on card XX4321. Do not share it with anyone.",
    "advert": "Get up to Rs 5,00,000 credited instantly! Apply for a personal loan now.",
}


class TimelineTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.mem = tl.ensure(brain.ensure(Memory(Path(self.dir.name) / "memory.db", me_min_ms=0)))
        self.cfg = common.config()
        self.t0 = common.now_ms() - 6 * 3_600_000

    def tearDown(self):
        self.mem.close()
        self.dir.cleanup()

    def test_visits_places_and_arrival_reminders(self):
        m = self.mem
        track(m, self.t0, LAB, 40)
        self.assertEqual(len(tl.visits(m, 0, common.now_ms())), 1)
        tl.name_place(m, "Thermal lab")                                   # names where you are now
        self.assertEqual(tl.visits(m, 0, common.now_ms())[0]["name"], "Thermal lab")
        self.assertIsNotNone(brain.find_entity(m, "Thermal lab", "place"))
        tl.remind_at(m, "thermal", "collect the sample")
        track(m, self.t0 + 60 * MIN, HOSTEL, 30)
        sent = []
        track(m, self.t0 + 120 * MIN, LAB, 20, notify=sent.append)
        self.assertEqual(sent, ["📍 At Thermal lab: collect the sample"])  # once, on arrival
        self.assertEqual(len(tl.visits(m, 0, common.now_ms())), 3)
        place, visit = tl.last_visit(m, "Thermal lab")
        self.assertGreaterEqual(visit["start_ms"], self.t0 + 120 * MIN - 1000)   # OwnTracks sends whole seconds
        with self.assertRaises(ValueError):
            tl.remind_at(m, "nowhere", "x")

    def test_short_stops_and_bad_fixes_are_not_visits(self):
        m = self.mem
        track(m, self.t0, LAB, 6)                                          # 6 minutes: passing by
        tl.ingest_owntracks(m, {"_type": "location", "lat": 0, "lon": 0, "tst": self.t0 // 1000, "acc": 3000})
        self.assertEqual(tl.visits(m, 0, common.now_ms()), [])
        self.assertEqual(m.db.execute("SELECT COUNT(*) FROM locations WHERE lat=0").fetchone()[0], 0)

    def test_google_timeline_import_both_formats(self):
        m = self.mem
        new = {"semanticSegments": [{"startTime": "2026-12-20T10:00:00.000+05:30", "endTime": "2026-12-20T11:30:00.000+05:30",
                                     "visit": {"topCandidate": {"placeLocation": {"latLng": "19.1334°, 72.9133°"}}}}]}
        old = {"timelineObjects": [{"placeVisit": {"location": {"latitudeE7": 191290000, "longitudeE7": 729170000,
                                                                "name": "Hostel 12"},
                                                   "duration": {"startTimestamp": "2026-12-19T18:00:00Z",
                                                                "endTimestamp": "2026-12-19T22:00:00Z"}}}]}
        self.assertEqual(tl.import_google_timeline(m, new), 2)
        self.assertEqual(tl.import_google_timeline(m, old), 2)
        vs = tl.visits(m, 0, common.now_ms())
        self.assertEqual(len(vs), 2)
        self.assertIn("Hostel 12", [v["name"] for v in vs])

    def test_health(self):
        m = self.mem
        night = self.t0 - 8 * 3_600_000
        tl.ingest_health(m, {"days": [{"day": "2027-01-02", "steps": 8123, "sleep": [{"start": night, "end": night + 7 * 3_600_000}],
                                       "heart_rate": {"avg": 72, "resting": 58}, "exercise_min": 35}]})
        h = tl.health_days(m, "2027-01-01", "2027-01-03")[0]
        self.assertEqual((h["steps"], h["sleep_min"], h["rest_hr"]), (8123, 420, 58))

    def test_bank_sms(self):
        p = {k: tl.parse_bank_sms(v) for k, v in SMS.items()}
        self.assertEqual((p["hdfc_upi"]["amount"], p["hdfc_upi"]["direction"], p["hdfc_upi"]["account"],
                          p["hdfc_upi"]["counterparty"], p["hdfc_upi"]["category"]), (250.0, "debit", "1234", "ZOMATO", "food"))
        self.assertEqual((p["sbi_upi"]["amount"], p["sbi_upi"]["counterparty"], p["sbi_upi"]["mode"]),
                         (1500.0, "RAHUL KUMAR", "UPI"))
        self.assertEqual((p["icici_salary"]["direction"], p["icici_salary"]["amount"], p["icici_salary"]["balance"],
                          p["icici_salary"]["mode"]), ("credit", 25000.0, 102345.60, "NEFT"))
        self.assertEqual((p["axis_card"]["amount"], p["axis_card"]["counterparty"], p["axis_card"]["category"]),
                         (1299.0, "AMAZON PAY INDIA", "shopping"))
        self.assertEqual((p["refund"]["direction"], p["refund"]["counterparty"]), ("credit", "MYNTRA"))
        self.assertIsNone(p["otp"])                                        # never stored
        self.assertIsNone(p["advert"])

    def test_ledger_summary_and_subscriptions(self):
        m = self.mem
        msgs = [{"id": str(i), "body": b, "date_ms": self.t0 + i * MIN} for i, b in enumerate(SMS.values())]
        self.assertEqual(tl.ingest_sms(m, msgs), 5)
        self.assertEqual(tl.ingest_sms(m, msgs), 0)                          # the same SMS twice: stored once
        s = tl.money_summary(m, 0, common.now_ms())
        self.assertEqual((s["spent"], s["received"]), (3049.0, 25499.0))
        self.assertEqual(s["by_category"]["food"], 250.0)
        month = 30 * 86_400_000
        tl.ingest_sms(m, [{"id": f"n{i}", "body": "Rs.649.00 spent on your Axis Bank Card no. XX4321 at NETFLIX on x. Avl Limit Rs 1",
                           "date_ms": self.t0 - i * month} for i in range(2)])
        self.assertEqual([x["payee"] for x in tl.subscriptions(m)], ["NETFLIX"])

    def test_laptop_rollup(self):
        m = self.mem
        h = (self.t0 // 3_600_000) * 3_600_000
        tl.ingest_laptop(m, [{"ts_ms": h + i * MIN, "app": "Code.exe", "window": "receiver.py - jarvis"} for i in range(5)] +
                         [{"ts_ms": h + 10 * MIN, "app": "chrome.exe", "window": "arXiv: MIRIX"}])
        notes = [r["text"] for r in m.db.execute("SELECT text FROM segments WHERE source='laptop'")]
        self.assertEqual(len(notes), 1)
        self.assertIn("Code.exe: receiver.py - jarvis", notes[0])

    def test_day_items_episodes_and_context(self):
        m = self.mem
        track(m, self.t0, LAB, 40)
        tl.name_place(m, "Thermal lab")
        ids = m.add_segments("c", [{"start_ms": self.t0 + 5 * MIN, "end_ms": self.t0 + 6 * MIN, "speaker": "me",
                                    "text": "The DAQ needs a reset"}])
        m.finalize(common.now_ms())
        tl.ingest_sms(m, [{"id": "x", "body": SMS["hdfc_upi"], "date_ms": self.t0 + 30 * MIN}])
        items = tl.day_items(m, self.t0 - MIN, common.now_ms(), self.cfg)
        self.assertEqual({i["type"] for i in items}, {"conversation", "visit", "payment"})
        eps = tl.episodes(items)
        self.assertEqual(len(eps), 1)                                      # one episode: at the lab, talked, paid
        ctx = tl.context_for(m, [self.t0 + 5 * MIN], self.cfg)
        self.assertTrue(any("you were at Thermal lab" in c for c in ctx))
        self.assertTrue(any("you paid ₹250 to ZOMATO" in c for c in ctx))


def tiny_pdf(text):
    """A one-page PDF with a line of text (enough for pypdf to read back)."""
    stream = f"BT /F1 18 Tf 72 720 Td ({text}) Tj ET".encode()
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1) + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        library.HOME = Path(self.dir.name)
        self.mem = library.ensure(brain.ensure(Memory(Path(self.dir.name) / "memory.db")))

    def tearDown(self):
        self.mem.close()
        self.dir.cleanup()

    def test_text_pdf_link_and_search(self):
        m = self.mem
        library.add_text(m, "DDP notes", "The heat exchanger effectiveness was 0.72 at a flow of 3 litres per minute.")
        pdf = Path(self.dir.name) / "paper.pdf"
        pdf.write_bytes(tiny_pdf("Thermocouple drift was 0.4 K per hour"))
        try:
            import pypdf  # noqa: F401
            library.add_file(m, pdf)
            self.assertEqual(library.search(m, "thermocouple drift")[0]["page"], 1)
        except ImportError:
            pass
        library.add_link(m, "https://example.org/ntu", fetch=lambda u: "<html><title>NTU method</title><body><article>"
                         "<p>The NTU method gives heat exchanger effectiveness from the number of transfer units.</p>"
                         "</article></body></html>")
        hits = library.search(m, "heat exchanger effectiveness")
        self.assertEqual({h["title"] for h in hits} >= {"DDP notes"}, True)
        self.assertEqual(len(library.documents(m)), 3 if (Path(self.dir.name) / "library").exists() else 2)
        with self.assertRaises(ValueError):
            library.add_link(m, "ftp://x")

    def test_answers_cite_library_pages(self):
        import ask
        m = self.mem
        did = library.add_text(m, "DDP notes", "The heat exchanger effectiveness was 0.72 at 3 litres per minute.")
        cid = m.db.execute("SELECT id FROM library_chunks WHERE doc_id=?", (did,)).fetchone()[0]
        saved = ask.complete
        ask.complete = lambda p, cfg=None: json.dumps({"answer": f"It was 0.72 [D{cid}].", "cited": [f"D{cid}"]})
        import embed
        saved_get, embed.get = embed.get, lambda *a, **k: None   # never the real Pi's meaning model in a test
        self.addCleanup(setattr, embed, "get", saved_get)
        try:
            out = ask.answer(m, "What was the heat exchanger effectiveness?")
        finally:
            ask.complete = saved
        self.assertEqual([(d["title"], d["page"]) for d in out["documents"]], [("DDP notes", 1)])


class TimelineRoutesTest(unittest.TestCase):
    TOKEN = "z" * 40

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)
        library.HOME = self.home
        self.server = receiver.make_server("127.0.0.1", 0, self.TOKEN, self.home / "inbox", 0, self.home)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.dir.cleanup()

    def call(self, path, body=None, auth=None, raw=None, headers=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.url + path, data=data, method="POST" if data is not None else "GET")
        req.add_header("Authorization", auth or f"Bearer {self.TOKEN}")
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req) as r:
                payload = r.read()
                return r.status, json.loads(payload) if r.headers["Content-Type"] == "application/json" else payload
        except urllib.error.HTTPError as e:
            return e.code, None

    def test_owntracks_basic_auth_sms_timeline_money_library_ui(self):
        basic = "Basic " + base64.b64encode(f"phone:{self.TOKEN}".encode()).decode()
        wrong = "Basic " + base64.b64encode(b"phone:nope").decode()
        t = common.now_ms() // 1000 - 3600
        self.assertEqual(self.call("/owntracks", {"_type": "location", "lat": 19.1, "lon": 72.9, "tst": t}, auth=wrong)[0], 401)
        code, body = self.call("/owntracks", {"_type": "location", "lat": 19.1, "lon": 72.9, "tst": t}, auth=basic)
        self.assertEqual((code, body), (200, []))                           # OwnTracks expects a JSON list
        code, body = self.call("/sms", {"messages": [{"id": "1", "body": SMS["hdfc_upi"], "date_ms": t * 1000},
                                                     {"id": "2", "body": SMS["otp"], "date_ms": t * 1000}]})
        self.assertEqual(body["transactions"], 1)
        self.assertEqual(self.call("/money")[1]["spent"], 250.0)
        day = common.local(t * 1000).strftime("%Y-%m-%d")
        self.assertIn("payment", {i["type"] for i in self.call(f"/timeline?day={day}")[1]["items"]})
        code, body = self.call("/library", raw=b"Lab log: reset the DAQ before every run.", headers={"X-Filename": "log.txt"})
        self.assertEqual(code, 200)
        self.assertEqual(len(self.call("/library")[1]["documents"]), 1)
        code, page = self.call("/ui", auth="none")
        self.assertEqual(code, 200)                                        # the page itself, without data
        self.assertIn(b"Jarvis", page)


if __name__ == "__main__":
    unittest.main(verbosity=1)
