"""Mail copilot: triage and one-line summaries, replies drafted in your voice (from your sent mail), receipts
and bills filed into your library, an unsubscribe list, and sending only after your tap, with 30 s to undo.

It reads with IMAP in read-only mode (BODY.PEEK: nothing is marked read) and sends with SMTP. Your account
goes in ~/.config/jarvis/mail.env (mode 600), written by you, never by a chat:

  IMAP_HOST=imap.gmail.com      IMAP_USER=you@example.com   IMAP_PASSWORD=app-password
  SMTP_HOST=smtp.gmail.com      SMTP_PORT=465               FROM=Your Name <you@example.com>
  SENT_FOLDER=[Gmail]/Sent Mail (optional; where sent replies are filed)

Mail to work addresses (Accenture) is only drafted, never sent by Jarvis.
"""
import email
import email.policy
import imaplib
import json
import re
import smtplib
import time
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import getaddresses, make_msgid, parseaddr, parsedate_to_datetime

import hands
from common import SECRETS, config
from llm import complete, parse_json

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail(id INTEGER PRIMARY KEY, uid INTEGER UNIQUE, msgid TEXT, sender TEXT, sender_addr TEXT,
  subject TEXT, date_ms INTEGER, category TEXT, summary TEXT, due TEXT, draft TEXT, unsubscribe TEXT, status TEXT,
  created_ms INTEGER);
"""
WORK = re.compile(r"@(?:[\w-]+\.)*accenture\.(?:com|net)$", re.I)
TRIAGE = """Sort the owner's new mail. For each message give its category:
  reply (he should answer), action (he must do something, often by a date), fyi, receipt, bill, newsletter, promo.
Summarise each in one line. For "reply", draft his answer in his own voice, matching the style of his sent
mail below (length, greeting, sign-off, language). Never promise money, sign anything or agree to deadlines
he hasn't stated; keep such replies to acknowledging and asking.

HIS SENT MAIL, FOR STYLE:
{style}

NEW MAIL:
{mail}

