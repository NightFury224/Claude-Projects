"""Everyday hands: follow-ups (yours and other people's promises), keep-in-touch and birthdays, money
(bills coming, who owes whom, a UPI request you pay yourself), document expiry, and lists from
conversation ("we're out of milk"). Jarvis never pays, and never reads the vault's values out.
"""
import json
import re
import time
import urllib.parse
from datetime import datetime, timedelta

import hands
from common import config, stamp, tz

SCHEMA = """
CREATE TABLE IF NOT EXISTS promise_by(fact_id INTEGER PRIMARY KEY, by TEXT);
CREATE TABLE IF NOT EXISTS crm_cadence(name TEXT PRIMARY KEY, days INTEGER);
CREATE TABLE IF NOT EXISTS birthdays(name TEXT PRIMARY KEY, mmdd TEXT);
CREATE TABLE IF NOT EXISTS owes(id INTEGER PRIMARY KEY, who TEXT, amount REAL, note TEXT, created_ms INTEGER,
  settled_ms INTEGER, source TEXT);
CREATE TABLE IF NOT EXISTS list_items(id INTEGER PRIMARY KEY, list TEXT, item TEXT, done INTEGER DEFAULT 0,
  source TEXT, created_ms INTEGER);
"""
ME = {"you", "me", "i", "owner", "myself"}


def ensure(mem):
    hands.ensure(mem)
    if not getattr(mem, "_everyday", False):
        mem.db.executescript(SCHEMA)
        cols = {r[1] for r in mem.db.execute("PRAGMA table_info(vault)")}
        if cols and "expires_day" not in cols:
            mem.db.execute("ALTER TABLE vault ADD COLUMN expires_day TEXT")
        mem._everyday = True
    return mem


def now():
    return int(time.time() * 1000)


def once(mem, key):
    """True the first time a notice with this key is sent today (so a tick every few minutes says it once)."""
    day = datetime.now().strftime("%Y-%m-%d")
    k = f"once:{key}:{day}"
    if hands._state(mem, k):
        return False
    hands._set_state(mem, k, True)
    return True


# ------------------------------------------------------------------ follow-ups
def set_promise_by(mem, fact_id, by):
    with ensure(mem).db:
        mem.db.execute("INSERT OR REPLACE INTO promise_by VALUES (?, ?)", (fact_id, str(by or "")[:80]))


def promises(mem):
    """Open promises split into yours and theirs ("waiting on")."""
    ensure(mem)
    mine, theirs = [], []
    for p in mem.open_promises():
        row = mem.db.execute("SELECT by FROM promise_by WHERE fact_id=?", (p["id"],)).fetchone()
        by = (row[0] if row else p.get("subject") or "").strip()
        p["by"] = by
        (mine if not by or by.lower() in ME else theirs).append(p)
    return mine, theirs


NUDGE = """Write a short, friendly follow-up message the owner could send to {who} about this: "{statement}"
(it was due {due}). One or two sentences, in the language the owner would use with them (Hinglish is fine),
no greeting line of its own. Reply with JSON only: {{"message": "..."}}"""


def followups(mem, cfg=None, send=None, write=None):
    """Promises due within a day or overdue: yours as a notice, other people's with a nudge drafted for you
    to send (level 2: nothing is sent)."""
    cfg = cfg or config()
    from llm import complete, parse_json
    write = write or (lambda prompt: parse_json(complete(prompt, cfg)).get("message", ""))
    soon = now() + 86_400_000
    mine, theirs = promises(mem)
    out = []
    for p in mine:
        if p.get("due_ms") and p["due_ms"] <= soon and once(mem, f"mine:{p['id']}"):
            out.append(hands.propose(mem, "followups", "notice", f"You promised: {p['statement']}",
                                     f"Due {stamp(p['due_ms'], cfg)}", {"fact": p["id"]}, needs=1, send=send))
    for p in theirs:
        if p.get("due_ms") and p["due_ms"] <= now() and once(mem, f"theirs:{p['id']}"):
            draft = write(NUDGE.format(who=p["by"], statement=p["statement"], due=stamp(p["due_ms"], cfg)))
            out.append(hands.propose(mem, "followups", "prepare", f"Waiting on {p['by']}: {p['statement']}",
                                     f"A nudge you could send:\n{draft}", {"fact": p["id"], "draft": draft},
                                     needs=2, send=send))
    return out


