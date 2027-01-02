"""Tests for M5: paper library, DDP copilot, Accenture joining copilot.
Crossref, arXiv, OpenAlex and the model are stand-ins. Run: NO_PROXY=127.0.0.1 python3 test_m5.py"""
import json
import os
import sys
import tempfile
import threading
import unittest
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="jarvis-m5-")
os.environ.setdefault("JARVIS_SECRETS", str(Path(_TMP) / "secrets"))

import brain  # noqa: E402
import ddp  # noqa: E402
import library  # noqa: E402
import life  # noqa: E402
import papers  # noqa: E402
import telegram_bot  # noqa: E402
from memory import Memory  # noqa: E402
from test_timeline import tiny_pdf  # noqa: E402

try:
    import pypdf  # noqa: F401
    HAVE_PDF = True
except ImportError:
    HAVE_PDF = False

CROSSREF = {"message": {"title": ["Deep learning"], "container-title": ["Nature"],
                        "issued": {"date-parts": [[2015, 5, 27]]}, "volume": "521", "issue": "7553", "page": "436-444",
                        "publisher": "Springer Science and Business Media LLC", "type": "journal-article",
                        "DOI": "10.1038/nature14539",
                        "author": [{"given": "Yann", "family": "LeCun"}, {"given": "Yoshua", "family": "Bengio"},
                                   {"given": "Geoffrey", "family": "Hinton"}]}}
ARXIV = """<?xml version='1.0' encoding='UTF-8'?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
 <entry><id>http://arxiv.org/abs/1706.03762v7</id><published>2017-06-12T17:57:34Z</published>
  <title>Attention Is All
   You Need</title><summary>The dominant sequence transduction models...</summary>
  <author><name>Ashish Vaswani</name></author><author><name>Noam Shazeer</name></author></entry>
</feed>"""
ARXIV_SEARCH = """<?xml version='1.0' encoding='UTF-8'?>
<feed xmlns="http://www.w3.org/2005/Atom">
 <entry><id>http://arxiv.org/abs/2612.00001v1</id><published>2026-12-20T00:00:00Z</published>
  <title>LiDAR SLAM for Factory Trolleys</title><summary>x</summary><author><name>A Author</name></author></entry>
 <entry><id>http://arxiv.org/abs/1706.03762v7</id><published>2017-06-12T00:00:00Z</published>
  <title>Attention Is All You Need</title><summary>x</summary><author><name>Ashish Vaswani</name></author></entry>
</feed>"""
OPENALEX = {"results": [
    {"id": "https://openalex.org/W1", "display_name": "LiDAR SLAM for factory trolleys", "publication_year": 2026,
     "doi": "https://doi.org/10.1/dup", "primary_location": {"landing_page_url": "https://x.org/1"}},
    {"id": "https://openalex.org/W2", "display_name": "Visual odometry on shop floors", "publication_year": 2026,
     "doi": "https://doi.org/10.5555/vo.2026", "primary_location": {"landing_page_url": "https://x.org/2"}}]}


def fake_get(url, timeout=30, binary=False):
    if "api.crossref.org" in url:
        return json.dumps(CROSSREF)
    if "id_list=1706.03762" in url:
        return ARXIV
    if "search_query" in url:
        return ARXIV_SEARCH
    if "openalex" in url:
        return json.dumps(OPENALEX)
    if url.endswith("/pdf/1706.03762"):
        return tiny_pdf("Attention is all you need")
    raise OSError(f"no network in tests: {url}")


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)
        ddp.HOME = library.HOME = self.home
        self.mem = ddp.ensure(papers.ensure(library.ensure(brain.ensure(Memory(self.home / "memory.db", me_min_ms=0)))))
        self.cfg = {**json.loads(json.dumps(ddp.config())), "ddp": {"report_day": "2027-06-23", "talk_day": "2027-06-30"}}

    def tearDown(self):
        self.mem.close()
        self.dir.cleanup()


