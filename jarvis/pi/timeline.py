"""Your life on one timeline: places, health, money and laptop, beside conversations and notes.

Location: the OwnTracks app (HTTP mode) posts your position to the Pi; stays of 10+ minutes become
visits, visits near a place you named get its name, and "remind me at the lab" fires when you arrive.
A Google Maps Timeline export can be imported (import_google_timeline).
Health: daily numbers from Health Connect (sleep, steps, heart rate, exercise), sent by the phone app.
Money: bank and UPI SMS, parsed into a read-only ledger. Messages with one-time passwords are refused
even if the phone sends one. Nothing here can move money.
Laptop: activity events rolled up into one searchable note per hour.
"""
import json
import math
import re
import time
from datetime import datetime, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS locations(ts_ms INTEGER, lat REAL, lon REAL, acc REAL, source TEXT);
CREATE INDEX IF NOT EXISTS loc_ts ON locations(ts_ms);
CREATE TABLE IF NOT EXISTS places(id INTEGER PRIMARY KEY, name TEXT, lat REAL, lon REAL, radius_m REAL DEFAULT 150);
CREATE TABLE IF NOT EXISTS visits(id INTEGER PRIMARY KEY, place_id INTEGER, lat REAL, lon REAL, start_ms INTEGER,
  end_ms INTEGER, points INTEGER);
CREATE INDEX IF NOT EXISTS visit_time ON visits(start_ms);
CREATE TABLE IF NOT EXISTS place_reminders(id INTEGER PRIMARY KEY, place_id INTEGER, text TEXT, created_ms INTEGER,
  done_ms INTEGER);
CREATE TABLE IF NOT EXISTS health_daily(day TEXT PRIMARY KEY, steps INTEGER, sleep_min INTEGER, sleep_start_ms INTEGER,
  sleep_end_ms INTEGER, rest_hr REAL, avg_hr REAL, min_hr REAL, max_hr REAL, exercise_min INTEGER, skin_temp REAL,
  raw TEXT, updated_ms INTEGER);
CREATE TABLE IF NOT EXISTS transactions(id INTEGER PRIMARY KEY, ts_ms INTEGER, amount REAL, direction TEXT,
  account TEXT, counterparty TEXT, mode TEXT, balance REAL, category TEXT, ref TEXT, sms_id TEXT UNIQUE, raw TEXT);
