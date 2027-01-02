"""Phone and laptop hands.

Phone: the Jarvis app asks the Pi for approved tasks about once a minute. Alarms, timers, navigation and links
arrive as a notification you tap to run (Android only lets an app open another app from your tap). Do Not
Disturb on and off runs by itself once you've given Jarvis Do Not Disturb access (used by rules, e.g. during
meetings). Nothing here reads SMS, notifications or the screen, so Play Protect has nothing to block.

Laptop: the Jarvis laptop companion (jarvis/laptop) asks for approved tasks and runs each with Claude Code in a
folder you allowed in its settings, with file tools only, and sends back what it did.
"""
import json
import re
import time

import hands

SCHEMA = """
CREATE TABLE IF NOT EXISTS device_tasks(id INTEGER PRIMARY KEY, device TEXT, task TEXT, state TEXT, created_ms INTEGER,
  taken_ms INTEGER, done_ms INTEGER, result TEXT, action_id INTEGER);
"""
PHONE_DO = {"alarm", "timer", "navigate", "open", "dnd_on", "dnd_off"}


def ensure(mem):
    hands.ensure(mem)
    if not getattr(mem, "_devices", False):
        mem.db.executescript(SCHEMA)
        mem._devices = True
    return mem


def now():
    return int(time.time() * 1000)


def parse_phone(text):
    """'/alarm 6:30 gym', '/timer 10m tea', '/navigate IIT Bombay main gate', '/dnd on'. -> task dict."""
    text = text.strip()
    m = re.match(r"alarm\s+(\d{1,2})[:.](\d{2})\s*(am|pm)?\s*(.*)", text, re.I)
    if m:
        h, mi = int(m.group(1)), int(m.group(2))
        if m.group(3):
            h = h % 12 + (12 if m.group(3).lower() == "pm" else 0)
        if not (0 <= h < 24 and 0 <= mi < 60):
            raise ValueError("That isn't a time.")
        return {"do": "alarm", "hour": h, "minute": mi, "label": m.group(4)[:60]}
    m = re.match(r"timer\s+(\d+)\s*(s|sec|m|min|h|hr)?\w*\s*(.*)", text, re.I)
    if m:
        n, unit = int(m.group(1)), (m.group(2) or "m").lower()[0]
        secs = n * {"s": 1, "m": 60, "h": 3600}[unit]
        if not 1 <= secs <= 86400:
            raise ValueError("Timers run from a second to a day.")
        return {"do": "timer", "seconds": secs, "label": m.group(3)[:60]}
    m = re.match(r"(?:navigate|nav|go)\s+(?:to\s+)?(.+)", text, re.I)
    if m:
        return {"do": "navigate", "to": m.group(1)[:200]}
    m = re.match(r"dnd\s+(on|off)", text, re.I)
    if m:
        return {"do": f"dnd_{m.group(1).lower()}"}
    m = re.match(r"open\s+(https?://\S+)", text, re.I)
    if m:
        return {"do": "open", "url": m.group(1)[:500]}
    raise ValueError("Phone tasks: alarm 6:30 [label], timer 10m [label], navigate PLACE, dnd on|off, open URL")


def describe_phone(t):
    return {"alarm": lambda: f"Set an alarm for {t['hour']:02d}:{t['minute']:02d}" + (f" ({t['label']})" if t.get("label") else ""),
            "timer": lambda: f"Start a {t['seconds'] // 60 or t['seconds']} {'min' if t['seconds'] >= 60 else 's'} timer"
                             + (f" ({t['label']})" if t.get("label") else ""),
            "navigate": lambda: f"Navigate to {t['to']}", "open": lambda: f"Open {t['url']}",
            "dnd_on": lambda: "Turn on Do Not Disturb", "dnd_off": lambda: "Turn off Do Not Disturb"}[t["do"]]()


def queue_phone(mem, task):
    if task.get("do") not in PHONE_DO:
        raise ValueError(f"the phone hand can't do {task.get('do')}")
    with ensure(mem).db:
        return mem.db.execute("INSERT INTO device_tasks(device, task, state, created_ms) VALUES ('phone',?,?,?)",
                              (json.dumps(task), "ready", now())).lastrowid


def phone_request(mem, text, send=None):
    """You asked for it on Telegram: it's your tap already, so it goes straight to the phone."""
    task = parse_phone(text)
    return _direct(mem, "phone", "phone.task", describe_phone(task), task)


def _direct(mem, hand, kind, title, payload):
    a = hands.propose(mem, hand, kind, title, "", payload, needs=3)
    if a["status"] == "asked":            # you typed the command: that is the tap
        hands.decide(mem, a["id"], "allow")
    return hands.get(mem, a["id"])


@hands.executor("phone.task")
def _phone(mem, payload):
    tid = queue_phone(mem, payload)
    return f"sent to your phone (task {tid}); it arrives within a minute"


def tasks_for(mem, device):
    """The device fetches what's ready; each task is handed out once."""
    ensure(mem)
    rows = [dict(r) for r in mem.db.execute("SELECT id, task FROM device_tasks WHERE device=? AND state='ready' "
                                            "ORDER BY id LIMIT 20", (device,))]
    with mem.db:
        for r in rows:
            mem.db.execute("UPDATE device_tasks SET state='taken', taken_ms=? WHERE id=?", (now(), r["id"]))
    return [{"id": r["id"], **json.loads(r["task"])} for r in rows]


def report(mem, tid, ok, result=""):
    with ensure(mem).db:
        n = mem.db.execute("UPDATE device_tasks SET state=?, done_ms=?, result=? WHERE id=?",
                           ("done" if ok else "failed", now(), str(result)[:4000], tid)).rowcount
    hands.log(mem, None, "device task", f"{tid}: {'ok' if ok else 'failed'} {str(result)[:200]}")
    return n


def task(mem, tid):
    row = ensure(mem).db.execute("SELECT * FROM device_tasks WHERE id=?", (tid,)).fetchone()
    return {**dict(row), "task": json.loads(row["task"])} if row else None


# ------------------------------------------------------------------ laptop
def laptop_request(mem, folder, text, send=None):
    """A task for the laptop companion: it asks for your tap (it changes files on the laptop)."""
    if not re.fullmatch(r"[\w.-]{1,40}", folder or ""):
        raise ValueError("/laptop FOLDER: task, where FOLDER is a name you allowed in the laptop companion's settings")
    return hands.propose(mem, "laptop", "laptop.task", f"On your laptop ({folder}): {text[:100]}", text,
                         {"folder": folder, "task": text[:4000]}, needs=3, send=send)


@hands.executor("laptop.task")
def _laptop(mem, payload):
    with ensure(mem).db:
        tid = mem.db.execute("INSERT INTO device_tasks(device, task, state, created_ms) VALUES ('laptop',?,?,?)",
                             (json.dumps(payload), "ready", now())).lastrowid
    return f"queued for your laptop (task {tid}); the companion picks it up when the laptop is on"