Reply with JSON only: {{"mail": [{{"uid": uid, "category": "...", "summary": "...", "due": "YYYY-MM-DD or null",
"draft": "reply text, or null"}}]}}"""


def ensure(mem):
    hands.ensure(mem)
    if not getattr(mem, "_mail", False):
        mem.db.executescript(SCHEMA)
        mem._mail = True
    return mem


def now():
    return int(time.time() * 1000)


def account():
    path = SECRETS / "mail.env"
    if not path.exists():
        return None
    out = {}
    for line in path.read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out if out.get("IMAP_HOST") and out.get("IMAP_USER") else None


def _imap(acct):
    m = imaplib.IMAP4_SSL(acct["IMAP_HOST"], int(acct.get("IMAP_PORT", 993)))
    m.login(acct["IMAP_USER"], acct["IMAP_PASSWORD"])
    return m


def _text(msg):
    import library
    if msg.is_multipart():
        plain = next((p for p in msg.walk() if p.get_content_type() == "text/plain" and not p.get_filename()), None)
        html = next((p for p in msg.walk() if p.get_content_type() == "text/html" and not p.get_filename()), None)
        part = plain or html
    else:
        part = msg
    if part is None:
        return ""
    try:
        body = part.get_content()
    except (LookupError, UnicodeDecodeError):
        body = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if part.get_content_type() == "text/html":
        body = library._main_text(body)
    return re.sub(r"\n{3,}", "\n\n", body or "").strip()


def fetch_new(mem, acct, imap=None, first_days=2):
    """New inbox messages since the last run, read-only. Returns [{uid, msgid, from, ...}]."""
    ensure(mem)
    m = imap or _imap(acct)
    try:
        m.select("INBOX", readonly=True)
        last = hands._state(mem, "mail:last_uid", 0)
        if last:
            typ, data = m.uid("search", None, f"UID {last + 1}:*")
        else:
            since = (datetime.now() - timedelta(days=first_days)).strftime("%d-%b-%Y")
            typ, data = m.uid("search", None, f"SINCE {since}")
        uids = [int(u) for u in (data[0] or b"").split() if int(u) > last]
        out = []
        for uid in uids[-40:]:
            typ, parts = m.uid("fetch", str(uid), "(BODY.PEEK[])")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), b"")
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            name, addr = parseaddr(str(msg.get("From", "")))
            try:
                when = int(parsedate_to_datetime(str(msg.get("Date"))).timestamp() * 1000)
            except (TypeError, ValueError):
                when = now()
            out.append({"uid": uid, "msgid": str(msg.get("Message-ID", "")), "from": name or addr, "addr": addr.lower(),
                        "subject": str(msg.get("Subject", ""))[:300], "date_ms": when, "text": _text(msg)[:6000],
                        "unsubscribe": str(msg.get("List-Unsubscribe", ""))[:500],
                        "reply_to": str(msg.get("Reply-To", "")) or addr})
        if uids:
            hands._set_state(mem, "mail:last_uid", max(uids))
        return out
    finally:
        if imap is None:
            m.logout()


def style_samples(acct, imap=None, n=12):
    """A few of your sent messages (first lines only), to draft in your voice. Cached for a day."""
    m = imap or _imap(acct)
    try:
        folder = acct.get("SENT_FOLDER") or "Sent"
        typ, _ = m.select(f'"{folder}"' if " " in folder else folder, readonly=True)
        if typ != "OK":
            return ""
        typ, data = m.uid("search", None, "ALL")
        out = []
        for uid in (data[0] or b"").split()[-n:]:
            typ, parts = m.uid("fetch", uid, "(BODY.PEEK[])")
            raw = next((p[1] for p in parts if isinstance(p, tuple)), b"")
            body = _text(email.message_from_bytes(raw, policy=email.policy.default))
            body = re.split(r"\n\s*On .+ wrote:|\n-----Original", body)[0]
            out.append(body[:500])
        return "\n---\n".join(out)
    finally:
        if imap is None:
            m.logout()


def triage(mem, cfg=None, acct=None, imap=None, send=None, judge=None):
    """Fetch, sort, file and draft. Replies become actions that wait for your tap."""
    import library
    ensure(mem)
    cfg = cfg or config()
    acct = acct or account()
    if not acct:
        return None
    new = fetch_new(mem, acct, imap)
    if not new:
        return {"new": 0}
    style = hands._state(mem, "mail:style")
    if not style or style.get("day") != datetime.now().strftime("%Y-%m-%d"):
        try:
            style = {"day": datetime.now().strftime("%Y-%m-%d"), "text": style_samples(acct, imap)}
        except Exception:  # noqa: BLE001 - drafting still works without style samples
            style = {"day": datetime.now().strftime("%Y-%m-%d"), "text": ""}
        hands._set_state(mem, "mail:style", style)
    judge = judge or (lambda prompt: parse_json(complete(prompt, cfg)))
    by_uid = {m["uid"]: m for m in new}
    counts = {}
    for i in range(0, len(new), 10):
        batch = new[i:i + 10]
        text = "\n\n".join(f"[uid {m['uid']}] From: {m['from']} <{m['addr']}>\nSubject: {m['subject']}\n{m['text'][:2500]}"
                           for m in batch)
        r = judge(TRIAGE.format(style=(style.get("text") or "none")[:5000], mail=text))
        for t in r.get("mail") or []:
            m = by_uid.get(t.get("uid"))
            if not m:
                continue
            cat = t.get("category") if t.get("category") in ("reply", "action", "fyi", "receipt", "bill", "newsletter",
                                                              "promo") else "fyi"
            counts[cat] = counts.get(cat, 0) + 1
            draft = t.get("draft") if cat == "reply" and t.get("draft") not in (None, "null", "") else None
            with mem.db:
                mem.db.execute("INSERT OR IGNORE INTO mail(uid, msgid, sender, sender_addr, subject, date_ms, category, "
                               "summary, due, draft, unsubscribe, status, created_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (m["uid"], m["msgid"], m["from"], m["addr"], m["subject"], m["date_ms"], cat,
                                str(t.get("summary", ""))[:400], t.get("due"), draft, m["unsubscribe"], "new", now()))
            if cat in ("receipt", "bill"):
                library.add_text(library.ensure(mem), f"{cat.title()}: {m['subject']}",
                                 f"From {m['from']} <{m['addr']}>\n{m['text']}", source="mail", collection="receipts")
            try:
                import rules
                rules.emit(mem, "mail", {"from": f"{m['from']} {m['addr']}", "subject": m["subject"], "category": cat},
                           send)
            except Exception as e:  # noqa: BLE001
                hands.log(mem, None, "rules failed", str(e))
            if draft:
                to = parseaddr(m["reply_to"])[1] or m["addr"]
                subject = m["subject"] if m["subject"].lower().startswith("re:") else f"Re: {m['subject']}"
                payload = {"to": to, "subject": subject, "body": draft, "in_reply_to": m["msgid"], "uid": m["uid"]}
                work = bool(WORK.search(to))
                hands.propose(mem, "mail", "mail.send" if not work else "mail.draft",
                              f"Reply to {m['from']}: {m['subject'][:80]}",
                              f"To: {to}\nSubject: {subject}\n\n{draft}" +
                              ("\n\n(A work address: send this one yourself.)" if work else
                               "\n\nReply to this message with your own wording to change it."),
                              payload, needs=2 if work else 3, undo_s=hands.UNDO_S, send=send)
            elif cat in ("action", "bill") and (t.get("due") or cat == "action"):
                hands.propose(mem, "mail", "notice", f"Mail: {m['subject'][:100]}",
                              f"{t.get('summary', '')}" + (f"\nDue {t['due']}" if t.get("due") else ""), needs=1, send=send)
    summary = ", ".join(f"{n} {k}" for k, n in sorted(counts.items(), key=lambda kv: -kv[1]))
    if send and summary:
        send(f"📬 {len(new)} new mail: {summary}. Receipts and bills are filed in your library.")
    return {"new": len(new), **counts}


def redraft(mem, aid, text):
    """You replied to a draft with your own wording: it becomes the draft."""
    a = hands.get(mem, aid)
    if not a or a["kind"] != "mail.send" or a["status"] not in ("asked", "deferred"):
        return None
    payload = {**a["payload"], "body": text.strip()}
    preview = f"To: {payload['to']}\nSubject: {payload['subject']}\n\n{payload['body']}"
    with mem.db:
        mem.db.execute("UPDATE hand_actions SET payload=?, preview=? WHERE id=?",
                       (json.dumps(payload, ensure_ascii=False), preview, aid))
    hands.log(mem, aid, "redrafted")
    return hands.get(mem, aid)


def unsubscribe_list(mem, limit=20):
    ensure(mem)
    out = []
    for r in mem.db.execute("SELECT sender, sender_addr, unsubscribe, COUNT(*) n FROM mail WHERE unsubscribe != '' AND "
                            "category IN ('newsletter', 'promo') GROUP BY sender_addr ORDER BY n DESC LIMIT ?", (limit,)):
        links = re.findall(r"<([^>]+)>", r["unsubscribe"]) or [r["unsubscribe"]]
        link = next((l for l in links if l.startswith("http")), links[0])
        out.append({"sender": r["sender"], "addr": r["sender_addr"], "count": r["n"], "link": link})
    return out


@hands.executor("mail.send")
def send_mail(mem, payload, acct=None, smtp_factory=None):
    acct = acct or account()
    if not acct:
        raise RuntimeError("no mail account in ~/.config/jarvis/mail.env")
    if WORK.search(payload["to"]) or any(WORK.search(a) for _, a in getaddresses([payload["to"]])):
        raise hands.NeverError("Work addresses are only drafted; send that one yourself.")
    msg = EmailMessage()
    msg["From"] = acct.get("FROM") or acct["IMAP_USER"]
    msg["To"] = payload["to"]
    msg["Subject"] = payload["subject"]
    msg["Message-ID"] = make_msgid()
    if payload.get("in_reply_to"):
        msg["In-Reply-To"] = payload["in_reply_to"]
        msg["References"] = payload["in_reply_to"]
    msg.set_content(payload["body"])
    port = int(acct.get("SMTP_PORT", 465))
    factory = smtp_factory or (smtplib.SMTP_SSL if port == 465 else smtplib.SMTP)
    with factory(acct.get("SMTP_HOST") or acct["IMAP_HOST"].replace("imap", "smtp"), port) as s:
        if port != 465 and hasattr(s, "starttls"):
            s.starttls()
        s.login(acct["IMAP_USER"], acct["IMAP_PASSWORD"])
        s.send_message(msg)
    if payload.get("uid"):
        with mem.db:
            mem.db.execute("UPDATE mail SET status='replied' WHERE uid=?", (payload["uid"],))
    return f"sent to {payload['to']}"


@hands.executor("mail.draft")
def keep_draft(mem, payload):
    return "kept as a draft for you to send"