# ------------------------------------------------------------------ keep in touch and birthdays
def set_cadence(mem, name, days):
    with ensure(mem).db:
        mem.db.execute("INSERT OR REPLACE INTO crm_cadence VALUES (?, ?)", (name.strip(), int(days)))


def set_birthday(mem, name, ddmm):
    m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})", ddmm.strip())
    if not m:
        raise ValueError("Birthday as DD-MM, e.g. 14-08")
    with ensure(mem).db:
        mem.db.execute("INSERT OR REPLACE INTO birthdays VALUES (?, ?)", (name.strip(), f"{int(m.group(2)):02d}-{int(m.group(1)):02d}"))


def last_seen(mem, name):
    import brain
    brain.ensure(mem)
    e = brain.find_entity(mem, name)
    if not e:
        return None
    row = mem.db.execute("SELECT MAX(at_ms) FROM entity_links WHERE entity_id=?", (e["id"],)).fetchone()
    return row[0] if row else None


def keep_in_touch(mem, cfg=None, send=None, today=None):
    ensure(mem)
    today = today or datetime.now(tz(cfg or config())).date()
    out = []
    for r in mem.db.execute("SELECT * FROM crm_cadence").fetchall():
        seen = last_seen(mem, r["name"])
        days = (now() - seen) // 86_400_000 if seen else None
        if (days is None or days >= r["days"]) and once(mem, f"touch:{r['name']}"):
            when = f"{days} days ago" if days is not None else "not in your memory yet"
            out.append(hands.propose(mem, "crm", "notice", f"Keep in touch with {r['name']}",
                                     f"Last talked: {when} (you asked for every {r['days']} days).", needs=1, send=send))
    for r in mem.db.execute("SELECT * FROM birthdays").fetchall():
        for ahead, word in ((0, "today"), (1, "tomorrow")):
            if (today + timedelta(days=ahead)).strftime("%m-%d") == r["mmdd"] and once(mem, f"bday:{r['name']}:{ahead}"):
                out.append(hands.propose(mem, "crm", "notice", f"{r['name']}'s birthday is {word}", needs=1, send=send))
    return out


# ------------------------------------------------------------------ money (Jarvis never pays)
def owe_add(mem, who, amount, note="", source="you"):
    """amount > 0: they owe you; amount < 0: you owe them."""
    with ensure(mem).db:
        return mem.db.execute("INSERT INTO owes(who, amount, note, created_ms, source) VALUES (?,?,?,?,?)",
                              (who.strip()[:80], float(amount), note[:200], now(), source)).lastrowid


def owe_settle(mem, oid):
    with ensure(mem).db:
        return mem.db.execute("UPDATE owes SET settled_ms=? WHERE id=?", (now(), oid)).rowcount


def balances(mem):
    ensure(mem)
    out = {}
    for r in mem.db.execute("SELECT who, SUM(amount) s FROM owes WHERE settled_ms IS NULL GROUP BY lower(who)"):
        if abs(r["s"]) >= 0.5:
            out[r["who"]] = round(r["s"], 2)
    return out


def upi_link(vpa, name, amount, note=""):
    """A UPI payment link for YOU to open and pay in your own app (it asks for your PIN). Jarvis never pays."""
    if not re.fullmatch(r"[\w.\-]{2,64}@[\w.\-]{2,64}", vpa or ""):
        raise ValueError("That doesn't look like a UPI ID (name@bank).")
    q = urllib.parse.urlencode({"pa": vpa, "pn": name, "am": f"{float(amount):.2f}", "cu": "INR", "tn": note[:40]})
    return f"upi://pay?{q}"