CREATE INDEX IF NOT EXISTS tx_time ON transactions(ts_ms);
CREATE TABLE IF NOT EXISTS laptop_events(ts_ms INTEGER, app TEXT, window TEXT, text TEXT);
CREATE INDEX IF NOT EXISTS lap_ts ON laptop_events(ts_ms);
CREATE TABLE IF NOT EXISTS laptop_hours(hour_ms INTEGER PRIMARY KEY, note_id INTEGER);
"""
STAY_RADIUS_M, STAY_MIN_MS = 100, 10 * 60_000


def ensure(mem):
    if not getattr(mem, "_timeline", False):
        mem.db.executescript(SCHEMA)
        mem._timeline = True
    return mem


def now():
    return int(time.time() * 1000)


def distance_m(lat1, lon1, lat2, lon2):
    r = 6_371_000
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


# ---------------------------------------------------------------------- location
def add_points(mem, points, source="owntracks"):
    """points: [(ts_ms, lat, lon, acc)]. Very inaccurate fixes (over 500 m) are ignored."""
    ensure(mem)
    good = [p for p in points if p[3] is None or p[3] <= 500]
    with mem.db:
        mem.db.executemany("INSERT INTO locations VALUES (?,?,?,?,?)", [(*p, source) for p in good])
    return len(good)


def ingest_owntracks(mem, payload, notify=None):
    """One OwnTracks HTTP message. Returns the list OwnTracks expects back (always empty here)."""
    ensure(mem)
    msgs = payload if isinstance(payload, list) else [payload]
    for m in msgs:
        if not isinstance(m, dict) or m.get("_type") != "location":
            continue
        try:
            ts, lat, lon = int(m["tst"]) * 1000, float(m["lat"]), float(m["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        before = place_at(mem, *last_point(mem)[1:3]) if last_point(mem) else None
        add_points(mem, [(ts, lat, lon, float(m.get("acc") or 0) or None)])
        arrived = place_at(mem, lat, lon)
        if arrived and (not before or before["id"] != arrived["id"]):
            _emit(mem, "arrival", {"place": arrived["name"]})
            for r in due_reminders(mem, arrived["id"]):
                if notify:
                    notify(f"📍 At {arrived['name']}: {r['text']}")
                with mem.db:
                    mem.db.execute("UPDATE place_reminders SET done_ms=? WHERE id=?", (now(), r["id"]))
    update_visits(mem)
    return []


def last_point(mem):
    ensure(mem)
    row = mem.db.execute("SELECT ts_ms, lat, lon FROM locations ORDER BY ts_ms DESC LIMIT 1").fetchone()
    return tuple(row) if row else None


def update_visits(mem, since_ms=None):
    """Stays of STAY_MIN_MS within STAY_RADIUS_M become visits. Recomputed for the last 36 hours."""
    ensure(mem)
    since_ms = since_ms if since_ms is not None else now() - 36 * 3_600_000
    pts = mem.db.execute("SELECT ts_ms, lat, lon FROM locations WHERE ts_ms >= ? ORDER BY ts_ms", (since_ms,)).fetchall()
    found, cur = [], []
    for ts, lat, lon in pts:
        if cur:
            clat = sum(p[1] for p in cur) / len(cur)
            clon = sum(p[2] for p in cur) / len(cur)
            if distance_m(clat, clon, lat, lon) <= STAY_RADIUS_M:
                cur.append((ts, lat, lon))
                continue
            if cur[-1][0] - cur[0][0] >= STAY_MIN_MS:
                found.append(cur)
        cur = [(ts, lat, lon)]
    if cur and cur[-1][0] - cur[0][0] >= STAY_MIN_MS:
        found.append(cur)
    with mem.db:
        mem.db.execute("DELETE FROM visits WHERE start_ms >= ?", (since_ms,))
        for c in found:
            lat = sum(p[1] for p in c) / len(c)
            lon = sum(p[2] for p in c) / len(c)
            place = place_at(mem, lat, lon)
            mem.db.execute("INSERT INTO visits(place_id, lat, lon, start_ms, end_ms, points) VALUES (?,?,?,?,?,?)",
                           (place["id"] if place else None, lat, lon, c[0][0], c[-1][0], len(c)))
    return len(found)


def place_at(mem, lat, lon):
    """The named place whose circle contains this point (the nearest, if several)."""
    ensure(mem)
    if lat is None:
        return None
    best = None
    for r in mem.db.execute("SELECT * FROM places"):
        d = distance_m(lat, lon, r["lat"], r["lon"])
        if d <= r["radius_m"] and (best is None or d < best[0]):
            best = (d, dict(r))
    return best[1] if best else None


def name_place(mem, name, lat=None, lon=None, radius_m=150):
    """Name a place: at a given point, or where you are now."""
    ensure(mem)
    if lat is None:
        lp = last_point(mem)
        if not lp:
            raise ValueError("no location recorded yet")
        _, lat, lon = lp
    existing = mem.db.execute("SELECT id FROM places WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
    with mem.db:
        if existing:
            mem.db.execute("UPDATE places SET lat=?, lon=?, radius_m=? WHERE id=?", (lat, lon, radius_m, existing[0]))
            pid = existing[0]
        else:
            pid = mem.db.execute("INSERT INTO places(name, lat, lon, radius_m) VALUES (?,?,?,?)",
                                 (name.strip()[:80], lat, lon, radius_m)).lastrowid
    # relabel visits near it
    for v in mem.db.execute("SELECT id, lat, lon FROM visits WHERE place_id IS NULL").fetchall():
        if distance_m(v["lat"], v["lon"], lat, lon) <= radius_m:
            with mem.db:
                mem.db.execute("UPDATE visits SET place_id=? WHERE id=?", (pid, v["id"]))
    try:
        import brain
        brain.upsert_entity(brain.ensure(mem), "place", name)
    except Exception:  # noqa: BLE001
        pass
    return pid


def find_place(mem, name):
    ensure(mem)
    row = mem.db.execute("SELECT * FROM places WHERE name = ? COLLATE NOCASE", (name.strip(),)).fetchone()
    if row:
        return dict(row)
    row = mem.db.execute("SELECT * FROM places WHERE name LIKE ? COLLATE NOCASE", (f"%{name.strip()}%",)).fetchone()
    return dict(row) if row else None


def remind_at(mem, place_name, text):
    ensure(mem)
    place = find_place(mem, place_name)
    if not place:
        raise ValueError(f"no place called {place_name}; name it first with /here {place_name}")
    with mem.db:
        mem.db.execute("INSERT INTO place_reminders(place_id, text, created_ms) VALUES (?,?,?)",
                       (place["id"], text.strip()[:400], now()))
    return place


def due_reminders(mem, place_id):
    ensure(mem)
    return [dict(r) for r in mem.db.execute("SELECT * FROM place_reminders WHERE place_id=? AND done_ms IS NULL",
                                            (place_id,))]


def visits(mem, since_ms, until_ms):
    ensure(mem)
    return [dict(r) for r in mem.db.execute(
        "SELECT v.*, p.name FROM visits v LEFT JOIN places p ON p.id = v.place_id "
        "WHERE v.end_ms >= ? AND v.start_ms < ? ORDER BY v.start_ms", (since_ms, until_ms))]


def last_visit(mem, place_name):
    ensure(mem)
    place = find_place(mem, place_name)
    if not place:
        return None, None
    row = mem.db.execute("SELECT * FROM visits WHERE place_id=? ORDER BY start_ms DESC LIMIT 1", (place["id"],)).fetchone()
    return place, (dict(row) if row else None)


def _latlng(text):
    m = re.findall(r"-?\d+(?:\.\d+)?", str(text or ""))
    return (float(m[0]), float(m[1])) if len(m) >= 2 else (None, None)


def _iso_ms(text):
    return int(datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp() * 1000)


def import_google_timeline(mem, data):
    """Google Maps Timeline exports: the on-device "semanticSegments" format and the older Takeout
    "timelineObjects" format. Visits become points at their start and end, so visits are rebuilt."""
    ensure(mem)
    pts = []
    for seg in data.get("semanticSegments", []) if isinstance(data, dict) else []:
        try:
            if "visit" in seg:
                lat, lon = _latlng(seg["visit"]["topCandidate"]["placeLocation"].get("latLng"))
                if lat is not None:
                    pts += [(_iso_ms(seg["startTime"]), lat, lon, None), (_iso_ms(seg["endTime"]), lat, lon, None)]
            for p in seg.get("timelinePath", []):
                lat, lon = _latlng(p.get("point"))
                if lat is not None:
                    pts.append((_iso_ms(p["time"]), lat, lon, None))
        except (KeyError, ValueError, TypeError):
            continue
    for obj in data.get("timelineObjects", []) if isinstance(data, dict) else []:
        pv = obj.get("placeVisit")
        if not pv:
            continue
        try:
            loc, dur = pv["location"], pv["duration"]
            lat, lon = loc["latitudeE7"] / 1e7, loc["longitudeE7"] / 1e7
            a, b = _iso_ms(dur["startTimestamp"]), _iso_ms(dur["endTimestamp"])
            pts += [(a, lat, lon, None), (b, lat, lon, None)]
            if loc.get("name") and not find_place(mem, loc["name"]):
                name_place(mem, loc["name"], lat, lon)
        except (KeyError, ValueError, TypeError):
            continue
    n = add_points(mem, sorted(pts), source="google-timeline")
    if pts:
        update_visits(mem, since_ms=min(p[0] for p in pts))
    return n


# ---------------------------------------------------------------------- health
def ingest_health(mem, payload):
    """{"days": [{"day": "2027-01-02", "steps": 8123, "sleep": [{"start": ms, "end": ms}],
       "heart_rate": {"avg": 72, "min": 52, "max": 140, "resting": 58}, "exercise_min": 35, "skin_temp": 0.2}]}"""
    ensure(mem)
    n = 0
    for d in payload.get("days", []):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(d.get("day", ""))):
            continue
        sleeps = [s for s in d.get("sleep") or [] if s.get("end", 0) > s.get("start", 0)]
        hr = d.get("heart_rate") or {}
        with mem.db:
            mem.db.execute(
                "INSERT OR REPLACE INTO health_daily VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (d["day"], d.get("steps"), sum((s["end"] - s["start"]) // 60_000 for s in sleeps) if sleeps else None,
                 min((s["start"] for s in sleeps), default=None), max((s["end"] for s in sleeps), default=None),
                 hr.get("resting"), hr.get("avg"), hr.get("min"), hr.get("max"), d.get("exercise_min"),
                 d.get("skin_temp"), json.dumps(d)[:20000], now()))
        n += 1
    return n


def health_days(mem, since_day, until_day):
    ensure(mem)
    return [dict(r) for r in mem.db.execute("SELECT * FROM health_daily WHERE day >= ? AND day <= ? ORDER BY day",
                                            (since_day, until_day))]


# ---------------------------------------------------------------------- money
OTP = re.compile(r"\b(otp|one[- ]time password|verification code|do not share|never share|cvv|pin\b)", re.I)
AMOUNT = re.compile(r"(?:rs\.?|inr|₹)\s*([\d,]+(?:\.\d{1,2})?)", re.I)
BARE_AMOUNT = re.compile(r"\b(?:debited|credited|paid|sent|received)\s+(?:by|with|for|of)?\s*([\d,]+(?:\.\d{1,2})?)\b", re.I)
DEBIT = re.compile(r"\b(debited|spent|paid|sent|withdrawn|purchase|transferred to|dr\.?)\b", re.I)
CREDIT = re.compile(r"\b(credited|received|deposited|refund(?:ed)?|cr\.?)\b", re.I)
ACCOUNT = re.compile(r"(?:a/?c|acct|account|card)\s*(?:no\.?|number|ending(?: with)?)?\s*[:.]?\s*[xX*]*\s*(\d{3,6})", re.I)
BALANCE = re.compile(r"(?:avl\.?\s*bal(?:ance)?|available balance|bal(?:ance)?)\s*(?:is)?\s*[:.]?\s*(?:rs\.?|inr|₹)?\s*([\d,]+(?:\.\d{1,2})?)", re.I)
REF = re.compile(r"(?:upi\s*(?:ref(?:erence)?|txn)?(?:\s*no\.?)?|ref(?:erence)?\s*(?:no\.?|id)?|txn\s*id)\s*[:.]?\s*(\w{6,22})", re.I)
PARTY = [re.compile(p, re.I) for p in (
    r"\bto\s+vpa\s+([\w.\-]+@[\w.\-]+)", r"\bvpa\s+([\w.\-]+@[\w.\-]+)", r"\bfrom\s+vpa\s+([\w.\-]+@[\w.\-]+)",
    r"\b(?:to|towards)\s+([A-Za-z][\w .&'-]{1,40}?)(?=\s+(?:on|via|ref|upi|for|from|\.|,|$))",
    r"\bat\s+([A-Za-z0-9][\w .&*'-]{1,40}?)(?=\s+(?:on|via|ref|\.|,|$))",
    r"\bfrom\s+([A-Za-z][\w .&'-]{1,40}?)(?=\s+(?:on|via|ref|upi|\.|,|$))",
    r"([\w.\-]+@[\w.\-]+)")]
CATEGORIES = {
    "food": ("zomato", "swiggy", "restaurant", "cafe", "dominos", "mcdonald", "kfc", "canteen", "blinkit", "zepto"),
    "transport": ("uber", "ola", "rapido", "metro", "petrol", "fuel", "indianoil", "hpcl", "bpcl", "fastag"),
    "shopping": ("amazon", "flipkart", "myntra", "ajio", "meesho", "nykaa", "dmart", "bigbasket"),
    "travel": ("irctc", "makemytrip", "goibibo", "indigo", "airindia", "vistara", "redbus", "ixigo"),
    "bills": ("electricity", "bescom", "mseb", "adani", "jio", "airtel", "vodafone", "vi ", "bsnl", "broadband", "gas"),
    "subscriptions": ("netflix", "spotify", "prime", "hotstar", "youtube", "apple", "google", "claude", "openai"),
    "health": ("pharmacy", "apollo", "medplus", "1mg", "hospital", "clinic", "pharmeasy"),
    "education": ("iit", "fees", "coursera", "udemy", "books"),
}


def parse_bank_sms(body, sender=""):
    """A bank or UPI SMS -> a transaction dict, or None if it isn't one (or is an OTP message)."""
    if not body or OTP.search(body):
        return None
    amount = AMOUNT.search(body) or BARE_AMOUNT.search(body)   # SBI's UPI messages often omit "Rs"
    if not amount:
        return None
    d, c = DEBIT.search(body), CREDIT.search(body)
    if not d and not c:
        return None
    direction = "debit" if d and (not c or d.start() < c.start()) else "credit"
    value = float(amount.group(1).replace(",", ""))
    party = None
    for p in PARTY:
        m = p.search(body)
        if m:
            cand = m.group(1).strip(" .")
            if not re.fullmatch(r"(?i)(a/?c|your|you|account|card|bank|upi|rs|inr)\b.*", cand):
                party = cand[:60]
                break
    low = (body + " " + (party or "")).lower()
    mode = next((m.upper() for m in ("upi", "neft", "imps", "rtgs", "atm") if m in low), "CARD" if "card" in low else None)
    acct, bal, ref = ACCOUNT.search(body), BALANCE.search(body), REF.search(body)
    if not (acct or bal or ref or "upi" in low):
        return None  # an advert ("get Rs 5000 credited instantly") has no account, balance or reference
    category = next((k for k, words in CATEGORIES.items() if any(w in low for w in words)), "other")
    return {"amount": value, "direction": direction, "account": acct.group(1) if acct else None,
            "counterparty": party, "mode": mode, "balance": float(bal.group(1).replace(",", "")) if bal else None,
            "ref": ref.group(1) if ref else None, "category": category if direction == "debit" else "income",
            "sender": sender}