class PaperTest(Base):
    def test_identify(self):
        self.assertEqual(papers.identify("https://doi.org/10.1038/nature14539."), ("doi", "10.1038/nature14539"))
        self.assertEqual(papers.identify("see arXiv:1706.03762v7"), ("arxiv", "1706.03762"))
        self.assertEqual(papers.identify("https://arxiv.org/abs/1706.03762"), ("arxiv", "1706.03762"))
        self.assertEqual(papers.identify("1706.03762"), ("arxiv", "1706.03762"))
        self.assertEqual(papers.identify("room 2024.1234 at 5"), (None, None))

    def test_doi_paper_and_citations(self):
        p, new = papers.add(self.mem, "10.1038/nature14539", get=fake_get)
        self.assertTrue(new)
        self.assertEqual(p["key"], "lecun2015deep")
        self.assertEqual(papers.ieee(p), "Y. LeCun, Y. Bengio, and G. Hinton, \u201cDeep learning,\u201d Nature, "
                                         "vol. 521, no. 7553, pp. 436\u2013444, 2015. doi: 10.1038/nature14539.")
        self.assertEqual(papers.apa(p), "LeCun, Y., Bengio, Y., & Hinton, G. (2015). Deep learning. Nature, "
                                        "521(7553), 436\u2013444. https://doi.org/10.1038/nature14539")
        bib = papers.bibtex(p)
        self.assertTrue(bib.startswith("@article{lecun2015deep,"))
        for part in ("journal = {Nature}", "pages = {436--444}", "author = {LeCun, Yann and Bengio, Yoshua and Hinton, Geoffrey}"):
            self.assertIn(part, bib)
        self.assertFalse(papers.add(self.mem, "https://doi.org/10.1038/NATURE14539", get=fake_get)[1])  # no duplicate
        papers.store(self.mem, {**papers.from_crossref("10.1/other", fake_get), "doi": "10.1/other"})
        self.assertEqual(papers.get_paper(self.mem, 2)["key"], "lecun2015deepa")       # keys stay unique
        papers.set_status(self.mem, 1, "reading")
        papers.add_note(self.mem, "lecun2015deep", "Fig 2 explains backprop")
        self.assertEqual(papers.papers(self.mem, status="reading")[0]["notes"], "Fig 2 explains backprop")
        self.assertEqual(len(papers.papers(self.mem, "backprop")), 1)
        with self.assertRaises(ValueError):
            papers.set_status(self.mem, 1, "skimmed")

    @unittest.skipUnless(HAVE_PDF, "needs pypdf")
    def test_arxiv_paper_brings_its_pdf(self):
        p, _ = papers.add(self.mem, "arXiv:1706.03762", get=fake_get)
        self.assertEqual((p["key"], p["year"], p["title"]), ("vaswani2017attention", 2017, "Attention Is All You Need"))
        self.assertTrue(papers.ieee(p).startswith("A. Vaswani and N. Shazeer, \u201cAttention Is All You Need,\u201d arXiv:1706.03762"))
        self.assertIn("eprint = {1706.03762}", papers.bibtex(p))
        doc = self.mem.db.execute("SELECT * FROM documents WHERE id=?", (p["doc_id"],)).fetchone()
        self.assertEqual((doc["title"], doc["collection"]), ("Attention Is All You Need", "papers"))

    @unittest.skipUnless(HAVE_PDF, "needs pypdf")
    def test_pdf_you_send_finds_its_doi(self):
        path = self.home / "paper.pdf"
        path.write_bytes(tiny_pdf("Nature 521 doi:10.1038/nature14539"))
        p, did = papers.add_pdf(self.mem, path, get=fake_get)
        self.assertEqual((p["key"], p["doc_id"]), ("lecun2015deep", did))

    def test_watch_finds_new_papers_once(self):
        papers.add_topic(self.mem, "SLAM factory trolley")
        papers.store(self.mem, papers.from_arxiv("1706.03762", fake_get))        # already in the library
        found = papers.watch(self.mem, get=fake_get)
        titles = [i["title"] for i in found["SLAM factory trolley"]]
        self.assertEqual(titles, ["LiDAR SLAM for Factory Trolleys", "Visual odometry on shop floors"])  # dedupe, skip owned
        self.assertEqual(papers.watch(self.mem, get=fake_get), {})                # nothing new the next night
        self.assertEqual(papers.watch_cards(self.mem, found, "2027-01-03"), 2)
        card = brain.unsent_cards(self.mem, "2027-01-03")[0]
        self.assertIn("/paper s", card["body"])
        sid = found["SLAM factory trolley"][0]["s"]
        self.assertEqual(papers.seen_item(self.mem, sid)["ident"], "2612.00001")


