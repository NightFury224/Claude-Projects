"""Calendar autopilot and meeting briefs. Events said in conversation ("Thursday at 4 with Ravi") are offered
for your calendar (one tap); /cal add puts one in directly; /plan finds free time for a task. Your phone's
calendar reads them from the tailnet feed http://<pi>:8770/calendar.ics (ICSx5 app, username anything,
password the token). Half an hour before an event you get a brief (who, your last conversation, open items);
after it, the notes and promises from the conversation recorded during it. Events starting and ending are
also rule triggers (for example Do Not Disturb during meetings).
"""
import json
import re
import time
from datetime import datetime, timedelta, timezone

import hands
from common import config, stamp, tz

SCHEMA = """
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, title TEXT, start_ms INTEGER, end_ms INTEGER, place TEXT,
  people TEXT, source TEXT, status TEXT, created_ms INTEGER, briefed INTEGER DEFAULT 0, noted INTEGER DEFAULT 0,
  started INTEGER DEFAULT 0, ended INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS events_start ON events(start_ms);
"""


def ensure(mem):
    hands.ensure(mem)
    if not getattr(mem, "_cal", False):
        mem.db.executescript(SCHEMA)
        mem._cal = True
    return mem


def now():
    return int(time.time() * 1000)


def parse_when(text, cfg=None):
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(str(text).strip(), fmt).replace(tzinfo=tz(cfg or config())).timestamp() * 1000)
        except ValueError:
            pass
    return None


def describe(e, cfg=None):
    cfg = cfg or config()
    start = datetime.fromtimestamp(e["start_ms"] / 1000, tz(cfg))
    end = datetime.fromtimestamp(e["end_ms"] / 1000, tz(cfg))
    people = json.loads(e["people"] or "[]") if isinstance(e["people"], str) else e["people"] or []
    return (f"{start:%a %d %b %H:%M}–{end:%H:%M}" + (f", at {e['place']}" if e.get("place") else "") +
            (f", with {', '.join(people)}" if people else ""))


def add(mem, title, start_ms, end_ms=None, place="", people=(), source="you", status="added"):
    ensure(mem)
    end_ms = end_ms or start_ms + 3_600_000
    with mem.db:
        return mem.db.execute("INSERT INTO events(title, start_ms, end_ms, place, people, source, status, created_ms) "
                              "VALUES (?,?,?,?,?,?,?,?)", (title[:200], start_ms, end_ms, (place or "")[:120],
                                                           json.dumps(list(people)), source, status, now())).lastrowid


def get(mem, eid):
    row = ensure(mem).db.execute("SELECT * FROM events WHERE id=?", (eid,)).fetchone()
    return dict(row) if row else None


def offer(mem, ev, conversation_id=None, cfg=None, send=None):
    """An event heard in conversation: offered for your calendar (level 3: one tap)."""
    start = parse_when(ev.get("start"), cfg)
    if not start or start < now() - 3_600_000:
        return None
    end = parse_when(ev.get("end"), cfg) or start + 3_600_000
    dup = ensure(mem).db.execute("SELECT id FROM events WHERE abs(start_ms - ?) < 900000 AND lower(title)=lower(?)",
                                 (start, str(ev.get("title", "")))).fetchone()
    if dup:
        return None
    eid = add(mem, str(ev.get("title") or "event"), start, end, ev.get("where") or "", ev.get("with") or [],
              f"conversation {conversation_id}" if conversation_id else "conversation", status="proposed")
    e = get(mem, eid)
    return hands.propose(mem, "calendar", "calendar.add", f"Add to calendar: {e['title']}", describe(e, cfg),
                         {"event": eid}, needs=3, send=send)


@hands.executor("calendar.add")
def _accept(mem, payload):
    with ensure(mem).db:
        mem.db.execute("UPDATE events SET status='added' WHERE id=?", (payload["event"],))
    return "in your calendar (the feed updates on your phone's next sync)"


def upcoming(mem, days=7):
    ensure(mem)
    return [dict(r) for r in mem.db.execute("SELECT * FROM events WHERE status='added' AND end_ms >= ? AND start_ms <= ? "
                                            "ORDER BY start_ms", (now(), now() + days * 86_400_000))]