def ingest_sms(mem, messages):
    """[{"id", "address", "body", "date_ms"}] from the phone. Returns how many became transactions."""
    ensure(mem)
    n = 0
    for m in messages:
        tx = parse_bank_sms(str(m.get("body", "")), str(m.get("address", "")))
        if not tx:
            continue
        with mem.db:
            cur = mem.db.execute(
                "INSERT OR IGNORE INTO transactions(ts_ms, amount, direction, account, counterparty, mode, balance, "
                "category, ref, sms_id, raw) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (int(m.get("date_ms") or now()), tx["amount"], tx["direction"], tx["account"], tx["counterparty"],
                 tx["mode"], tx["balance"], tx["category"], tx["ref"], str(m.get("id") or f"{m.get('date_ms')}-{hash(m.get('body'))}"),
                 str(m.get("body"))[:600]))
            n += cur.rowcount
        if cur.rowcount:
            _emit(mem, "transaction", {**tx, "tx_id": cur.lastrowid})
    return n


def _emit(mem, trigger, data):
    """Your automations (rules.py) hear about new payments and arrivals. Never fails the ingest."""
    try:
        import brief
        import rules
        rules.emit(mem, trigger, data, brief.send)
    except Exception as e:  # noqa: BLE001
        print(f"rules {trigger}: {e}")