class DdpTest(Base):
    def test_countdown(self):
        self.assertEqual(ddp.countdown_line(self.cfg, date(2027, 6, 1)), "DDP: report in 22 days (23/06), presentation in 29 days (30/06)")
        self.assertEqual(ddp.countdown_line(self.cfg, date(2027, 7, 1)), "")

    def test_lab_entries_become_a_structured_log(self):
        e1 = life.lab_entry(self.mem, "Ran the trolley at 0.5 m/s, drift 12 cm over 20 m, lidar at 10 Hz")
        life.lab_entry(self.mem, "kal IMU calibrate kiya")
        ddp.complete = lambda prompt, cfg=None: json.dumps({"entries": [
            {"id": e1, "experiment": "Trolley drift test", "parameters": {"speed": "0.5 m/s", "lidar": "10 Hz"},
             "results": "drift 12 cm over 20 m", "issues": "", "next": "", "tags": ["drift"]},
            {"id": 999, "experiment": "not a real entry"}]})
        self.assertEqual(ddp.structure_pending(self.mem, self.cfg), 1)
        log = {e["id"]: e for e in ddp.lab_log(self.mem)}
        self.assertEqual(log[e1]["parameters"], {"speed": "0.5 m/s", "lidar": "10 Hz"})
        self.assertIsNone(log[e1 + 1]["experiment"])                              # left for the next pass

    def test_lab_files_link_to_entries(self):
        entry = life.lab_entry(self.mem, "Drift test, run 3")
        csv = self.home / "run3.csv"
        csv.write_text("t,x\n0,0\n1,0.5\n")
        f = ddp.attach_file(self.mem, csv, "run3.csv")
        self.assertEqual((f["kind"], f["entry_id"]), ("data", entry))
        self.assertTrue((self.home / "ddp" / "data" / "run3.csv").exists())
        img = self.home / "rig.jpg"
        img.write_bytes(b"\xff\xd8fake")
        g = ddp.attach_file(self.mem, img, "rig.jpg", caption="lab: new lidar mount")
        self.assertEqual(g["kind"], "photo")
        self.assertNotEqual(g["entry_id"], entry)                                 # a caption starts its own entry
        self.assertEqual(ddp.lab_log(self.mem)[0]["text"], "new lidar mount")

    def test_analysis_reruns_and_explains(self):
        folder = ddp.folder("analysis")
        (folder / "analyse.py").write_text(
            "import os, pathlib\n"
            "rows = [l.split(',') for l in pathlib.Path(os.environ['DATA_DIR'], 'd.csv').read_text().split()[1:]]\n"
            "print('mean drift', sum(float(r[1]) for r in rows) / len(rows))\n"
            "pathlib.Path(os.environ['OUT_DIR'], 'drift.png').write_bytes(b'png')\n")
        cfg = {**self.cfg, "ddp": {**self.cfg["ddp"], "analysis_cmd": f"{sys.executable} analyse.py"}}
        (ddp.folder("data") / "d.csv").write_text("t,x\n0,1\n1,3\n")
        r1 = ddp.run_analysis(self.mem, cfg)
        self.assertTrue(r1["ok"])
        self.assertIn("mean drift 2.0", r1["stdout"])
        self.assertEqual([Path(f).name for f in r1["figures"]], ["drift.png"])
        self.assertTrue(r1["summary"].startswith("First run"))
        (ddp.folder("data") / "d.csv").write_text("t,x\n0,1\n1,5\n")
        seen = []
        ddp.complete = lambda prompt, cfg=None: seen.append(prompt) or "Mean drift rose from 2.0 to 3.0."
        self.assertEqual(ddp.run_analysis(self.mem, cfg)["summary"], "Mean drift rose from 2.0 to 3.0.")
        self.assertIn("mean drift 2.0", seen[0])
        self.assertIn("mean drift 3.0", seen[0])
        bad = ddp.run_analysis(self.mem, {**cfg, "ddp": {**cfg["ddp"], "analysis_cmd": f"{sys.executable} missing.py"}})
        self.assertFalse(bad["ok"])
        with self.assertRaises(ValueError):
            ddp.run_analysis(self.mem, self.cfg)                                  # no command set

    def test_thesis_chapter_from_notes(self):
        papers.add(self.mem, "10.1038/nature14539", get=fake_get)
        life.lab_entry(self.mem, "Drift 12 cm over 20 m at 0.5 m/s")
        ddp.complete = lambda prompt, cfg=None: json.dumps({
            "markdown": "## Background\nDeep networks [@lecun2015deep] and made-up work [@nobody2020x]. Drift was 12 cm.",
            "cited": ["lecun2015deep", "nobody2020x"], "todo": ["robot dimensions"]})
        r = ddp.draft_chapter(self.mem, 2, self.cfg)
        self.assertEqual((r["title"], r["cited"]), ("Literature review", ["lecun2015deep"]))
        md = Path(r["path"]).read_text()
        self.assertIn("Rewrite it in your own words", md)
        self.assertIn("# 2. Literature review", md)
        bib = (self.home / "ddp" / "thesis" / "references.bib").read_text()
        self.assertIn("@article{lecun2015deep", bib)
        self.assertEqual(ddp.chapters(self.mem)[1]["path"], r["path"])
        with self.assertRaises(ValueError):
            ddp.draft_chapter(self.mem, 9, self.cfg)


