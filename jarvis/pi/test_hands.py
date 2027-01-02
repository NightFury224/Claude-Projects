"""Tests for M6, the hands: levels, approvals, undo, Never, rules, everyday hands, work hands, mail,
calendar, phone and laptop tasks, and their Telegram and server routes. Mail servers, the model and Claude
Code are stand-ins. Run: NO_PROXY=127.0.0.1 python3 test_hands.py"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="jarvis-hands-")
os.environ.setdefault("JARVIS_SECRETS", str(Path(_TMP) / "secrets"))

import brain  # noqa: E402
import calhand  # noqa: E402
import common  # noqa: E402
import devices  # noqa: E402
import everyday  # noqa: E402
import hands  # noqa: E402
import library  # noqa: E402
import mailhand  # noqa: E402
import notes  # noqa: E402
import receiver  # noqa: E402
import rules  # noqa: E402
import telegram_bot  # noqa: E402
import timeline  # noqa: E402
import workhands  # noqa: E402
from memory import Memory  # noqa: E402

DONE = []


@hands.executor("test.act")
def _act(mem, payload):
    DONE.append(payload)
    return "did it"


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home = Path(self.dir.name)
        library.HOME = workhands.HOME = self.home
        self.mem = Memory(self.home / "memory.db", me_min_ms=0)
        for mod in (brain, library, timeline, hands, everyday, calhand, devices, rules, workhands, mailhand):
            mod.ensure(self.mem)
        self.cfg = common.config()
        self.sent = []
        DONE.clear()

    def send(self, text, buttons=None):
        self.sent.append((text, buttons))
        return len(self.sent)

    def tearDown(self):
        self.mem.close()
        self.dir.cleanup()


class FrameworkTest(Base):
    def test_levels_and_trust(self):
        HANDS = hands.HANDS
        HANDS["test"] = ("a test hand", 4, 3)
        try:
            n = hands.propose(self.mem, "test", "notice", "Bill due", needs=1, send=self.send)
            self.assertEqual((n["status"], self.sent[-1][1]), ("noticed", None))
            a = hands.propose(self.mem, "test", "test.act", "Send the reply", "preview", {"x": 1}, send=self.send)
            self.assertEqual(a["status"], "asked")
            self.assertEqual([b[0] for b in self.sent[-1][1]], ["Allow", "Deny", "Later"])
            self.assertEqual(hands.decide(self.mem, a["id"], "allow")[0], "Done.")
            self.assertEqual(DONE, [{"x": 1}])
            self.assertEqual(hands.decide(self.mem, a["id"], "allow")[0], "Already done.")
            hands.set_trust(self.mem, "test", 2)                               # below 3: only prepared
            p = hands.propose(self.mem, "test", "test.act", "Send another", send=self.send)
            self.assertEqual(p["status"], "prepared")
            self.assertIn("/trust test 3", self.sent[-1][0])
            self.assertEqual(hands.set_trust(self.mem, "test", 9), 4)          # capped at the hand's top level
        finally:
            del HANDS["test"]

    def test_never(self):
        for kind in ("money.pay", "trade", "portal.submit"):
            with self.assertRaises(hands.NeverError):
                hands.propose(self.mem, "money", kind, "x")
        with self.assertRaises(hands.NeverError):
            hands.propose(self.mem, "web", "notice", "Open https://portal.accenture.com/timesheet", needs=1)
        ok = hands.propose(self.mem, "mail", "mail.draft", "Reply to HR", "To: hr@accenture.com", needs=2)
        self.assertEqual(ok["status"], "prepared")                            # an address isn't a system
        self.assertEqual(self.mem.db.execute("SELECT COUNT(*) FROM hand_log WHERE event='refused'").fetchone()[0], 4)

    def test_undo_window_and_stop(self):
        a = hands.propose(self.mem, "phone", "test.act", "Message Ravi", payload={"m": 1}, undo_s=30)
        self.assertEqual(hands.decide(self.mem, a["id"], "allow")[1], "⏱ Message Ravi\nGoing in 30 s.")
        self.assertEqual(hands.run_due(self.mem), [])                         # still inside the window
        self.assertEqual(hands.decide(self.mem, a["id"], "undo")[0], "Undone.")
        b = hands.propose(self.mem, "phone", "test.act", "Message Anu", payload={"m": 2}, undo_s=30)
        hands.decide(self.mem, b["id"], "allow")
        with self.mem.db:
            self.mem.db.execute("UPDATE hand_actions SET due_ms=0 WHERE id=?", (b["id"],))
        self.assertEqual([r["status"] for r in hands.run_due(self.mem)], ["done"])
        self.assertEqual(DONE, [{"m": 2}])
        self.assertEqual(hands.decide(self.mem, b["id"], "undo")[0], "Too late to undo: it already ran.")
        hands.stop(self.mem)
        c = hands.propose(self.mem, "phone", "test.act", "Alarm", send=self.send)
        self.assertEqual(c["status"], "held")
        self.assertEqual(len(self.sent), 0)                                   # nothing goes out while paused
        self.assertEqual([h["id"] for h in hands.go(self.mem)], [c["id"]])
        d = hands.propose(self.mem, "phone", "test.act", "Later one")
        self.assertEqual(hands.decide(self.mem, d["id"], "later")[0], "I'll ask again tonight.")
        done, waiting = hands.digest_lines(self.mem, 0)
        self.assertIn("✅ Message Anu", done)
        self.assertEqual({w["title"] for w in waiting}, {"Alarm", "Later one"})


class RulesTest(Base):
    def test_rule_dry_run_then_acts(self):
        rules.complete = lambda p, cfg=None: json.dumps({"trigger": "transaction", "when": {"counterparty": "tapri or chai"},
                                                         "action": "categorise", "params": {"category": "snacks"},
                                                         "summary": "Tapri and chai are snacks"})
        rule = rules.parse("file every Tapri or chai payment as snacks")
        rid = rules.add(self.mem, "file Tapri/chai as snacks", rule)
        timeline.ingest_sms(self.mem, [{"id": "1", "body": "Rs 40.00 debited from a/c XX1234 to TAPRI CAFE via UPI Ref 1111",
                                        "date_ms": int(time.time() * 1000)}])
        tx = self.mem.db.execute("SELECT id, category FROM transactions").fetchone()
        self.assertNotEqual(tx["category"], "snacks")                        # first week: dry run only
        self.assertEqual(self.mem.db.execute("SELECT status FROM hand_actions").fetchone()[0], "dry_run")
        with self.mem.db:
            self.mem.db.execute("UPDATE rules SET created_ms=0 WHERE id=?", (rid,))
        rules.emit(self.mem, "transaction", {"counterparty": "Chai Point", "amount": 30, "tx_id": tx["id"]})
        self.assertEqual(self.mem.db.execute("SELECT category FROM transactions").fetchone()[0], "snacks")
        rules.emit(self.mem, "transaction", {"counterparty": "Amazon", "amount": 300, "tx_id": tx["id"]})
        self.assertEqual(self.mem.db.execute("SELECT runs FROM rules").fetchone()[0], 2)   # Amazon didn't match

    def test_refusals_and_daily_rules(self):
        rules.complete = lambda p, cfg=None: json.dumps({"error": "paying isn't something a rule can do"})
        with self.assertRaises(ValueError):
            rules.parse("pay my rent on the 1st")
        rules.complete = lambda p, cfg=None: json.dumps({"trigger": "arrival", "when": {"place": "lab"}, "action": "phone",
                                                         "params": {"do": "unlock_door"}})
        with self.assertRaises(ValueError):
            rules.parse("open the lab door")
        rid = rules.add(self.mem, "dnd in the lab", {"trigger": "arrival", "when": {"place": "lab"}, "action": "phone",
                                                     "params": {"do": "dnd_on"}})
        with self.mem.db:
            self.mem.db.execute("UPDATE rules SET created_ms=0")
        rules.emit(self.mem, "arrival", {"place": "Thermal Lab"})
        self.assertEqual(devices.tasks_for(self.mem, "phone")[0]["do"], "dnd_on")
        rules.add(self.mem, "morning list", {"trigger": "time", "when": {"at": "07:45"}, "action": "add_to_list",
                                             "params": {"list": "todo", "item": "water the plants"}})
        with self.mem.db:
            self.mem.db.execute("UPDATE rules SET created_ms=0")
        at = datetime(2027, 1, 5, 8, 0)
        self.assertEqual(len(rules.tick_time(self.mem, at)), 1)
        self.assertEqual(rules.tick_time(self.mem, at + timedelta(minutes=5)), [])    # once a day
        self.assertEqual(everyday.list_items(self.mem, "todo")[0]["item"], "water the plants")


class EverydayTest(Base):
    def test_followups_both_ways(self):
        soon = int(time.time() * 1000) + 3_600_000
        mine = self.mem.add_fact("you", "Send the lab report draft to Prof", "promise", due_ms=soon)
        theirs = self.mem.add_fact("Ravi", "Ravi will share the DAQ script", "promise", due_ms=int(time.time() * 1000) - 60_000)
        everyday.set_promise_by(self.mem, theirs, "Ravi")
        out = everyday.followups(self.mem, self.cfg, self.send, write=lambda p: "Bhai, DAQ script bhej de?")
        self.assertEqual([a["status"] for a in out], ["noticed", "prepared"])
        self.assertIn("Bhai, DAQ script bhej de?", self.sent[-1][0])
        self.assertEqual(everyday.followups(self.mem, self.cfg, self.send, write=lambda p: "x"), [])   # once a day
        m, t = everyday.promises(self.mem)
        self.assertEqual(([p["id"] for p in m], [p["by"] for p in t]), ([mine], ["Ravi"]))

    def test_people_money_vault_lists(self):
        everyday.set_cadence(self.mem, "Anu", 14)
        everyday.set_birthday(self.mem, "Anu", "14-08")
        out = everyday.keep_in_touch(self.mem, self.cfg, self.send, today=date(2027, 8, 13))
        self.assertEqual([a["title"] for a in out], ["Keep in touch with Anu", "Anu's birthday is tomorrow"])
        everyday.owe_add(self.mem, "Ravi", 200, "canteen")
        everyday.owe_add(self.mem, "ravi", -50, "chai")
        everyday.owe_add(self.mem, "Anu", -120)
        self.assertEqual(everyday.balances(self.mem), {"Ravi": 150.0, "Anu": -120.0})
        self.assertEqual(everyday.upi_link("anu@okaxis", "Anu", 120, "dinner"),
                         "upi://pay?pa=anu%40okaxis&pn=Anu&am=120.00&cu=INR&tn=dinner")
        with self.assertRaises(ValueError):
            everyday.upi_link("not-an-id", "Anu", 1)
        vid = brain.vault_add(self.mem, "Passport", "Z1234567", "")
        everyday.set_expiry(self.mem, vid, "2027-03-01")
        n = everyday.expiring(self.mem, self.cfg, self.send, today=date(2027, 1, 30))
        self.assertEqual(len(n), 1)
        self.assertNotIn("Passport", self.sent[-1][0])                        # the vault's label never leaves it
        self.assertNotIn("Z1234567", self.sent[-1][0])
        everyday.list_add(self.mem, "shopping", "Milk")
        self.assertEqual(everyday.list_add(self.mem, "Shopping", "milk"), 1)   # no duplicates
        everyday.list_done(self.mem, 1)
        self.assertEqual(everyday.list_items(self.mem), [])

    def test_bills_coming(self):
        day = 86_400_000
        t0 = int(time.time() * 1000) - 29 * day
        timeline.ingest_sms(self.mem, [
            {"id": "a", "body": "Rs 649.00 debited from a/c XX1234 to NETFLIX via UPI Ref 1", "date_ms": t0 - 30 * day},
            {"id": "b", "body": "Rs 649.00 debited from a/c XX1234 to NETFLIX via UPI Ref 2", "date_ms": t0}])
        out = everyday.bills_coming(self.mem, self.cfg, self.send)
        self.assertEqual(len(out), 1)
        self.assertIn("NETFLIX will probably charge ~₹649", out[0]["title"])


class WorkHandsTest(Base):
    def test_research_and_drafts(self):
        did, report = workhands.research(self.mem, "ESP32 pendants", run=lambda *a, **k: "# Report\nSources: x")
        self.assertEqual(self.mem.db.execute("SELECT collection FROM documents WHERE id=?", (did,)).fetchone()[0], "research")
        workhands.complete = lambda p, cfg=None: json.dumps({"title": "Expense claim", "markdown": "Total: [TODO: bills]"})
        path = workhands.draft(self.mem, "an expense claim for the Pune trip", self.cfg)
        self.assertIn("[TODO: bills]", path.read_text())

    def test_code_job_then_apply(self):
        repo = self.home / "proj"
        repo.mkdir()
        (repo / "app.py").write_text("print('hi')\n")
        for cmd in (["init", "-q"], ["add", "."], ["-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "init"]):
            subprocess.run(["git", "-C", str(repo), *cmd], check=True)
        cfg = {**self.cfg, "code_folders": {"proj": str(repo)}}
        workhands.config = lambda: cfg

        def fake(prompt, tools, cwd, **kw):
            self.assertEqual(kw["allow"], "Read(*),Edit(*),Write(*),Glob(*),Grep(*)")   # no shell
            (Path(cwd) / "app.py").write_text("print('hello')\n")
            return "Changed the greeting."
        r = workhands.code_job(self.mem, "proj", "say hello", cfg, run=fake, send=self.send)
        self.assertIn("-print('hi')", r["diff"])
        self.assertEqual((repo / "app.py").read_text(), "print('hi')\n")           # your folder untouched so far
        hands.decide(self.mem, r["action"]["id"], "allow")
        self.assertEqual((repo / "app.py").read_text(), "print('hello')\n")        # applied, not committed
        self.assertEqual(subprocess.run(["git", "-C", str(repo), "worktree", "list"], capture_output=True,
                                        text=True).stdout.count("\n"), 1)         # the copy is gone
        with self.assertRaises(ValueError):
            workhands.code_job(self.mem, "elsewhere", "x", cfg, run=fake)

    def test_page_watch(self):
        wid = workhands.watch_add(self.mem, "https://shop.example/item", "price under 3000")
        calls = []
        judge = lambda p: calls.append(p) or {"met": "2,899" in p, "evidence": "₹2,899"}
        workhands.check_watches(self.mem, self.cfg, fetch=lambda u: "Price ₹3,499", judge=judge, send=self.send)
        with self.mem.db:
            self.mem.db.execute("UPDATE web_watches SET last_ms=0")
        workhands.check_watches(self.mem, self.cfg, fetch=lambda u: "Price ₹3,499", judge=judge, send=self.send)
        self.assertEqual(len(calls), 1)                                        # unchanged page: no model call
        with self.mem.db:
            self.mem.db.execute("UPDATE web_watches SET last_ms=0")
        out = workhands.check_watches(self.mem, self.cfg, fetch=lambda u: "Price ₹2,899", judge=judge, send=self.send)
        self.assertEqual(out[0]["title"], f"Watch {wid}: price under 3000")


def raw_mail(uid, frm, subject, body, msgid, unsub=""):
    m = EmailMessage()
    m["From"], m["To"], m["Subject"], m["Message-ID"] = frm, "me@example.com", subject, msgid
    m["Date"] = "Sat, 02 Jan 2027 10:00:00 +0530"
    if unsub:
        m["List-Unsubscribe"] = unsub
    m.set_content(body)
    return bytes(m)


class FakeIMAP:
    def __init__(self, inbox, sent=()):
        self.boxes, self.box, self.calls = {"INBOX": dict(inbox), "Sent": dict(sent)}, None, []

    def select(self, box, readonly=False):
        self.calls.append(("select", box, readonly))
        self.box = box.strip('"')
        return ("OK", [b"1"]) if self.box in self.boxes else ("NO", [b""])

    def uid(self, cmd, *args):
        box = self.boxes[self.box]
        if cmd == "search":
            q = args[-1]
            lo = int(q.split()[1].split(":")[0]) if q.startswith("UID") else 0
            return "OK", [" ".join(str(u) for u in sorted(box) if u >= lo).encode()]
        self.calls.append(("fetch", args[1]))
        return "OK", [(b"x", box[int(args[0])]), b")"]


class MailTest(Base):
    def test_triage_drafts_and_sending(self):
        imap = FakeIMAP({
            5: raw_mail(5, "Prof Pandhare <vp@iitb.ac.in>", "Lab slot", "Can you move your slot to Friday?", "<a@iitb>"),
            6: raw_mail(6, "Amazon <orders@amazon.in>", "Your receipt", "Paid Rs 899 for a lidar mount", "<b@amz>"),
            7: raw_mail(7, "HR <hr@accenture.com>", "Joining documents", "Please confirm receipt.", "<c@acn>"),
            8: raw_mail(8, "News <n@letters.io>", "Weekly", "Hello", "<d@n>", "<https://letters.io/unsub?u=1>")},
            sent={1: raw_mail(1, "me@example.com", "Re: x", "Sure sir, will do.\n\nVed", "<s@me>")})
        acct = {"IMAP_HOST": "imap.example.com", "IMAP_USER": "me@example.com", "IMAP_PASSWORD": "pw"}
        seen = []
        judge = lambda p: seen.append(p) or {"mail": [
            {"uid": 5, "category": "reply", "summary": "Move slot to Friday", "draft": "Sure sir, Friday works."},
            {"uid": 6, "category": "receipt", "summary": "Amazon ₹899"},
            {"uid": 7, "category": "reply", "summary": "Confirm receipt", "draft": "Received, thank you."},
            {"uid": 8, "category": "newsletter", "summary": "Weekly news"}]}
        r = mailhand.triage(self.mem, self.cfg, acct, imap, self.send, judge)
        self.assertEqual((r["new"], r["reply"], r["receipt"]), (4, 2, 1))
        self.assertIn("Sure sir, will do.", seen[0])                          # his style, from his sent mail
        self.assertTrue(all(c[2] for c in imap.calls if c[0] == "select"))    # read-only, always
        acts = {a["kind"]: a for a in hands.recent(self.mem)}
        self.assertEqual((acts["mail.send"]["status"], acts["mail.send"]["undo_s"]), ("asked", 30))
        self.assertEqual(acts["mail.draft"]["status"], "prepared")            # a work address: drafted only
        self.assertEqual(self.mem.db.execute("SELECT collection FROM documents").fetchone()[0], "receipts")
        self.assertEqual(mailhand.unsubscribe_list(self.mem)[0]["link"], "https://letters.io/unsub?u=1")
        self.assertEqual(mailhand.triage(self.mem, self.cfg, acct, imap, self.send, judge)["new"], 0)   # only new mail
        a = mailhand.redraft(self.mem, acts["mail.send"]["id"], "Yes sir, Friday 3 pm is fine.")
        self.assertEqual(a["payload"]["body"], "Yes sir, Friday 3 pm is fine.")
        sent = []

        class FakeSMTP:
            def __init__(self, host, port):
                sent.append((host, port))

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def login(self, u, p):
                pass

            def send_message(self, msg):
                sent.append(msg)
        mailhand.send_mail(self.mem, a["payload"], {**acct, "SMTP_HOST": "smtp.example.com"}, FakeSMTP)
        self.assertEqual((sent[1]["To"], sent[1]["In-Reply-To"]), ("vp@iitb.ac.in", "<a@iitb>"))
        self.assertIn("Friday 3 pm", sent[1].get_content())
        with self.assertRaises(hands.NeverError):
            mailhand.send_mail(self.mem, {"to": "hr@accenture.com", "subject": "x", "body": "y"}, acct, FakeSMTP)


class CalendarTest(Base):
    def test_events_feed_briefs_and_notes(self):
        start = datetime.now(common.tz(self.cfg)).replace(second=0, microsecond=0) + timedelta(days=2)
        ev = {"title": "DDP review", "start": start.strftime("%Y-%m-%d %H:%M"), "where": "ME office", "with": ["Prof Pandhare"]}
        a = calhand.offer(self.mem, ev, 3, self.cfg, self.send)
        self.assertEqual(a["status"], "asked")
        self.assertIsNone(calhand.offer(self.mem, ev, 3, self.cfg, self.send))   # heard twice, offered once
        hands.decide(self.mem, a["id"], "allow")
        feed = calhand.ics(self.mem, self.cfg)
        self.assertIn("SUMMARY:DDP review", feed)
        self.assertIn("LOCATION:ME office", feed)
        e = calhand.upcoming(self.mem, 7)[0]
        slot = calhand.free_slot(self.mem, 60, start_ms=e["start_ms"] - 30 * 60_000, cfg=self.cfg)
        self.assertGreaterEqual(slot, e["end_ms"])                             # not on top of the review
        brain.upsert_entity(self.mem, "person", "Prof Pandhare", role="guide")
        now_ms = int(time.time() * 1000)
        with self.mem.db:
            self.mem.db.execute("UPDATE events SET start_ms=?, end_ms=? WHERE id=?", (now_ms + 20 * 60_000, now_ms + 80 * 60_000, e["id"]))
        rules.add(self.mem, "dnd in meetings", {"trigger": "event", "when": {}, "action": "phone", "params": {"do": "dnd_on"}})
        out = calhand.tick(self.mem, self.cfg, self.send)
        self.assertEqual(out[0]["title"], "Brief: DDP review")
        self.assertIn("In 30 min: DDP review", self.sent[-1][0])
        conv = self.mem.add_segments("c1", [{"start_ms": now_ms - 50 * 60_000, "end_ms": now_ms - 49 * 60_000, "speaker": "me",
                                             "text": "we agreed on the trolley test plan"}])
        cid = self.mem.db.execute("SELECT id FROM conversations").fetchone()[0]
        with self.mem.db:
            self.mem.db.execute("UPDATE conversations SET final=1 WHERE id=?", (cid,))
        self.mem.set_summary(cid, "Trolley plan", "You agreed the trolley test plan.")
        with self.mem.db:
            self.mem.db.execute("UPDATE events SET start_ms=?, end_ms=? WHERE id=?", (now_ms - 60_000, now_ms + 60 * 60_000, e["id"]))
        out = calhand.tick(self.mem, self.cfg, self.send)                     # the meeting starts: the rule runs
        self.assertEqual([a["hand"] for a in out], ["rules"])
        with self.mem.db:
            self.mem.db.execute("UPDATE events SET start_ms=?, end_ms=? WHERE id=?", (now_ms - 60 * 60_000, now_ms - 30 * 60_000, e["id"]))
        out = calhand.tick(self.mem, self.cfg, self.send)
        self.assertEqual([a["title"] for a in out if a["hand"] == "meetings"], ["Notes: DDP review"])

    def test_notes_feed_the_hands(self):
        start = (datetime.now() + timedelta(days=3)).strftime("%Y-%m-%d 16:00")
        reply = {"events": [{"title": "Call with Anu", "start": start, "with": ["Anu"]}],
                 "lists": [{"list": "shopping", "item": "milk"}],
                 "money": [{"who": "Ravi", "amount": 200, "direction": "owes you", "for": "canteen"},
                           {"who": "Anu", "amount": 90, "direction": "you owe"}]}
        notes.keep_for_hands(self.mem, 7, reply, self.cfg, send=self.send)
        self.assertEqual(self.sent[-1][0].split("\n")[0], "✋ Add to calendar: Call with Anu")
        self.assertEqual(everyday.list_items(self.mem, "shopping")[0]["item"], "milk")
        self.assertEqual(everyday.balances(self.mem), {"Ravi": 200.0, "Anu": -90.0})


class DevicesTest(Base):
    def test_phone_and_laptop(self):
        self.assertEqual(devices.parse_phone("alarm 6:30 pm gym"), {"do": "alarm", "hour": 18, "minute": 30, "label": "gym"})
        self.assertEqual(devices.parse_phone("timer 10m tea")["seconds"], 600)
        self.assertEqual(devices.parse_phone("navigate to IIT main gate"), {"do": "navigate", "to": "IIT main gate"})
        with self.assertRaises(ValueError):
            devices.parse_phone("call mom")
        a = devices.phone_request(self.mem, "alarm 6:30")
        self.assertEqual(a["status"], "done")                                  # you typed it: that's the tap
        t = devices.tasks_for(self.mem, "phone")
        self.assertEqual([x["do"] for x in t], ["alarm"])
        self.assertEqual(devices.tasks_for(self.mem, "phone"), [])             # handed out once
        devices.report(self.mem, t[0]["id"], True, "shown")
        la = devices.laptop_request(self.mem, "thesis", "fix the figure numbering in main.tex", send=self.send)
        self.assertEqual(la["status"], "asked")
        self.assertEqual(devices.tasks_for(self.mem, "laptop"), [])            # not before your tap
        hands.decide(self.mem, la["id"], "allow")
        self.assertEqual(devices.tasks_for(self.mem, "laptop")[0]["folder"], "thesis")

    def test_routes(self):
        devices.queue_phone(self.mem, {"do": "timer", "seconds": 60, "label": ""})
        calhand.add(self.mem, "Standup", int(time.time() * 1000) + 3_600_000)
        server = receiver.make_server("127.0.0.1", 0, "t" * 40, self.home / "inbox", 0, self.home)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_address[1]}"
        bearer = {"Authorization": "Bearer " + "t" * 40}
        try:
            with urllib.request.urlopen(urllib.request.Request(base + "/phone/tasks", headers=bearer)) as r:
                tasks = json.load(r)["tasks"]
            self.assertEqual(tasks[0]["do"], "timer")
            req = urllib.request.Request(base + "/phone/tasks/ack", data=json.dumps({"id": tasks[0]["id"], "ok": True}).encode(),
                                         headers=bearer)
            with urllib.request.urlopen(req) as r:
                self.assertTrue(json.load(r)["ok"])
            basic = "Basic " + base64.b64encode(("me:" + "t" * 40).encode()).decode()
            with urllib.request.urlopen(urllib.request.Request(base + "/calendar.ics", headers={"Authorization": basic})) as r:
                self.assertIn("text/calendar", r.headers["Content-Type"])
                self.assertIn("SUMMARY:Standup", r.read().decode())
        finally:
            server.shutdown()
            server.server_close()


class FakeTG:
    def __init__(self):
        self.calls = []

    def call(self, method, **params):
        self.calls.append((method, params))
        return {"message_id": len(self.calls)}


class TelegramTest(Base):
    def test_taps_rules_and_commands(self):
        tg = FakeTG()
        bot = telegram_bot.Bot(tg, home=self.home, cfg=self.cfg)
        bot.owner = "7"
        bot.m6_command(7, "/alarm", "6:30 gym")
        self.assertIn("Set an alarm for 06:30 (gym)", tg.calls[-1][1]["text"])
        a = hands.propose(self.mem, "phone", "test.act", "Do the thing", payload={"k": 1}, undo_s=30)
        q = {"id": "q", "from": {"id": 7}, "data": f"ha:{a['id']}:allow", "message": {"message_id": 5, "chat": {"id": 7}}}
        bot.on_callback(q)
        edit = [c for c in tg.calls if c[0] == "editMessageText"][-1][1]
        self.assertEqual(edit["reply_markup"]["inline_keyboard"][0][0]["text"], "Undo")
        rules.complete = lambda p, cfg=None: json.dumps({"trigger": "paper", "when": {"title": "SLAM"}, "action": "notify",
                                                         "params": {"text": "New SLAM paper: {title}"}, "summary": "SLAM papers"})
        bot.m6_command(7, "/rule", "tell me about SLAM papers")
        buttons = tg.calls[-1][1]["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in buttons], ["Save", "Cancel"])
        bot.on_callback({"id": "r", "from": {"id": 7}, "data": buttons[0]["callback_data"],
                         "message": {"message_id": 9, "chat": {"id": 7}}})
        self.assertEqual(len(rules.rules(self.mem)), 1)
        bot.m6_command(7, "/stop", "")
        self.assertTrue(hands.paused(self.mem))
        bot.m6_command(7, "/upi", "Anu 120 anu@okaxis dinner")
        self.assertIn("upi://pay?pa=anu%40okaxis", tg.calls[-1][1]["text"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