def money_summary(mem, since_ms, until_ms):
    ensure(mem)
    rows = [dict(r) for r in mem.db.execute("SELECT * FROM transactions WHERE ts_ms >= ? AND ts_ms < ? ORDER BY ts_ms",
                                            (since_ms, until_ms))]
    spent = sum(r["amount"] for r in rows if r["direction"] == "debit")
    received = sum(r["amount"] for r in rows if r["direction"] == "credit")
    by_cat, by_party = {}, {}
    for r in rows:
        if r["direction"] == "debit":
            by_cat[r["category"]] = by_cat.get(r["category"], 0) + r["amount"]
            key = r["counterparty"] or "unknown"
            by_party[key] = by_party.get(key, 0) + r["amount"]
    return {"spent": round(spent, 2), "received": round(received, 2), "count": len(rows),
            "by_category": dict(sorted(by_cat.items(), key=lambda kv: -kv[1])),
            "top_payees": sorted(by_party.items(), key=lambda kv: -kv[1])[:8], "transactions": rows}


def subscriptions(mem):
    """Payees paid a similar amount in at least two months, about a month apart."""
    ensure(mem)
    rows = mem.db.execute("SELECT counterparty, amount, ts_ms FROM transactions WHERE direction='debit' "
                          "AND counterparty IS NOT NULL ORDER BY ts_ms").fetchall()
    by = {}
    for r in rows:
        by.setdefault(r["counterparty"].lower(), []).append((r["ts_ms"], r["amount"], r["counterparty"]))
    out = []
    for key, items in by.items():
        for (t1, a1, name), (t2, a2, _) in zip(items, items[1:]):
            gap = (t2 - t1) / 86_400_000
            if 25 <= gap <= 35 and abs(a2 - a1) <= 0.1 * max(a1, a2):
                out.append({"payee": name, "amount": a2, "last_ms": t2, "every_days": round(gap)})
                break
    return out