class CareerTest(Base):
    def test_joining_scan_from_documents(self):
        library.add_text(self.mem, "Offer letter", "Accenture offer. Joining on 15 July 2027 in Bengaluru. Upload PAN "
                         "and Aadhaar on the onboarding portal by 30 June.", collection="accenture")
        library.add_text(self.mem, "Startup radar: consulting", "Accenture's new offer letter process", collection="radar")
        life.joining_add(self.mem, "Upload PAN and Aadhaar on the onboarding portal")
        seen = []
        life.complete = lambda prompt, cfg=None: seen.append(prompt) or json.dumps({
            "joining_date": "2027-07-15", "role": "Associate Software Engineer",
            "steps": [{"item": "Upload PAN and Aadhaar to the onboarding portal", "due": "2027-06-30"},
                      {"item": "Complete background verification form", "due": "2027-06-20"}],
            "documents": ["Degree certificate"], "contacts": []})
        r = life.joining_scan(self.mem, self.cfg)
        self.assertEqual(r["added"], ["Complete background verification form", "Keep ready: Degree certificate"])
        self.assertNotIn("Startup radar", seen[0])                                # radar reports aren't HR mail
        j = life.joining_list(self.mem, self.cfg)
        self.assertEqual((j["date"], j["role"]), ("2027-07-15", "Associate Software Engineer"))
        self.assertIsNone(life.joining_scan(self.mem, self.cfg))                  # nothing new to read
        lines = life.career_lines(self.mem, self.cfg, date(2027, 6, 15))
        self.assertEqual(lines[0], "Accenture: joining in 30 days (2027-07-15).")
        self.assertIn("• due 06-20: Complete background verification form", lines)

    def test_learning_path_certs_and_brag_review(self):
        life.complete = lambda prompt, cfg=None: json.dumps({
            "weeks": [{"week": 1, "goal": "SQL basics", "topics": ["SQL joins", "Window functions"], "exercise": "x"},
                      {"week": 2, "goal": "Cloud", "topics": ["Azure data services", "SQL joins"], "exercise": "y"}],
            "certifications": [{"name": "Azure Data Fundamentals", "why": "common at Accenture"}]})
        life.learning_path(self.mem, self.cfg)
        self.assertEqual(life.topics(self.mem), ["SQL joins", "Window functions", "Azure data services"])
        c = life.cert_add(self.mem, "Azure Data Fundamentals", "2027-08-31")
        life.cert_done(self.mem, c, "2027-08-20")
        self.assertEqual(life.certs(self.mem)[0]["done_day"], "2027-08-20")
        self.assertIsNone(life.brag_review(self.mem, "2027-01-01", self.cfg))
        brain.add_brag(self.mem, "2027-01-02", "Fixed the lidar drift; guide praised the plots")
        life.complete = lambda prompt, cfg=None: json.dumps({"review": "## Impact\n- Fixed the lidar drift"})
        self.assertIn("lidar drift", life.brag_review(self.mem, "2000-01-01", self.cfg))


