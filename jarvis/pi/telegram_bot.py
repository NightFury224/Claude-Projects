#!/usr/bin/env python3
"""Jarvis on Telegram: ask your memory, save notes and voice memos, and approve Pi chats' actions.

It only ever answers you. On first start (no owner saved) it writes a one-time pairing code to
~/.config/jarvis/telegram_pair_code, readable only by you; send "/pair CODE" to the bot from your
own Telegram account. Everyone else is ignored silently. The code is never sent anywhere.

It polls Telegram (outgoing connections only), so it needs no open port.

Messages:
  any question              answered from your memory, with the moments it used
  /remember TEXT            saved as a note (also: "remember ...")
  voice note                saved as a memo, transcribed on the Pi, and read back to you
  /search WORDS             matching moments
  /today                    today's conversations
  /promises                 open promises
  /forget N                 delete the last N minutes (asks you to confirm)
  /status                   how the Pi and the memory are doing
  /who NAME · /people [role] · /crm     people pages; your founder CRM (mentors, investors, co-founders...)
  /star [N]                 mark the last N minutes (default 5) as important
  /ideas · /brag [TEXT] · /howto TOPIC  ideas you keep coming back to; your wins; how-tos
  /here NAME · /where PLACE · /remind at PLACE: TEXT   name where you are; last visit; reminders on arrival
  /money [YYYY-MM] · /subs  the month's spending (read-only); subscriptions found
  a document or a bare link  saved to your library
  /lab TEXT · /ddp          DDP lab journal; draft this week's update for your guide
  /learn · reply to a drill · /learn topics [add X]   AI & Data drills with spaced repetition
  /radar add TOPIC · /radar · /radar now TOPIC         startup radar (overnight web research)
  /interview start [NAME] · /interview stop · /board   customer interviews and the problem board
  /build IDEA · /builds     prototype factory (built overnight, private tailnet link)
  /joining [add ITEM | done N | date YYYY-MM-DD | scan | questions | role TITLE]   Accenture joining copilot
  /learn path · /cert add NAME by DATE · /cert done N  learning path and certifications
  /brag review [since YYYY-MM-DD]                      a self-review drafted from your brag document
  /paper DOI|arXiv|link · /papers [query|to read|reading|read] · /read N · /reading N · /pnote N TEXT
  /cite N [N..] [ieee|apa|bibtex] · /bib · /watch add TOPIC                  paper library and watch
  /analyse [set COMMAND] · /thesis [outline A | B] · /chapter N             DDP analysis and thesis drafts
  captions on files: "paper", "lab", "data", "accenture" choose where a file goes
  Hands (M6): /hands · /trust HAND N · /stop · /go · /waiting · /keep NAME DAYS · /birthday NAME DD-MM
  /owe · /upi NAME AMOUNT ID · /list · /got N · /research · /draft · /code FOLDER: TASK · /watchpage URL | WHEN
  /rule WHAT · /rules · /mail · /unsubscribe · /cal · /plan TASK 2h · /alarm 6:30 · /timer 10m · /navigate PLACE
  /dnd on|off · /laptop FOLDER: TASK
Approvals: approve_hook.py (a Claude Code hook) drops requests in ~/jarvis/approvals/; they arrive
here with Allow / Deny buttons, and only your taps count.

Setup: put the bot token from @BotFather in ~/.config/jarvis/telegram_token (mode 600).
"""
import json
import os
import re
import secrets
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from common import HOME, SECRETS, config, now_ms, read_secret, stamp, write_secret
from llm import LLMError
from memory import Memory

API = os.environ.get("TELEGRAM_API", "https://api.telegram.org")
HELP = ("I'm Jarvis. Ask me anything about what you've said or heard, and I'll answer from your memory.\n"
        "/remember TEXT — save a note (or send a voice note)\n/search WORDS — find moments\n"
        "/today — today's conversations\n/promises — open promises\n/forget N — delete the last N minutes\n"
        "/status — how the Pi is doing\n/resources [hours] — what Jarvis uses on each device\n/who NAME — a person's page · /people · /crm\n"
        "/star — mark the last 5 minutes as important\n/ideas · /brag [text] · /howto TOPIC\n"
        "/here NAME · /where PLACE · /remind at PLACE: TEXT\n/money · /subs\nSend a document or a link to save it\n"
        "/lab · /ddp · /learn · /radar · /interview · /board · /build · /builds · /joining\n"
        "/paper · /papers · /cite · /bib · /watch · /analyse · /thesis · /chapter · /cert · /brag review\n"
        "/hands · /stop · /rule · /mail · /cal · /plan · /alarm · /timer · /list · /code · /laptop")


def log(*parts):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *parts, file=sys.stderr, flush=True)


def describe(home, cfg):
    """A few lines on how the Pi and the memory are doing."""
    import shutil
    free = shutil.disk_usage(home).free // (1024 * 1024)
    try:
        temp = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
    except (OSError, ValueError):
        temp = None
    lines = [f"Disk free: {free / 1024:.1f} GB" + (f" · CPU {temp:.0f} °C" if temp else ""),
             f"Waiting to transcribe: {len(list((home / 'inbox').glob('*.aac')))} chunks"
             f" · parked: {len(list((home / 'pending').glob('*.aac')))}",
             "Your voice: " + ("enrolled" if (home / "voiceprint.npy").exists() else
                               "NOT enrolled yet (tap 'Teach it my voice' in the app)")]
    if (home / "memory.db").exists():
        mem = Memory(home / "memory.db")
        st = mem.stats()
        last = mem.db.execute("SELECT MAX(processed_ms) FROM chunks").fetchone()[0]
        mem.close()
        lines.append(f"Memory: {st['conversations']} conversations, {st['lines']} lines, {st['facts']} facts")
        lines.append(f"Chunks: {st['chunks_kept']} kept, {st['chunks_dropped']} others-only deleted, "
                     f"{st['chunks_silent']} silent")
        if last:
            lines.append(f"Last transcribed: {stamp(last, cfg)}")
    return "\n".join(lines)


M6_COMMANDS = ("/hands", "/stop", "/go", "/trust", "/waiting", "/keep", "/birthday", "/owe", "/upi", "/list", "/got",
               "/research", "/draft", "/code", "/watchpage", "/unwatch", "/rule", "/rules", "/unrule", "/mail",
               "/unsubscribe", "/cal", "/plan", "/alarm", "/timer", "/navigate", "/dnd", "/laptop")
M5_COMMANDS = ("/paper", "/papers", "/read", "/reading", "/toread", "/pnote", "/cite", "/bib", "/watch", "/analyse",
               "/thesis", "/chapter", "/cert")


class Telegram:
    def __init__(self, token, api=API):
        self.base, self.files = f"{api}/bot{token}/", f"{api}/file/bot{token}/"

    def call(self, method, http_timeout=70, **params):
        data = json.dumps(params).encode()
        req = urllib.request.Request(self.base + method, data=data, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=http_timeout) as r:
            body = json.load(r)
        if not body.get("ok"):
            raise RuntimeError(f"Telegram {method}: {body.get('description')}")
        return body["result"]

    def send_file(self, chat_id, path, caption="", photo=False):
        """Upload a file (a figure, a chapter draft, references.bib) as multipart form data."""
        import uuid
        path = Path(path)
        boundary = uuid.uuid4().hex
        field = "photo" if photo else "document"
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n{int(chat_id)}\r\n'.encode()]
        if caption:
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="caption"\r\n\r\n{caption[:1000]}\r\n'
                         .encode())
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{field}"; filename="{path.name}"\r\n'
                     f'Content-Type: application/octet-stream\r\n\r\n'.encode() + path.read_bytes() + b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())
        req = urllib.request.Request(self.base + ("sendPhoto" if photo else "sendDocument"), data=b"".join(parts),
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=120) as r:
            body = json.load(r)
        if not body.get("ok"):
            raise RuntimeError(f"Telegram upload: {body.get('description')}")
        return body["result"]

    def download(self, file_id):
        path = self.call("getFile", file_id=file_id)["file_path"]
        with urllib.request.urlopen(self.files + urllib.parse.quote(path), timeout=60) as r:
            return r.read()