# ---------------------------------------------------------------------- laptop
def ingest_laptop(mem, events):
    """[{"ts_ms", "app", "window", "text"}] from the laptop sync. Whole past hours become one note each."""
    ensure(mem)
    with mem.db:
        mem.db.executemany("INSERT INTO laptop_events VALUES (?,?,?,?)",
                           [(int(e["ts_ms"]), str(e.get("app", ""))[:80], str(e.get("window", ""))[:200],
                             str(e.get("text", ""))[:2000]) for e in events if e.get("ts_ms")])
    return rollup_laptop(mem)


def rollup_laptop(mem):
    ensure(mem)
    hour = 3_600_000
    done = {r[0] for r in mem.db.execute("SELECT hour_ms FROM laptop_hours")}
    hours = {r[0] // hour * hour for r in mem.db.execute("SELECT ts_ms FROM laptop_events")}
    n = 0
    for h in sorted(hours - done):
        if h + hour > now():
            continue  # the hour isn't over yet
        rows = mem.db.execute("SELECT app, window FROM laptop_events WHERE ts_ms >= ? AND ts_ms < ?", (h, h + hour)).fetchall()
        apps = {}
        for r in rows:
            apps.setdefault(r["app"] or "?", set()).add(r["window"] or "")
        parts = [f"{app}: {', '.join(sorted(w for w in wins if w)[:4])}" for app, wins in
                 sorted(apps.items(), key=lambda kv: -len(kv[1]))[:6]]
        note = mem.add_note("On the laptop: " + "; ".join(parts), h, source="laptop")
        with mem.db:
            mem.db.execute("INSERT INTO laptop_hours VALUES (?,?)", (h, note))
        n += 1
    return n


# ---------------------------------------------------------------------- the day
def day_items(mem, since_ms, until_ms, cfg=None):
    """Everything on the timeline in a time range, as uniform items, oldest first."""
    from common import local, stamp
    ensure(mem)
    items = []
    for c in mem.conversations(since_ms, until_ms, limit=200):
        items.append({"type": "conversation", "id": c["id"], "start_ms": c["start_ms"], "end_ms": c["end_ms"],
                      "title": c.get("title") or "Conversation", "detail": c.get("summary") or ""})
    for n in mem.db.execute("SELECT * FROM segments WHERE source != 'audio' AND start_ms >= ? AND start_ms < ?",
                            (since_ms, until_ms)):
        kind = "laptop" if n["source"] == "laptop" else "note"
        items.append({"type": kind, "id": n["id"], "start_ms": n["start_ms"], "end_ms": n["end_ms"],
                      "title": "Laptop" if kind == "laptop" else "Note", "detail": n["text"]})
    for v in visits(mem, since_ms, until_ms):
        name = v.get("name") or f"a place at {v['lat']:.4f}, {v['lon']:.4f}"
        items.append({"type": "visit", "id": v["id"], "start_ms": v["start_ms"], "end_ms": v["end_ms"],
                      "title": f"At {name}", "detail": f"{(v['end_ms'] - v['start_ms']) // 60_000} min",
                      "named": bool(v.get("name"))})
    for t in mem.db.execute("SELECT * FROM transactions WHERE ts_ms >= ? AND ts_ms < ?", (since_ms, until_ms)):
        sign = "−" if t["direction"] == "debit" else "+"
        items.append({"type": "payment", "id": t["id"], "start_ms": t["ts_ms"], "end_ms": t["ts_ms"],
                      "title": f"{sign}₹{t['amount']:,.0f} {t['counterparty'] or ''}".strip(),
                      "detail": f"{t['category']} · {t['mode'] or ''}".strip(" ·")})
    d0 = local(since_ms, cfg).strftime("%Y-%m-%d")
    d1 = local(until_ms - 1, cfg).strftime("%Y-%m-%d")
    for h in health_days(mem, d0, d1):
        bits = []
        if h["sleep_min"]:
            bits.append(f"slept {h['sleep_min'] // 60} h {h['sleep_min'] % 60} min")
        if h["steps"]:
            bits.append(f"{h['steps']:,} steps")
        if h["rest_hr"]:
            bits.append(f"resting heart rate {h['rest_hr']:.0f}")
        if h["exercise_min"]:
            bits.append(f"{h['exercise_min']} min exercise")
        when = h["sleep_end_ms"] or since_ms
        items.append({"type": "health", "id": h["day"], "start_ms": when, "end_ms": when, "title": "Health",
                      "detail": ", ".join(bits)})
    try:
        import photos
        for p in photos.between(photos.ensure(mem), since_ms, until_ms):
            items.append({"type": "photo", "id": p["id"], "start_ms": p["ts_ms"], "end_ms": p["ts_ms"],
                          "title": "Photo", "detail": (p.get("caption") or p.get("text") or "")[:120]})
    except Exception:  # noqa: BLE001
        pass
    try:
        import library
        for d in library.documents(mem, since_ms, until_ms):
            items.append({"type": "document", "id": d["id"], "start_ms": d["added_ms"], "end_ms": d["added_ms"],
                          "title": d["title"], "detail": d.get("summary") or d["kind"]})
    except Exception:  # noqa: BLE001
        pass
    return sorted(items, key=lambda i: (i["start_ms"], i["type"]))


def episodes(items, gap_ms=10 * 60_000):
    """Items that overlap or follow within gap_ms form one episode (a conversation at a place, a payment
    right after it...), the way OmniQuery joins scattered memories into one event."""
    out = []
    for it in items:
        if it["type"] == "health":
            out.append({"start_ms": it["start_ms"], "end_ms": it["end_ms"], "items": [it]})
            continue
        if out and out[-1]["items"][0]["type"] != "health" and it["start_ms"] <= out[-1]["end_ms"] + gap_ms:
            out[-1]["items"].append(it)
            out[-1]["end_ms"] = max(out[-1]["end_ms"], it["end_ms"])
        else:
            out.append({"start_ms": it["start_ms"], "end_ms": it["end_ms"], "items": [it]})
    return out


def context_for(mem, times, cfg=None):
    """For answers: where you were and what you paid around the moments being cited."""
    from common import stamp
    ensure(mem)
    out, seen = [], set()
    for t in times:
        for v in mem.db.execute("SELECT v.*, p.name FROM visits v LEFT JOIN places p ON p.id = v.place_id "
                                "WHERE v.start_ms <= ? AND v.end_ms >= ?", (t + 5 * 60_000, t - 5 * 60_000)):
            key = ("v", v["id"])
            if key not in seen:
                seen.add(key)
                name = v["name"] or f"an unnamed place ({v['lat']:.4f}, {v['lon']:.4f})"
                out.append(f"{stamp(v['start_ms'], cfg)} to {stamp(v['end_ms'], cfg)[-5:]}: you were at {name}")
        for tx in mem.db.execute("SELECT * FROM transactions WHERE ts_ms BETWEEN ? AND ?", (t - 30 * 60_000, t + 30 * 60_000)):
            key = ("t", tx["id"])
            if key not in seen:
                seen.add(key)
                verb = "you paid" if tx["direction"] == "debit" else "you received"
                out.append(f"{stamp(tx['ts_ms'], cfg)}: {verb} ₹{tx['amount']:,.0f}"
                           + (f" {'to' if tx['direction'] == 'debit' else 'from'} {tx['counterparty']}" if tx["counterparty"] else ""))
    return out[:12]


def day_lines(mem, lo, hi, cfg=None):
    """For the nightly reflection: places, health and money of the day, as lines."""
    items = [i for i in day_items(mem, lo, hi, cfg) if i["type"] in ("visit", "health", "payment", "document")]
    from common import stamp
    return [f"[{i['type']}] {stamp(i['start_ms'], cfg)[-5:]} {i['title']} {i['detail']}".strip() for i in items][:60]


if __name__ == "__main__":
    import sys
    from common import HOME
    from memory import Memory
    if len(sys.argv) == 3 and sys.argv[1] == "import":
        mem = Memory(HOME / "memory.db")
        n = import_google_timeline(mem, json.loads(open(sys.argv[2], encoding="utf-8").read()))
        print(f"imported {n} points; {len(visits(mem, 0, now()))} visits on the timeline")
    else:
        print("timeline.py import Timeline.json   (a Google Maps Timeline export)")