class FakeTG:
    def __init__(self, data=b""):
        self.data, self.sent, self.files = data, [], []

    def call(self, method, **params):
        self.sent.append((method, params))
        return {"message_id": len(self.sent)}

    def download(self, file_id):
        return self.data

    def send_file(self, chat_id, path, caption="", photo=False):
        self.files.append((Path(path).name, caption, photo))
        return {}


class TelegramTest(Base):
    def bot(self, data=b""):
        tg = FakeTG(data)
        return telegram_bot.Bot(tg, home=self.home, cfg=self.cfg), tg

    def texts(self, tg):
        return [p["text"] for m, p in tg.sent if m == "sendMessage"]

    def test_captions_route_files(self):
        bot, tg = self.bot(b"t,x\n0,1\n")
        bot.save_document(7, {"file_id": "f", "file_name": "run4.csv", "file_size": 10}, "data run 4")
        self.assertIn("data file", self.texts(tg)[-1])
        bot.save_document(7, {"file_id": "f", "file_name": "notes.txt", "file_size": 10}, "")
        self.assertIn("Saved notes.txt to your library", self.texts(tg)[-1])

    def test_paper_commands(self):
        bot, tg = self.bot()
        papers.http_get = fake_get
        bot.m5_command(7, "/paper", "10.1038/nature14539")
        self.assertIn("Added [lecun2015deep]", self.texts(tg)[-1])
        bot.m5_command(7, "/cite", "1 apa")
        self.assertTrue(self.texts(tg)[-1].startswith("LeCun, Y., Bengio, Y., & Hinton, G. (2015)"))
        bot.m5_command(7, "/watch", "add SLAM factory trolley")
        bot.m5_command(7, "/papers", "")
        self.assertIn("[to read] Deep learning (2015)", self.texts(tg)[-1])
        bot.m5_command(7, "/bib", "")
        self.assertEqual(tg.files[-1][0], "library.bib")
        bot.m5_command(7, "/thesis", "")
        self.assertIn("DDP: report in", self.texts(tg)[-1])

    def test_multipart_upload(self):
        got = {}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                got["path"], got["type"] = self.path, self.headers["Content-Type"]
                got["body"] = self.rfile.read(int(self.headers["Content-Length"]))
                body = b'{"ok": true, "result": {}}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        f = self.home / "drift.png"
        f.write_bytes(b"\x89PNGdata")
        try:
            telegram_bot.Telegram("T", api=f"http://127.0.0.1:{srv.server_address[1]}").send_file(42, f, "Figure", photo=True)
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertTrue(got["path"].endswith("/botT/sendPhoto"))
        self.assertIn("multipart/form-data", got["type"])
        for part in (b'name="chat_id"\r\n\r\n42', b'name="caption"\r\n\r\nFigure', b'filename="drift.png"', b"\x89PNGdata"):
            self.assertIn(part, got["body"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