def bills_coming(mem, cfg=None, send=None, days_ahead=3):
    """Repeating payments (from the ledger) expected in the next few days."""
    import timeline
    timeline.ensure(mem)
    out = []
    for s in timeline.subscriptions(mem):
        latest = mem.db.execute("SELECT MAX(ts_ms) FROM transactions WHERE direction='debit' AND "
                                "lower(counterparty)=lower(?)", (s["payee"],)).fetchone()[0] or s["last_ms"]
        nxt = latest + int(s.get("every_days", 30)) * 86_400_000
        if now() <= nxt <= now() + days_ahead * 86_400_000 and once(mem, f"bill:{s['payee']}"):
            out.append(hands.propose(mem, "money", "notice",
                                     f"{s['payee']} will probably charge ~₹{s.get('amount', 0):.0f}",
                                     f"Around {stamp(nxt, cfg or config())[:10]} (it repeats every ~{s.get('every_days')} days).",
                                     needs=1, send=send))
    return out


# ------------------------------------------------------------------ documents (the vault's values never leave it)
def set_expiry(mem, vault_id, day):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day or ""):
        raise ValueError("expiry as YYYY-MM-DD")
    with ensure(mem).db:
        return mem.db.execute("UPDATE vault SET expires_day=? WHERE id=?", (day, vault_id)).rowcount


def expiring(mem, cfg=None, send=None, today=None):
    """Reminders 30, 7 and 1 days before a vault entry's expiry. The message names no label or value:
    it only sends you to the dashboard's Vault tab."""
    ensure(mem)
    today = today or datetime.now(tz(cfg or config())).date()
    out = []
    for r in mem.db.execute("SELECT id, expires_day FROM vault WHERE expires_day IS NOT NULL").fetchall():
        left = (datetime.strptime(r["expires_day"], "%Y-%m-%d").date() - today).days
        if left in (30, 7, 1, 0) and once(mem, f"expiry:{r['id']}:{left}"):
            out.append(hands.propose(mem, "vault", "notice", f"A document in your vault expires in {left} days",
                                     f"On {r['expires_day']}. Open the dashboard's Vault tab to see which.",
                                     needs=1, send=send))
    return out


# ------------------------------------------------------------------ lists
def list_add(mem, name, item, source="you"):
    item = item.strip()[:200]
    if not item:
        return None
    ensure(mem)
    dup = mem.db.execute("SELECT id FROM list_items WHERE lower(list)=lower(?) AND lower(item)=lower(?) AND done=0",
                         (name, item)).fetchone()
    if dup:
        return dup[0]
    with mem.db:
        return mem.db.execute("INSERT INTO list_items(list, item, source, created_ms) VALUES (?,?,?,?)",
                              (name.strip().lower()[:40] or "todo", item, source, now())).lastrowid


def list_items(mem, name=None, include_done=False):
    ensure(mem)
    sql, args = "SELECT * FROM list_items WHERE 1=1", []
    if name:
        sql += " AND list=?"
        args.append(name.lower())
    if not include_done:
        sql += " AND done=0"
    return [dict(r) for r in mem.db.execute(sql + " ORDER BY list, id", args)]


def list_done(mem, iid):
    with ensure(mem).db:
        return mem.db.execute("UPDATE list_items SET done=1 WHERE id=?", (iid,)).rowcount


@hands.executor("notify")
def _notify(mem, payload):
    import brief
    brief.send(str(payload.get("text", "")))
    return "sent to you"


def tick(mem, cfg=None, send=None):
    """The everyday hands' checks, run by the hands timer."""
    out = []
    for job in (followups, keep_in_touch, bills_coming, expiring):
        try:
            out += job(mem, cfg, send)
        except Exception as e:  # noqa: BLE001 - one hand failing doesn't stop the rest
            hands.log(mem, None, "tick failed", f"{job.__name__}: {e}")
    return out