def ics(mem, cfg=None):
    """The feed your phone's calendar subscribes to (events you added, from 30 days back)."""
    ensure(mem)
    def t(ms):
        return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    def esc(s):
        return str(s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Jarvis//Pi//EN", "X-WR-CALNAME:Jarvis", "CALSCALE:GREGORIAN"]
    for e in mem.db.execute("SELECT * FROM events WHERE status='added' AND end_ms >= ?", (now() - 30 * 86_400_000,)):
        people = json.loads(e["people"] or "[]")
        lines += ["BEGIN:VEVENT", f"UID:jarvis-{e['id']}@pi", f"DTSTAMP:{t(e['created_ms'])}", f"DTSTART:{t(e['start_ms'])}",
                  f"DTEND:{t(e['end_ms'])}", f"SUMMARY:{esc(e['title'])}"]
        if e["place"]:
            lines.append(f"LOCATION:{esc(e['place'])}")
        if people:
            lines.append(f"DESCRIPTION:{esc('With ' + ', '.join(people))}")
        lines += ["BEGIN:VALARM", "TRIGGER:-PT15M", "ACTION:DISPLAY", f"DESCRIPTION:{esc(e['title'])}", "END:VALARM",
                  "END:VEVENT"]
    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def free_slot(mem, minutes, by_ms=None, cfg=None, day_start=9, day_end=21, start_ms=None):
    """The first gap of `minutes` between your events, on working hours (9:00-21:00), before by_ms."""
    ensure(mem)
    cfg = cfg or config()
    t = max(start_ms or now(), now())
    t = t - t % (15 * 60_000) + 15 * 60_000
    by_ms = by_ms or t + 14 * 86_400_000
    busy = [(r["start_ms"], r["end_ms"]) for r in mem.db.execute(
        "SELECT start_ms, end_ms FROM events WHERE status='added' AND end_ms > ? AND start_ms < ? ORDER BY start_ms",
        (t, by_ms))]
    while t + minutes * 60_000 <= by_ms:
        local = datetime.fromtimestamp(t / 1000, tz(cfg))
        if local.hour < day_start:
            t = int(local.replace(hour=day_start, minute=0).timestamp() * 1000)
            continue
        end = t + minutes * 60_000
        if datetime.fromtimestamp(end / 1000, tz(cfg)).hour >= day_end or \
                datetime.fromtimestamp(end / 1000, tz(cfg)).date() != local.date():
            t = int((local + timedelta(days=1)).replace(hour=day_start, minute=0).timestamp() * 1000)
            continue
        clash = next((b for b in busy if b[0] < end and b[1] > t), None)
        if not clash:
            return t
        t = clash[1]
    return None


def plan(mem, task, minutes, by_ms=None, cfg=None, send=None):
    slot = free_slot(mem, minutes, by_ms, cfg)
    if slot is None:
        return None
    eid = add(mem, task, slot, slot + minutes * 60_000, source="plan", status="proposed")
    e = get(mem, eid)
    return hands.propose(mem, "calendar", "calendar.add", f"Block time: {task}", describe(e, cfg), {"event": eid},
                         needs=3, send=send)


# ------------------------------------------------------------------ briefs before, notes after
def brief_for(mem, e, cfg=None):
    import brain
    brain.ensure(mem)
    cfg = cfg or config()
    out = [f"🗓 In 30 min: {e['title']} ({describe(e, cfg)})"]
    for name in json.loads(e["people"] or "[]"):
        page = brain.page(mem, name)
        if not page:
            continue
        last = (page.get("conversations") or [])[:1]
        if last:
            c = last[0]
            out.append(f"Last with {name}: {stamp(c['start_ms'], cfg)[:10]} — {c.get('title') or ''}: {c.get('summary') or ''}")
        for f in (page.get("facts") or [])[:4]:
            out.append(f"• {f['statement']}")
    words = " ".join(re.findall(r"\w{4,}", e["title"]))[:100]
    if words:
        for f in mem.facts(words, current_only=True, limit=4):
            out.append(f"• {f['statement']}")
    for p in mem.open_promises()[:20]:
        if any(n.lower() in (p["statement"] + p["subject"]).lower() for n in json.loads(e["people"] or "[]")):
            out.append(f"Open promise: {p['statement']}")
    return "\n".join(dict.fromkeys(out))


def notes_for(mem, e, cfg=None):
    convs = [c for c in mem.conversations(since_ms=e["start_ms"] - 600_000, until_ms=e["end_ms"] + 600_000)
             if c.get("summary")]
    if not convs:
        return None
    out = [f"📝 Notes from {e['title']}"]
    for c in convs:
        out.append(f"{c.get('title') or ''}: {c['summary']}")
        for f in mem.db.execute("SELECT statement FROM facts WHERE conversation_id=? AND kind='promise'", (c["id"],)):
            out.append(f"• Promise: {f[0]}")
    return "\n".join(out)


def tick(mem, cfg=None, send=None):
    """Every few minutes: briefs 30 min before, start/end rule triggers, notes after."""
    import rules
    ensure(mem)
    cfg = cfg or config()
    out = []
    for e in [dict(r) for r in mem.db.execute("SELECT * FROM events WHERE status='added' AND end_ms > ? - 7200000",
                                              (now(),))]:
        if not e["briefed"] and 0 <= e["start_ms"] - now() <= 35 * 60_000:
            out.append(hands.propose(mem, "meetings", "notice", f"Brief: {e['title']}", brief_for(mem, e, cfg),
                                     {"event": e["id"]}, needs=1, send=send))
            with mem.db:
                mem.db.execute("UPDATE events SET briefed=1 WHERE id=?", (e["id"],))
        if not e["started"] and e["start_ms"] <= now() < e["end_ms"]:
            with mem.db:
                mem.db.execute("UPDATE events SET started=1 WHERE id=?", (e["id"],))
            out += rules.emit(mem, "event", {"title": e["title"], "where": e["place"]}, send)
        if not e["ended"] and now() >= e["end_ms"]:
            with mem.db:
                mem.db.execute("UPDATE events SET ended=1 WHERE id=?", (e["id"],))
            out += rules.emit(mem, "event_end", {"title": e["title"], "where": e["place"]}, send)
        if not e["noted"] and now() >= e["end_ms"] + 20 * 60_000:
            text = notes_for(mem, e, cfg)
            with mem.db:
                mem.db.execute("UPDATE events SET noted=1 WHERE id=?", (e["id"],))
            if text:
                out.append(hands.propose(mem, "meetings", "notice", f"Notes: {e['title']}", text, {"event": e["id"]},
                                         needs=1, send=send))
    return out