class Bot:
    def __init__(self, tg, home=HOME, cfg=None):
        self.tg, self.home, self.cfg = tg, Path(home), cfg or config()
        self.owner = read_secret("telegram_owner")
        self.offset, self.bad_codes = 0, 0
        self.memos = {}            # memo file stem -> chat id, waiting for its transcript
        self.approvals = {}        # request id -> message id
        (self.home / "approvals").mkdir(parents=True, exist_ok=True)
        (self.home / "memos").mkdir(parents=True, exist_ok=True)
        if not self.owner:
            code = read_secret("telegram_pair_code")
            if not code:
                code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
                write_secret("telegram_pair_code", code)
            log(f"not paired yet: send /pair followed by the code in {SECRETS / 'telegram_pair_code'} to your bot")

    def memory(self):
        return Memory(self.home / "memory.db", gap_ms=self.cfg["conversation_gap_min"] * 60_000)

    def send(self, chat, text, **extra):
        return self.tg.call("sendMessage", chat_id=int(chat), text=text[:4000], **extra)

    # ------------------------------------------------------------------ updates
    def poll(self, timeout=50):
        updates = self.tg.call("getUpdates", http_timeout=timeout + 20, offset=self.offset, timeout=timeout,
                               allowed_updates=["message", "callback_query"])
        for u in updates:
            self.offset = u["update_id"] + 1
            try:
                if "callback_query" in u:
                    self.on_callback(u["callback_query"])
                elif "message" in u:
                    self.on_message(u["message"])
            except Exception as e:  # noqa: BLE001 - one bad update must not stop the bot
                log("update failed:", e)

    def is_owner(self, user):
        return bool(self.owner) and str(user.get("id")) == self.owner

    def on_message(self, m):
        chat, user = m["chat"], m.get("from", {})
        text = (m.get("text") or m.get("caption") or "").strip()
        if not self.owner:
            return self.try_pair(chat, user, text)
        if not self.is_owner(user) or chat.get("type") != "private":
            return  # strangers and groups get nothing, not even an error
        if m.get("voice") or m.get("audio"):
            return self.save_memo(chat["id"], (m.get("voice") or m.get("audio"))["file_id"])
        if m.get("document"):
            return threading.Thread(target=self.save_document, args=(chat["id"], m["document"], m.get("caption") or ""),
                                    daemon=True).start()
        if m.get("photo"):
            return threading.Thread(target=self.save_photo, args=(chat["id"], m["photo"][-1], m.get("caption") or ""),
                                    daemon=True).start()
        if re.fullmatch(r"https?://\S+", text):
            return self.save_link(chat["id"], text)
        reply_to = (m.get("reply_to_message") or {}).get("message_id")
        if reply_to and not text.startswith("/") and self.answer_drill(chat["id"], reply_to, text):
            return
        if reply_to and not text.startswith("/") and self.redraft(chat["id"], reply_to, text):
            return
        if not text:
            return
        cmd, _, rest = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        if cmd in ("/start", "/help"):
            self.send(chat["id"], HELP)
        elif cmd == "/remember" or text.lower().startswith("remember "):
            note = rest if cmd == "/remember" else text[len("remember "):]
            self.remember(chat["id"], note)
        elif m.get("forward_origin") or m.get("forward_date"):
            self.remember(chat["id"], f"Forwarded: {text}")
        elif cmd == "/search":
            self.search(chat["id"], rest)
        elif cmd == "/today":
            self.today(chat["id"])
        elif cmd == "/promises":
            self.promises(chat["id"])
        elif cmd == "/forget":
            self.ask_forget(chat["id"], rest)
        elif cmd == "/status":
            self.status(chat["id"])
        elif cmd == "/resources":
            import resources
            try:
                hours = float(rest.strip() or 24)
            except ValueError:
                hours = 24
            self.send(chat["id"], "\n".join(resources.lines(resources.report(min(max(hours, 1), 24 * 30)))))
        elif cmd in M6_COMMANDS:
            threading.Thread(target=self.m6_command, args=(chat["id"], cmd, rest.strip()), daemon=True).start()
        elif cmd in M5_COMMANDS or (cmd == "/brag" and rest.strip().lower().startswith("review")) or \
                (cmd == "/joining" and (rest.strip() in ("scan", "questions") or rest.strip().startswith("role "))):
            threading.Thread(target=self.m5_command, args=(chat["id"], cmd, rest.strip()), daemon=True).start()
        elif cmd in ("/who", "/people", "/crm", "/star", "/ideas", "/brag", "/howto"):
            self.brain_command(chat["id"], cmd, rest.strip())
        elif cmd == "/exam":
            self.exam_command(chat["id"], rest.strip())
        elif cmd in ("/here", "/where", "/remind", "/money", "/subs"):
            self.timeline_command(chat["id"], cmd, rest.strip())
        elif cmd in ("/lab", "/ddp", "/learn", "/radar", "/interview", "/board", "/build", "/builds", "/joining"):
            threading.Thread(target=self.life_command, args=(chat["id"], cmd, rest.strip()), daemon=True).start()
        else:
            threading.Thread(target=self.answer, args=(chat["id"], text), daemon=True).start()

    def try_pair(self, chat, user, text):
        code = read_secret("telegram_pair_code")
        parts = text.split()
        if len(parts) != 2 or parts[0].lower() != "/pair" or not code or self.bad_codes >= 10:
            return
        if secrets.compare_digest(parts[1].upper(), code) and chat.get("type") == "private":
            write_secret("telegram_owner", str(user["id"]))
            (SECRETS / "telegram_pair_code").unlink(missing_ok=True)
            self.owner = str(user["id"])
            log(f"paired with Telegram user {self.owner}")
            self.send(chat["id"], "Paired. I'll only ever answer you.\n\n" + HELP)
        else:
            self.bad_codes += 1
            log(f"wrong pairing code ({self.bad_codes}/10)")

    # ------------------------------------------------------------------ actions
    def remember(self, chat, note):
        note = note.strip()
        if not note:
            return self.send(chat, "What should I remember? /remember TEXT")
        mem = self.memory()
        mem.add_note(note[:4000], now_ms(), source="note-telegram")
        mem.close()
        self.send(chat, "Saved.")

    def save_memo(self, chat, file_id):
        data = self.tg.download(file_id)
        stem = f"{now_ms()}_telegram"
        temp = self.home / "memos" / f".{stem}.part"
        temp.write_bytes(data)
        os.replace(temp, self.home / "memos" / f"{stem}.ogg")
        self.memos[stem] = chat
        self.send(chat, "Got it. I'll send you the words once the Pi has written them down.")

    def answer(self, chat, question):
        from ask import answer
        try:
            self.tg.call("sendChatAction", chat_id=int(chat), action="typing")
        except Exception:  # noqa: BLE001
            pass
        mem = self.memory()
        try:
            result = answer(mem, question, self.cfg)
        finally:
            mem.close()
        out = [result["answer"]]
        for c in result["citations"][:4]:
            who = {"me": "you", "other": "someone"}.get(c["speaker"], "note") if c["source"] == "audio" else "note"
            out.append(f"• {c['time']} — {who}: {c['text'][:160]}")
        self.send(chat, "\n".join(out))

    def search(self, chat, words):
        mem = self.memory()
        rows = mem.search(words, limit=8)
        mem.close()
        if not rows:
            return self.send(chat, "Nothing matches.")
        self.send(chat, "\n".join(f"• {stamp(r['start_ms'], self.cfg)} — "
                                  f"{'you' if r['speaker'] == 'me' else 'someone'}: {r['text'][:200]}" for r in rows))

    def today(self, chat):
        from datetime import datetime
        from common import tz
        start = datetime.now(tz(self.cfg)).replace(hour=0, minute=0, second=0, microsecond=0)
        mem = self.memory()
        convs = mem.conversations(since_ms=int(start.timestamp() * 1000))
        mem.close()
        if not convs:
            return self.send(chat, "No conversations kept today yet.")
        self.send(chat, "\n".join(f"• {stamp(c['start_ms'], self.cfg)[-5:]} {c.get('title') or 'conversation'}"
                                  + (f" — {c['summary']}" if c.get("summary") else "") for c in reversed(convs)))

    def promises(self, chat):
        mem = self.memory()
        rows = mem.open_promises()
        mem.close()
        self.send(chat, "\n".join(f"• {p['statement']}" + (f" (due {stamp(p['due_ms'], self.cfg)})"
                                                           if p.get("due_ms") else "") for p in rows)
                  or "No open promises.")

    def ask_forget(self, chat, arg):
        if not arg.strip().isdigit() or not 0 < int(arg) <= 1440:
            return self.send(chat, "Usage: /forget N   (minutes, 1 to 1440)")
        n = int(arg)
        self.send(chat, f"Delete everything from the last {n} minutes, audio and transcripts?",
                  reply_markup={"inline_keyboard": [[{"text": f"Delete {n} min", "callback_data": f"fg:{n}"},
                                                     {"text": "Cancel", "callback_data": "fg:0"}]]})

    def forget(self, minutes):
        import re as _re
        to_ms = now_ms() + 60_000
        from_ms = to_ms - minutes * 60_000 - 60_000
        mem = self.memory()
        n, paths = mem.forget(from_ms, to_ms)
        mem.close()
        for folder in ("inbox", "pending"):
            for f in (self.home / folder).glob("*.aac"):
                m = _re.match(r"(\d{10,16})_(\d{1,9})$", f.stem)
                if m and int(m.group(1)) < to_ms and int(m.group(1)) + int(m.group(2)) >= from_ms:
                    paths.append(str(f))
        for p in paths:
            Path(p).unlink(missing_ok=True)
        return n, len(paths)

    def status(self, chat):
        self.send(chat, describe(self.home, self.cfg))

    def save_document(self, chat, doc, caption=""):
        """Where a file goes depends on its caption: "paper" (paper library), "lab" or "data" (DDP lab
        log), "accenture", "hr", "offer" or "joining" (joining checklist); anything else: your library."""
        import library
        import tempfile
        if doc.get("file_size", 0) > 20_000_000:
            return self.send(chat, "That file is over Telegram's 20 MB bot limit; share it from the app instead.")
        data = self.tg.download(doc["file_id"])
        name = re.sub(r"[^\w.\- ]+", "_", doc.get("file_name") or "document")[:120]
        word = (caption.strip().split() or [""])[0].lower().strip(":")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / name
            path.write_bytes(data)
            mem = self.memory()
            try:
                if word in ("lab", "data"):
                    return self.send(chat, self._lab_file(mem, path, name, caption))
                if word == "paper":
                    return self.send(chat, self._paper_pdf(mem, path, name, caption))
                collection = "accenture" if word in ("accenture", "hr", "offer", "joining") else None
                did = library.add_file(mem, path, name, collection=collection)
                pages = mem.db.execute("SELECT pages FROM documents WHERE id=?", (did,)).fetchone()[0]
            finally:
                mem.close()
        self.send(chat, f"Saved {name} to your library ({pages} page{'s' if pages != 1 else ''}). Ask me about it any time.")
        if collection:
            self.m5_command(chat, "/joining", "scan")

    def save_photo(self, chat, photo, caption=""):
        import library
        import tempfile
        data = self.tg.download(photo["file_id"])
        word = (caption.strip().split() or [""])[0].lower().strip(":")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / f"photo-{time.strftime('%Y%m%d-%H%M%S')}.jpg"
            path.write_bytes(data)
            mem = self.memory()
            try:
                if word in ("lab", "data"):
                    return self.send(chat, self._lab_file(mem, path, path.name, caption))
                library.add_file(mem, path, path.name)
            finally:
                mem.close()
        self.send(chat, "Saved the photo to your library" + (" (its text is searchable)." if shutil.which("tesseract")
                                                             else "."))

    def _lab_file(self, mem, path, name, caption):
        import ddp
        f = ddp.attach_file(ddp.ensure(mem), path, name, caption)
        where = {"photo": "a lab photo", "data": "a data file (also in ddp/data for /analyse)", "file": "a lab file"}
        return f"Saved as {where[f['kind']]}, linked to lab entry {f['entry_id']}."

    def _paper_pdf(self, mem, path, name, caption):
        import papers
        papers.ensure(mem)
        p, did = papers.add_pdf(mem, path, name)
        if not p:
            kind, ident = papers.identify(caption)
            if kind:
                try:
                    p, _ = papers.add(mem, caption, fetch_pdf=False)
                    with mem.db:
                        mem.db.execute("UPDATE papers SET doc_id=? WHERE id=?", (did, p["id"]))
                except (ValueError, OSError) as e:
                    return f"Saved the PDF, but couldn't look up {ident}: {e}"
        if not p:
            return "Saved the PDF to your library, but found no DOI in it. Send /paper DOI to add its details."
        return f"Added [{p['key']}] {papers.ieee(p)}\nIts pages are searchable; /cite {p['id']} to cite it."

    def save_link(self, chat, url):
        import library
        mem = self.memory()
        try:
            did = library.add_link(mem, url)
            title = mem.db.execute("SELECT title FROM documents WHERE id=?", (did,)).fetchone()[0]
            self.send(chat, f"Saved to your library: {title}")
        except (ValueError, OSError) as e:
            self.send(chat, f"Couldn't save that link: {e}")
        finally:
            mem.close()

    def timeline_command(self, chat, cmd, arg):
        import timeline
        from datetime import datetime
        from common import tz
        mem = timeline.ensure(self.memory())
        try:
            if cmd == "/here":
                if not arg:
                    return self.send(chat, "Name this place: /here NAME")
                try:
                    timeline.name_place(mem, arg)
                except ValueError as e:
                    return self.send(chat, f"{e}. Is OwnTracks sending your location to the Pi?")
                return self.send(chat, f"Named this place \"{arg}\".")
            if cmd == "/where":
                place, visit = timeline.last_visit(mem, arg) if arg else (None, None)
                if not place:
                    return self.send(chat, "Which place? /where NAME (name places with /here).")
                if not visit:
                    return self.send(chat, f"No visit to {place['name']} recorded yet.")
                mins = (visit["end_ms"] - visit["start_ms"]) // 60_000
                return self.send(chat, f"Last at {place['name']}: {stamp(visit['start_ms'], self.cfg)}, for {mins} min.")
            if cmd == "/remind":
                m = re.match(r"(?i)at\s+(.+?)\s*:\s*(.+)", arg)
                if not m:
                    return self.send(chat, "Usage: /remind at PLACE: TEXT")
                try:
                    place = timeline.remind_at(mem, m.group(1), m.group(2))
                except ValueError as e:
                    return self.send(chat, str(e))
                return self.send(chat, f"I'll remind you when you get to {place['name']}.")
            if cmd == "/money":
                month = arg or datetime.now(tz(self.cfg)).strftime("%Y-%m")
                y, mo = map(int, month.split("-"))
                lo = int(datetime(y, mo, 1, tzinfo=tz(self.cfg)).timestamp() * 1000)
                hi = int(datetime(y + (mo == 12), mo % 12 + 1, 1, tzinfo=tz(self.cfg)).timestamp() * 1000)
                s = timeline.money_summary(mem, lo, hi)
                if not s["count"]:
                    return self.send(chat, f"No bank messages recorded for {month}.")
                out = [f"{month}: spent ₹{s['spent']:,.0f}, received ₹{s['received']:,.0f} ({s['count']} transactions)"]
                out += [f"• {k}: ₹{v:,.0f}" for k, v in list(s["by_category"].items())[:8]]
                out += ["Top payees:"] + [f"• {k}: ₹{v:,.0f}" for k, v in s["top_payees"][:5]]
                return self.send(chat, "\n".join(out))
            if cmd == "/subs":
                subs = timeline.subscriptions(mem)
                return self.send(chat, "\n".join(f"• {s['payee']}: ₹{s['amount']:,.0f} every ~{s['every_days']} days"
                                                  for s in subs) or "No repeating payments found yet.")
        finally:
            mem.close()

    def edit(self, chat, message_id, text, buttons=None):
        extra = {"reply_markup": {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]}} \
            if buttons else {"reply_markup": {"inline_keyboard": []}}
        try:
            self.tg.call("editMessageText", chat_id=int(chat), message_id=int(message_id), text=text[:4000], **extra)
        except Exception as e:  # noqa: BLE001 - an old message can't always be edited
            log("edit:", e)

    def sender(self, chat):
        """A send function for the hands: text plus optional buttons, returning the message id."""
        def send(text, buttons=None):
            extra = {"reply_markup": {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in buttons]]}} \
                if buttons else {}
            return self.send(chat, text, **extra).get("message_id")
        return send

    def hand_decision(self, q, aid, decision):
        import hands
        msg = q.get("message") or {}
        mem = hands.ensure(self.memory())
        try:
            reply, text = hands.decide(mem, aid, decision)
            a = hands.get(mem, aid)
        finally:
            mem.close()
        if text and msg.get("message_id"):
            buttons = [("Undo", f"ha:{aid}:undo")] if a and a["status"] == "scheduled" else None
            self.edit(msg["chat"]["id"], msg["message_id"], text, buttons)
        return reply

    def redraft(self, chat, message_id, text):
        """A reply to a mail draft's message replaces the draft with your wording."""
        import hands
        import mailhand
        mem = hands.ensure(self.memory())
        try:
            row = mem.db.execute("SELECT id FROM hand_actions WHERE message_id=? AND kind='mail.send'",
                                 (message_id,)).fetchone()
            a = mailhand.redraft(mailhand.ensure(mem), row[0], text) if row else None
        finally:
            mem.close()
        if not a:
            return False
        self.edit(chat, message_id, f"✋ {a['title']}\n\n{a['preview']}",
                  [("Allow", f"ha:{a['id']}:allow"), ("Deny", f"ha:{a['id']}:deny"), ("Later", f"ha:{a['id']}:later")])
        self.send(chat, "Draft updated with your wording. Tap Allow on it to send.")
        return True

    def rule_decision(self, msg, pid, decision):
        import hands
        import rules
        mem = rules.ensure(self.memory())
        try:
            pending = hands._state(mem, f"rule_pending:{pid}")
            if not pending:
                return "That rule is gone."
            hands._set_state(mem, f"rule_pending:{pid}", None)
            if decision != "save":
                text, reply = "Rule not saved.", "Cancelled."
            else:
                rid = rules.add(mem, pending["text"], pending["rule"])
                text = (f"Rule {rid} saved: {pending['rule'].get('summary') or pending['text']}\n"
                        f"For its first {hands.DRY_RUN_DAYS} days it only says what it would have done (evening digest).")
                reply = "Saved."
        finally:
            mem.close()
        if msg.get("message_id"):
            self.edit(msg["chat"]["id"], msg["message_id"], text)
        return reply

    def m6_command(self, chat, cmd, arg):
        import calhand
        import devices
        import everyday
        import hands
        import rules
        import workhands
        mem = self.memory()
        for mod in (hands, everyday, calhand, devices, rules, workhands):
            mod.ensure(mem)
        send = self.sender(chat)
        try:
            if cmd == "/hands":
                import handsd
                return self.send(chat, handsd.status(mem) + "\n\n/trust HAND 1-4 · /stop pauses every hand · /go resumes")
            if cmd == "/stop":
                hands.stop(mem)
                return self.send(chat, "⏸ Every hand is paused. Nothing will be sent, booked or run until /go.")
            if cmd == "/go":
                held = hands.go(mem)
                self.send(chat, "▶️ Hands resumed." + (f" {len(held)} action(s) were held while paused:" if held else ""))
                for a in held:
                    with mem.db:
                        mem.db.execute("UPDATE hand_actions SET status='asked' WHERE id=?", (a["id"],))
                    send(f"✋ {a['title']}\n\n{a['preview']}",
                         [("Allow", f"ha:{a['id']}:allow"), ("Deny", f"ha:{a['id']}:deny"), ("Later", f"ha:{a['id']}:later")])
                return
            if cmd == "/trust":
                parts = arg.split()
                if len(parts) != 2 or not parts[1].isdigit():
                    return self.send(chat, "/trust HAND LEVEL, e.g. /trust calendar 4. Levels: " +
                                     ", ".join(f"{k} {v}" for k, v in hands.LEVELS.items()))
                level = hands.set_trust(mem, parts[0], int(parts[1]))
                return self.send(chat, f"{parts[0]} is now at level {level}: {hands.LEVELS[level]}.")
            if cmd == "/waiting":
                mine, theirs = everyday.promises(mem)
                out = ["Waiting on others:"] + [f"• {p['by']}: {p['statement']}" + (f" (due {stamp(p['due_ms'], self.cfg)[:10]})"
                                                                              if p.get("due_ms") else "") for p in theirs[:15]]
                out += ["Your promises:"] + [f"• {p['statement']}" + (f" (due {stamp(p['due_ms'], self.cfg)[:10]})"
                                                                     if p.get("due_ms") else "") for p in mine[:15]]
                return self.send(chat, "\n".join(out))
            if cmd == "/keep":
                m = re.match(r"(.+?)\s+(\d+)\s*d?\w*$", arg)
                if not m:
                    return self.send(chat, "/keep NAME DAYS, e.g. /keep Prof Pandhare 14")
                everyday.set_cadence(mem, m.group(1), int(m.group(2)))
                return self.send(chat, f"I'll remind you when it's been {m.group(2)} days since you talked to {m.group(1)}.")
            if cmd == "/birthday":
                m = re.match(r"(.+?)\s+(\d{1,2}[-/.]\d{1,2})$", arg)
                if not m:
                    return self.send(chat, "/birthday NAME DD-MM")
                everyday.set_birthday(mem, m.group(1), m.group(2))
                return self.send(chat, f"Saved. I'll tell you the day before and on the day.")
            if cmd == "/owe":
                m = re.match(r"settle\s+(\d+)", arg)
                if m:
                    return self.send(chat, "Settled." if everyday.owe_settle(mem, int(m.group(1))) else "No such entry.")
                m = re.match(r"(.+?)\s+(-?\d+(?:\.\d+)?)\s*(.*)$", arg)
                if m:
                    everyday.owe_add(mem, m.group(1), float(m.group(2)), m.group(3))
                b = everyday.balances(mem)
                lines = [f"• {who} owes you ₹{v:g}" if v > 0 else f"• you owe {who} ₹{-v:g}" for who, v in b.items()]
                return self.send(chat, "\n".join(lines) or "Nobody owes anybody. /owe NAME AMOUNT [for what] "
                                                          "(negative if you owe them)")
            if cmd == "/upi":
                m = re.match(r"(.+?)\s+(\d+(?:\.\d+)?)\s+(\S+@\S+)\s*(.*)$", arg)
                if not m:
                    return self.send(chat, "/upi NAME AMOUNT UPI-ID [note]: a link you open to pay in your own app.")
                link = everyday.upi_link(m.group(3), m.group(1), m.group(2), m.group(4))
                return self.send(chat, f"Tap to open your UPI app; you check and pay there (Jarvis never pays):\n{link}")
            if cmd == "/list":
                m = re.match(r"add\s+(\w+)\s*:\s*(.+)$", arg)
                if m:
                    everyday.list_add(mem, m.group(1), m.group(2))
                items = everyday.list_items(mem, None if m or not arg else arg.split()[0])
                return self.send(chat, "\n".join(f"{i['id']}. [{i['list']}] {i['item']}" for i in items) or
                                 "Lists are empty. /list add shopping: milk")
            if cmd == "/got":
                return self.send(chat, "Ticked." if arg.isdigit() and everyday.list_done(mem, int(arg)) else "/got N")
            if cmd == "/research":
                if not arg:
                    return self.send(chat, "/research TOPIC")
                self.send(chat, "Researching; this takes a few minutes…")
                did, report = workhands.research(mem, arg, self.cfg)
                return self.send(chat, report[:3900])
            if cmd == "/draft":
                if not arg:
                    return self.send(chat, "/draft WHAT, e.g. /draft an expense claim for the Pune conference trip")
                self.send(chat, "Drafting from your memory…")
                path = workhands.draft(mem, arg, self.cfg)
                return self.send_file(chat, path, "A draft from your memory: check every [TODO] and number.")
            if cmd == "/code":
                name, _, task = arg.partition(":")
                if not task.strip():
                    return self.send(chat, "/code FOLDER: TASK (folders in config.json \"code_folders\")")
                self.send(chat, "Working on a copy of the folder; I'll show you the change before it touches yours…")
                r = workhands.code_job(mem, name.strip(), task.strip(), self.cfg, send=send)
                if not r["diff"]:
                    return self.send(chat, f"No change made. {r['note'][:1500]}")
                return
            if cmd == "/watchpage":
                url, _, cond = arg.partition("|")
                if not cond.strip():
                    rows = workhands.watches(mem)
                    return self.send(chat, "\n".join(f"{w['id']}. {w['condition']} — {w['url']}" +
                                                     (" ✅ met" if w["met"] else "") for w in rows) or
                                     "/watchpage URL | CONDITION, e.g. /watchpage https://… | the price is under ₹3000")
                wid = workhands.watch_add(mem, url.strip(), cond.strip())
                return self.send(chat, f"Watching ({wid}). I check every 6 hours and tell you when it's true.")
            if cmd == "/unwatch":
                return self.send(chat, "Removed." if arg.isdigit() and workhands.watch_remove(mem, int(arg)) else "/unwatch N")
            if cmd == "/rule":
                if not arg:
                    return self.send(chat, "/rule WHAT, e.g. /rule file every Swiggy payment as food")
                rule = rules.parse(arg, self.cfg)
                pid = str(int(time.time() * 1000))
                hands._set_state(mem, f"rule_pending:{pid}", {"text": arg, "rule": rule})
                return send(f"New rule: {rule.get('summary') or arg}\nWhen: {rule['trigger']} {json.dumps(rule.get('when'))}\n"
                            f"Then: {rule['action']} {json.dumps(rule.get('params'))}",
                            [("Save", f"rl:{pid}:save"), ("Cancel", f"rl:{pid}:cancel")])
            if cmd == "/rules":
                rows = rules.rules(mem)
                return self.send(chat, "\n".join(f"{r['id']}. {r['text']}" + (" (dry run)" if r["dry_run"] else "") +
                                                 ("" if r["enabled"] else " [off]") + f" — ran {r['runs']}×" for r in rows)
                                 or "No rules yet. /rule WHAT")
            if cmd == "/unrule":
                return self.send(chat, "Rule off." if arg.isdigit() and rules.disable(mem, int(arg)) else "/unrule N")
            if cmd == "/mail":
                import mailhand
                r = mailhand.triage(mailhand.ensure(mem), self.cfg, send=send)
                if r is None:
                    return self.send(chat, "No mail account yet: put it in ~/.config/jarvis/mail.env (see mailhand.py).")
                return self.send(chat, "No new mail." if not r.get("new") else "Done.")
            if cmd == "/unsubscribe":
                import mailhand
                rows = mailhand.unsubscribe_list(mailhand.ensure(mem))
                return self.send(chat, "\n".join(f"• {r['sender']} ({r['count']}): {r['link']}" for r in rows) or
                                 "No newsletters with an unsubscribe link yet.")
            if cmd == "/cal":
                m = re.match(r"add\s+(.+?)\s+at\s+(\d{4}-\d{2}-\d{2}[ T]\d{1,2}:\d{2})(?:\s+for\s+(\d+)\s*(m|min|h)\w*)?"
                             r"(?:\s+(?:at|in)\s+(.+))?$", arg)
                if m:
                    start = calhand.parse_when(m.group(2).replace("T", " "), self.cfg)
                    mins = int(m.group(3) or 60) * (60 if (m.group(4) or "m").startswith("h") else 1)
                    eid = calhand.add(mem, m.group(1), start, start + mins * 60_000, m.group(5) or "")
                    return self.send(chat, f"Added: {m.group(1)} ({calhand.describe(calhand.get(mem, eid), self.cfg)}).")
                ev = calhand.upcoming(mem, 7)
                return self.send(chat, "\n".join(f"• {calhand.describe(e, self.cfg)}: {e['title']}" for e in ev) or
                                 "Nothing in the next 7 days. /cal add TITLE at YYYY-MM-DD HH:MM [for 90m] [at PLACE]")
            if cmd == "/plan":
                m = re.match(r"(.+?)\s+(\d+(?:\.\d+)?)\s*(h|hr|hours?|m|min)\w*(?:\s+by\s+(\d{4}-\d{2}-\d{2}))?$", arg)
                if not m:
                    return self.send(chat, "/plan TASK 2h [by YYYY-MM-DD]")
                mins = int(float(m.group(2)) * (60 if m.group(3).startswith("h") else 1))
                by = calhand.parse_when(m.group(4) + " 23:59", self.cfg) if m.group(4) else None
                a = calhand.plan(mem, m.group(1), mins, by, self.cfg, send=send)
                return None if a else self.send(chat, "No free slot that long before then.")
            if cmd in ("/alarm", "/timer", "/navigate", "/dnd"):
                a = devices.phone_request(mem, f"{cmd[1:]} {arg}")
                return self.send(chat, f"{'📲' if a['status'] == 'done' else '⚠️'} {a['title']}: {a.get('result') or a['status']}")
            if cmd == "/laptop":
                folder, _, task = arg.partition(":")
                if not task.strip():
                    return self.send(chat, "/laptop FOLDER: TASK (folders you allowed in the laptop companion)")
                devices.laptop_request(mem, folder.strip(), task.strip(), send=send)
                return
        except hands.NeverError as e:
            self.send(chat, f"⛔ {e}")
        except (ValueError, LLMError) as e:
            self.send(chat, str(e))
        finally:
            mem.close()

    def send_file(self, chat, path, caption="", photo=False):
        try:
            self.tg.send_file(chat, path, caption, photo=photo)
        except Exception as e:  # noqa: BLE001 - say where it is instead
            self.send(chat, f"{caption}\n(couldn't upload {Path(path).name}: {e}; it's at {path})")

    def m5_command(self, chat, cmd, arg):
        import ddp
        import life
        import papers
        mem = ddp.ensure(papers.ensure(self.memory()))
        try:
            if cmd == "/paper":
                if not arg:
                    return self.send(chat, "/paper DOI, arXiv id or link; /paper sN adds one the watch found.")
                if re.fullmatch(r"s\d+", arg):
                    item = papers.seen_item(mem, int(arg[1:]))
                    if not item or not item["ident"]:
                        return self.send(chat, "I don't have that suggestion, or it has no DOI or arXiv id.")
                    arg = item["ident"]
                p, new = papers.add(mem, arg)
                pdf = " Its PDF is in your library." if p.get("doc_id") else " Send its PDF with caption \"paper\" to search its pages."
                return self.send(chat, f"{'Added' if new else 'Already have'} [{p['key']}] (#{p['id']}) {papers.ieee(p)}" +
                                 (pdf if new else ""))
            if cmd == "/papers":
                status = arg if arg in papers.STATUSES else None
                rows = papers.papers(mem, "" if status else arg, status)
                if not rows:
                    return self.send(chat, "No papers yet. /paper DOI, or send a PDF with caption \"paper\".")
                return self.send(chat, "\n".join(f"#{p['id']} [{p['status']}] {p['title'][:90]} ({p['year']}) [{p['key']}]"
                                                 for p in rows[:30]))
            if cmd in ("/read", "/reading", "/toread"):
                status = {"/read": "read", "/reading": "reading", "/toread": "to read"}[cmd]
                n = papers.set_status(mem, arg, status) if arg else 0
                return self.send(chat, f"Marked {status}." if n else f"Which paper? {cmd} N (from /papers)")
            if cmd == "/pnote":
                pid, _, text = arg.partition(" ")
                return self.send(chat, "Note added." if text and papers.add_note(mem, pid, text) else "/pnote N your note")
            if cmd == "/cite":
                parts = arg.split()
                style = parts[-1].lower() if parts and parts[-1].lower() in papers.STYLES else "ieee"
                ids = [x for x in parts if x.lower() not in papers.STYLES]
                out = papers.cite(mem, ids, style) if ids else []
                return self.send(chat, "\n\n".join(out) if out else "/cite N [N ...] [ieee|apa|bibtex]")
            if cmd == "/bib":
                path = ddp.folder("thesis") / "library.bib"
                path.write_text(papers.bib_file(mem), encoding="utf-8")
                return self.send_file(chat, path, f"All {len(papers.papers(mem, limit=10_000))} papers as BibTeX.")
            if cmd == "/watch":
                if arg.startswith("add "):
                    papers.add_topic(mem, arg[4:])
                    return self.send(chat, "Watching it. New papers arrive in your morning brief.")
                if arg.startswith("remove "):
                    return self.send(chat, "Removed." if papers.remove_topic(mem, arg[7:]) else "Not on the list.")
                t = papers.topics(mem)
                return self.send(chat, ("Watching:\n" + "\n".join(f"• {x}" for x in t)) if t else
                                 "No topics. /watch add visual SLAM for warehouse robots")
            if cmd == "/analyse":
                if arg.startswith("set "):
                    ddp.set_analysis_cmd(arg[4:])
                    self.cfg = config()
                    return self.send(chat, f"Analysis command set. It runs in {ddp.folder('analysis')}; data files you "
                                           f"send with caption \"data\" land in {ddp.folder('data')}.")
                self.send(chat, "Running your analysis…")
                r = ddp.run_analysis(mem, self.cfg)
                head = ("✅ " if r["ok"] else "❌ ") + (r["summary"] or r["stdout"][-1500:] or "no output")
                self.send(chat, head)
                for f in r["figures"][:6]:
                    self.send_file(chat, f, Path(f).name, photo=f.lower().endswith((".png", ".jpg")))
                return
            if cmd == "/thesis":
                if arg.startswith("outline "):
                    ddp.set_outline(mem, arg[8:].split("|"))
                lines = [ddp.countdown_line(self.cfg) or "Set the DDP dates in config.json (ddp.report_day, ddp.talk_day)."]
                for c in ddp.chapters(mem):
                    lines.append(f"{c['n']}. {c['title']}" + (f" — draft {stamp(c['updated_ms'], self.cfg)[:10]}"
                                                                 if c.get("updated_ms") else ""))
                lines.append("/chapter N drafts one from your lab log, papers and notes. /thesis outline A | B | C")
                return self.send(chat, "\n".join(lines))
            if cmd == "/chapter":
                if not arg.isdigit():
                    return self.send(chat, "/chapter N (from /thesis)")
                self.send(chat, "Assembling the draft from your notes; this takes a minute or two…")
                r = ddp.draft_chapter(mem, int(arg), self.cfg)
                todo = ("\nStill missing: " + "; ".join(map(str, r["todo"][:6]))) if r["todo"] else ""
                self.send_file(chat, r["path"], f"Chapter {r['n']}: {r['title']}, {r['words']} words, "
                                                f"{len(r['cited'])} papers cited. A draft from your notes: rewrite it in your words.")
                self.send_file(chat, ddp.folder("thesis") / "references.bib", "references.bib for the cited papers.")
                return self.send(chat, todo.strip()) if todo else None
            if cmd == "/cert":
                if arg.startswith("add "):
                    m = re.match(r"add (.+?)(?: by (\d{4}-\d{2}-\d{2}))?$", arg)
                    life.cert_add(mem, m.group(1), m.group(2))
                elif arg.startswith("done ") and arg[5:].strip().isdigit():
                    life.cert_done(mem, int(arg[5:]))
                rows = life.certs(mem)
                return self.send(chat, "\n".join(f"{'✓' if c['done_day'] else '○'} {c['id']}. {c['name']}" +
                                                 (f" (target {c['target_day']})" if c["target_day"] and not c["done_day"] else "")
                                                 for c in rows) or "No certifications. /cert add NAME by YYYY-MM-DD")
            if cmd == "/brag":
                m = re.search(r"(\d{4}-\d{2}-\d{2})", arg)
                since = m.group(1) if m else time.strftime("%Y-%m-%d", time.localtime(time.time() - 183 * 86400))
                review = life.brag_review(mem, since, self.cfg)
                return self.send(chat, review or "Your brag document is empty so far. /brag TEXT or a voice note starting \"brag\".")
            if cmd == "/joining":
                if arg == "scan":
                    r = life.joining_scan(mem, self.cfg)
                    if not r:
                        return self.send(chat, "No new joining documents. Send your offer letter or HR mail as a file "
                                               "with caption \"accenture\".")
                    extra = f" Joining date: {r['joining_date']}." if r["joining_date"] else ""
                    return self.send(chat, f"Read {r['docs']} document(s): added {len(r['added'])} item(s) to your "
                                           f"checklist.{extra} /joining to see it.")
                if arg == "questions":
                    q = life.first_questions(mem, self.cfg)
                    out = []
                    for who in ("manager", "buddy", "hr"):
                        if q.get(who):
                            out.append({"manager": "Your manager", "buddy": "Your buddy", "hr": "HR"}[who] + ":")
                            out += [f"• {x}" for x in q[who]]
                    return self.send(chat, "\n".join(out) or "No questions came back; try again.")
                if arg.startswith("role "):
                    life.kv_set(mem, "accenture_role", arg[5:].strip())
                    return self.send(chat, "Role saved. /learn path makes a learning path for it.")
        except LLMError as e:
            self.send(chat, f"The model didn't answer: {e}")
        except (ValueError, OSError) as e:
            self.send(chat, str(e))
        finally:
            mem.close()

    def answer_drill(self, chat, message_id, text):
        import life
        mem = life.ensure(self.memory())
        try:
            row = mem.db.execute("SELECT id FROM learn_items WHERE message_id=?", (message_id,)).fetchone()
            if not row:
                return False
            r = life.answer_drill(mem, row["id"], text, self.cfg)
        finally:
            mem.close()
        self.send(chat, f"{'✅' if r['grade'] >= 4 else '🟡' if r['grade'] >= 3 else '❌'} {r['grade']}/5. {r['feedback']}\n\n"
                        f"Model answer: {r['model']}\nNext review in {r['next_in_days']} day(s).")
        return True

    def life_command(self, chat, cmd, arg):
        import brief
        import life
        mem = life.ensure(self.memory())
        try:
            if cmd == "/lab":
                if not arg:
                    rows = life.lab_entries(mem, now_ms() - 7 * 86_400_000)
                    return self.send(chat, "\n".join(f"• {stamp(r['ts_ms'], self.cfg)} {r['text']}" for r in rows)
                                     or "No lab entries this week. /lab TEXT or a voice note starting with \"lab\".")
                life.lab_entry(mem, arg, source="telegram")
                return self.send(chat, "Added to your lab journal.")
            if cmd == "/ddp":
                draft = life.ddp_weekly(mem, self.cfg)
                return self.send(chat, f"Subject: {draft['subject']}\n\n{draft['body']}" if draft
                                 else "No lab entries in the last 7 days to draft from.")
            if cmd == "/learn":
                if arg.startswith("path"):
                    path = life.learning_path(mem, self.cfg, make=arg.strip() == "path new" or not life.kv_get(mem, "learning_path"))
                    out = [f"Week {w.get('week')}: {w.get('goal')} — {w.get('exercise', '')}" for w in path.get("weeks") or []]
                    out += ["Certifications worth it:"] + [f"• {c.get('name')}: {c.get('why')}" for c in path.get("certifications") or []]
                    return self.send(chat, "\n".join(out) + "\n\nDrills now follow this path. /cert add NAME by YYYY-MM-DD to track one.")
                if arg.startswith("topics"):
                    extra = arg[6:].strip()
                    if extra.startswith("add "):
                        life.set_topics(mem, life.topics(mem) + [extra[4:]])
                    return self.send(chat, "Topics:\n" + "\n".join(f"• {t}" for t in life.topics(mem)))
                brief.drill(mem, self.cfg, out=lambda text, buttons=None: self.send(chat, text)["message_id"])
                return
            if cmd == "/radar":
                topics = life.kv_get(mem, "radar_topics", [])
                if arg.startswith("add "):
                    life.kv_set(mem, "radar_topics", topics + [arg[4:].strip()])
                    return self.send(chat, f"Added. I research one topic each night ({len(topics) + 1} in turn).")
                if arg.startswith("remove "):
                    life.kv_set(mem, "radar_topics", [t for t in topics if t.lower() != arg[7:].strip().lower()])
                    return self.send(chat, "Removed.")
                if arg.startswith("now "):
                    import research
                    self.send(chat, "Researching now; this takes a few minutes…")
                    did = research.radar(mem, self.cfg, topic=arg[4:].strip())
                    text = mem.db.execute("SELECT text FROM library_chunks WHERE doc_id=? ORDER BY id", (did,)).fetchall()
                    return self.send(chat, " ".join(r[0] for r in text)[:3800])
                return self.send(chat, "Radar topics:\n" + "\n".join(f"• {t}" for t in topics) if topics
                                 else "No radar topics. /radar add TOPIC")
            if cmd == "/interview":
                if arg.startswith("start"):
                    life.interview_start(mem, arg[5:].strip())
                    return self.send(chat, "Interview started. Ask for consent to record first. /interview stop when done.")
                if arg.startswith("stop"):
                    iid = life.interview_stop(mem)
                    return self.send(chat, "Stopped. I'll pull out pains, quotes and themes once it's transcribed."
                                     if iid else "No interview running.")
                return self.send(chat, "/interview start [NAME] · /interview stop · /board")
            if cmd == "/board":
                n, themes = life.problem_board(mem)
                if not n:
                    return self.send(chat, "No analysed interviews yet.")
                out = [f"Problem board ({n} interviews):"]
                for t in themes[:8]:
                    quote = next((q for q in t["quotes"] if q), "")
                    out.append(f"• {t['theme']} — {t['interviews']}/{n}" + (f': "{quote[:120]}"' if quote else ""))
                return self.send(chat, "\n".join(out))
            if cmd == "/build":
                if not arg:
                    return self.send(chat, "Describe the prototype: /build IDEA")
                life.queue_build(mem, arg)
                return self.send(chat, "Queued. It's built tonight; the private link arrives in your morning brief.")
            if cmd == "/builds":
                rows = life.builds(mem)
                return self.send(chat, "\n".join(f"• {b['slug']}: {b['status']}" + (f" → /p/{b['key']}/index.html"
                                                                                   if b["status"] == "ready" else "")
                                                  for b in rows[:10]) or "No prototypes yet. /build IDEA")
            if cmd == "/joining":
                if arg.startswith("add "):
                    life.joining_add(mem, arg[4:])
                elif arg.startswith("done ") and arg[5:].strip().isdigit():
                    life.joining_done(mem, int(arg[5:]))
                elif arg.startswith("date ") and re.fullmatch(r"\d{4}-\d{2}-\d{2}", arg[5:].strip()):
                    life.kv_set(mem, "joining_date", arg[5:].strip())
                j = life.joining_list(mem, self.cfg)
                head = f"Joining Accenture on {j['date']} ({j['days_left']} days)." if j["date"] else \
                    "Set the joining date: /joining date YYYY-MM-DD"
                items = [f"{'✓' if i['done'] else '○'} {i['id']}. {i['item']}" for i in j["items"]]
                return self.send(chat, "\n".join([head] + items + ["/joining add ITEM · /joining done N"]))
        except LLMError as e:
            self.send(chat, f"The model didn't answer: {e}")
        finally:
            mem.close()

    def exam_command(self, chat, arg):
        import exam
        if arg.lower().startswith("add "):
            q, sep, expect = arg[4:].partition("|")
            if not sep or not q.strip() or not expect.strip():
                return self.send(chat, "Usage: /exam add QUESTION | EXPECTED ANSWER")
            n = exam.add(q, expect)
            return self.send(chat, f"Added. The exam has {n} questions.")

        def run():
            self.send(chat, exam.report(*exam.run(cfg=self.cfg)))
        self.send(chat, "Running your memory exam…")
        threading.Thread(target=run, daemon=True).start()

    def brain_command(self, chat, cmd, arg):
        import brain
        from common import local
        mem = brain.ensure(self.memory())
        try:
            if cmd == "/who":
                p = brain.page(mem, arg) if arg else None
                if not p:
                    return self.send(chat, "Who? /who NAME" if not arg else f"Nobody called {arg} in memory yet.")
                out = [f"{p['name']}" + (f" — {p['role']}" if p.get("role") else "") + f" ({p['kind']})"]
                if p.get("last_seen_ms"):
                    out.append(f"Last talked: {stamp(p['last_seen_ms'], self.cfg)}")
                out += [f"• {f['statement']}" for f in p["facts"][:8]]
                out += [f"• Promise: {f['statement']}" for f in p["promises"]]
                if p["related"]:
                    out.append("Linked with: " + ", ".join(r["name"] for r in p["related"][:6]))
                return self.send(chat, "\n".join(out))
            if cmd in ("/people", "/crm"):
                roles = ["mentor", "investor", "co-founder", "cofounder", "customer", "founder", "advisor"]
                rows = brain.entities(mem, "person", arg or None) if cmd == "/people" else \
                    [r for r in brain.entities(mem, "person") if any(x in (r.get("role") or "").lower() for x in roles)]
                if not rows:
                    return self.send(chat, "Nobody yet." if cmd == "/people" else
                                     "No mentors, investors, co-founders or customers recorded yet.")
                out = []
                for r in rows[:30]:
                    p = brain.page(mem, r["name"])
                    due = f" · {len(p['promises'])} open" if p and p["promises"] else ""
                    seen = f" · {stamp(p['last_seen_ms'], self.cfg)[:-7]}" if p and p.get("last_seen_ms") else ""
                    out.append(f"• {r['name']}" + (f" ({r['role']})" if r.get("role") else "") + seen + due)
                return self.send(chat, "\n".join(out))
            if cmd == "/star":
                n = brain.star_recent(mem, float(arg) if arg.replace(".", "").isdigit() else 5)
                return self.send(chat, f"Starred {n} lines as important.")
            if cmd == "/ideas":
                rows = brain.ideas(mem)
                return self.send(chat, "\n".join(f"• ({r['mentions']}×) {r['text']}" for r in rows[:20])
                                 or "No ideas noted yet. Say them out loud and I'll catch them.")
            if cmd == "/brag":
                if arg:
                    brain.add_brag(mem, local(now_ms(), self.cfg).strftime("%Y-%m-%d"), arg, source="telegram")
                    return self.send(chat, "Added to your brag document.")
                since = local(now_ms() - 7 * 86_400_000, self.cfg).strftime("%Y-%m-%d")
                rows = brain.brag_entries(mem, since)
                return self.send(chat, "\n".join(f"• {r['day'][5:]} {r['text']}" for r in rows)
                                 or "No wins logged this week yet. /brag TEXT adds one.")
            if cmd == "/howto":
                rows = brain.procedures(mem, arg) if arg else brain.procedures(mem)
                return self.send(chat, "\n\n".join(f"{r['title']}:\n{r['steps']}" for r in rows[:3])
                                 or "No how-to on that yet.")
        finally:
            mem.close()

    # ------------------------------------------------------------------ buttons
    def on_callback(self, q):
        if not self.is_owner(q.get("from", {})):
            return  # only your own taps count
        data = q.get("data", "")
        msg = q.get("message") or {}
        reply = "Done."
        if data.startswith("fg:"):
            n = int(data[3:])
            if n:
                lines, audio = self.forget(n)
                reply = f"Deleted {lines} lines and {audio} audio files from the last {n} minutes."
            else:
                reply = "Cancelled."
        elif data.startswith("ap:"):
            _, rid, decision = data.split(":")
            reply = self.decide(rid, decision)
        elif data.startswith("ha:"):
            _, aid, decision = data.split(":")
            reply = self.hand_decision(q, int(aid), decision)
        elif data.startswith("rl:"):
            _, pid, decision = data.split(":")
            reply = self.rule_decision(msg, pid, decision)
        elif data.startswith("fb:"):
            import brain
            _, cid, vote = data.split(":")
            mem = brain.ensure(self.memory())
            brain.card_feedback(mem, int(cid), 1 if vote == "up" else -1)
            mem.close()
            reply = "Thanks, noted." if vote == "up" else "Got it, fewer like this."
        self.tg.call("answerCallbackQuery", callback_query_id=q["id"], text=reply[:190])
        if msg and not data.startswith(("ha:", "rl:")):   # hands and rules edit their own message (e.g. Undo)
            self.tg.call("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"],
                         text=(msg.get("text") or "") + f"\n\n→ {reply}")

    def decide(self, rid, decision):
        if not re.fullmatch(r"[0-9a-f]{16,32}", rid) or decision not in ("allow", "deny"):
            return "Not a valid request."
        req = self.home / "approvals" / f"{rid}.json"
        if not req.exists():
            return "Too late: that request has expired."
        out = self.home / "approvals" / f"{rid}.decision"
        temp = out.with_suffix(".tmp")
        temp.write_text(decision)
        os.replace(temp, out)
        return "Allowed." if decision == "allow" else "Denied."

    # ------------------------------------------------------------------ background checks
    def check_approvals(self):
        if not self.owner:
            return
        for req in sorted((self.home / "approvals").glob("*.json")):
            rid = req.stem
            if rid in self.approvals:
                continue
            try:
                info = json.loads(req.read_text())
            except ValueError:
                continue
            msg = self.send(self.owner, f"Approve? {info.get('where', 'A Pi chat')} wants to use "
                                        f"{info.get('tool', '?')}:\n{info.get('summary', '')}",
                            reply_markup={"inline_keyboard": [[{"text": "Allow", "callback_data": f"ap:{rid}:allow"},
                                                               {"text": "Deny", "callback_data": f"ap:{rid}:deny"}]]})
            self.approvals[rid] = msg["message_id"]
        for rid, mid in list(self.approvals.items()):
            if not (self.home / "approvals" / f"{rid}.json").exists():   # the hook finished or gave up
                del self.approvals[rid]

    def check_memos(self):
        for stem, chat in list(self.memos.items()):
            done = self.home / "memos" / "done" / f"{stem}.json"
            if done.exists():
                text = json.loads(done.read_text()).get("text") or "(I couldn't make out any words.)"
                self.send(chat, f"Saved your voice note: {text}")
                del self.memos[stem]

    def hands_loop(self):
        """Every few seconds: run actions whose 30 s undo window has passed, and show you the result."""
        import hands
        while True:
            time.sleep(5)
            try:
                mem = hands.ensure(self.memory())
                try:
                    for a in hands.run_due(mem):
                        if a.get("message_id") and self.owner:
                            icon = "✅" if a["status"] == "done" else "⚠️"
                            self.edit(int(self.owner), a["message_id"], f"{icon} {a['title']}\n{a.get('result') or ''}")
                finally:
                    mem.close()
            except Exception as e:  # noqa: BLE001
                log("hands loop:", e)

    def run(self):
        log("Jarvis Telegram bot running")
        threading.Thread(target=self.hands_loop, daemon=True).start()
        while True:
            try:
                (self.home / "approvals" / ".bot_alive").touch()   # lets approve_hook.py know we're here
                self.check_approvals()
                self.check_memos()
                self.poll(timeout=5 if (self.approvals or self.memos) else 25)
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                log("network:", e)
                time.sleep(15)
            except RuntimeError as e:
                log(e)
                time.sleep(30)


def main():
    token = read_secret("telegram_token")
    if not token:
        raise SystemExit(f"No bot token: put the token from @BotFather in {SECRETS / 'telegram_token'}")
    Bot(Telegram(token)).run()


if __name__ == "__main__":
    main()
