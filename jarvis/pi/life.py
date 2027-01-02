"""Beyond Jarvis, built on the same memory: DDP lab journal, learning drills, customer interviews,
the prototype queue, and the Accenture joining checklist. (The idea journal, brag document and founder
CRM live in brain.py; the startup radar and prototype builds run in research.py.)
"""
import json
import re
import secrets
import time
from datetime import datetime, timedelta

from common import config, local, stamp, tz
from llm import LLMError, complete, parse_json

SCHEMA = """
CREATE TABLE IF NOT EXISTS lab_journal(id INTEGER PRIMARY KEY, ts_ms INTEGER, text TEXT, source TEXT);
CREATE TABLE IF NOT EXISTS learn_items(id INTEGER PRIMARY KEY, topic TEXT, question TEXT, answer TEXT,
  ease REAL DEFAULT 2.5, interval_days INTEGER DEFAULT 0, reps INTEGER DEFAULT 0, due_day TEXT, last_grade INTEGER,
  asked_ms INTEGER, message_id INTEGER);
CREATE TABLE IF NOT EXISTS interviews(id INTEGER PRIMARY KEY, person TEXT, start_ms INTEGER, end_ms INTEGER,
  result TEXT, created_ms INTEGER);
CREATE TABLE IF NOT EXISTS builds(id INTEGER PRIMARY KEY, spec TEXT, slug TEXT, key TEXT, status TEXT,
  created_ms INTEGER, done_ms INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS joining(id INTEGER PRIMARY KEY, item TEXT, done INTEGER DEFAULT 0, created_ms INTEGER);
CREATE TABLE IF NOT EXISTS settings_kv(key TEXT PRIMARY KEY, value TEXT);
"""
DEFAULT_TOPICS = [
    "Python for data work (pandas, numpy)", "SQL: joins, aggregation and window functions",
    "Statistics: distributions, hypothesis tests, confidence intervals",
    "Machine learning basics: bias and variance, regularisation, validation",
    "Building LLM apps: retrieval, prompting, evaluation", "Cloud data services fundamentals (storage, warehouses, pipelines)",
    "Data modelling and ETL design", "Consulting skills: structuring a problem, presenting findings",
]


def ensure(mem):
    if not getattr(mem, "_life", False):
        mem.db.executescript(SCHEMA)
        mem._life = True
    return mem


def now():
    return int(time.time() * 1000)


def kv_get(mem, key, default=None):
    ensure(mem)
    row = mem.db.execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def kv_set(mem, key, value):
    ensure(mem)
    with mem.db:
        mem.db.execute("INSERT OR REPLACE INTO settings_kv VALUES (?, ?)", (key, json.dumps(value)))


# ---------------------------------------------------------------------- DDP lab journal
def lab_entry(mem, text, when=None, source="voice note"):
    ensure(mem)
    with mem.db:
        return mem.db.execute("INSERT INTO lab_journal(ts_ms, text, source) VALUES (?,?,?)",
                              (when or now(), text.strip()[:4000], source)).lastrowid


def lab_entries(mem, since_ms=None):
    ensure(mem)
    return [dict(r) for r in mem.db.execute("SELECT * FROM lab_journal WHERE ts_ms >= ? ORDER BY ts_ms",
                                            (since_ms or 0,))]


DDP_PROMPT = """Draft the owner's weekly DDP (dual degree project) progress update to their guide, from the
lab journal and notes below. Plain, specific, first person, under 250 words: what was done (with numbers),
results so far, problems, and the plan for next week. Days left: report due {report}, presentation {talk}.

LAB JOURNAL:
{journal}

RELATED NOTES AND REFLECTIONS:
{notes}

Reply with JSON only: {{"subject": "email subject line", "body": "the update"}}"""


def ddp_weekly(mem, cfg=None, report_day="2027-06-23", talk_day="2027-06-30"):
    import brain
    cfg = cfg or config()
    since = now() - 7 * 86_400_000
    journal = "\n".join(f"{stamp(e['ts_ms'], cfg)}: {e['text']}" for e in lab_entries(mem, since))
    if not journal:
        return None
    notes = "\n".join(r["text"] for r in brain.search_reflections(brain.ensure(mem), "DDP lab experiment results", limit=6))
    today = datetime.now(tz(cfg)).date()
    left = lambda d: f"{d} ({(datetime.strptime(d, '%Y-%m-%d').date() - today).days} days)"
    reply = parse_json(complete(DDP_PROMPT.format(report=left(report_day), talk=left(talk_day), journal=journal[:12000],
                                                  notes=notes[:4000] or "none"), cfg))
    return {"subject": str(reply.get("subject", "Weekly DDP update")), "body": str(reply.get("body", ""))}


# ---------------------------------------------------------------------- learning drills (spaced repetition)
def topics(mem):
    return kv_get(mem, "learning_topics", DEFAULT_TOPICS)


def set_topics(mem, items):
    kv_set(mem, "learning_topics", [t.strip() for t in items if t.strip()])


DRILL = """Write one short practice question for someone starting an AI & Data consulting role, on this topic:
{topic}. It should be answerable in 2-4 sentences and test understanding, not trivia. Avoid repeating these
earlier questions: {avoid}

Reply with JSON only: {{"question": "...", "answer": "a model answer in 2-4 sentences"}}"""
GRADE = """Grade the learner's answer against the model answer, 0 (blank or wrong) to 5 (complete and correct).

QUESTION: {q}
MODEL ANSWER: {a}
LEARNER'S ANSWER: {mine}

Reply with JSON only: {{"grade": 0-5, "feedback": "1-2 sentences: what was right, what to add"}}"""


def next_drill(mem, cfg=None, today=None):
    """A due review, or a new question on the topic studied least recently."""
    ensure(mem)
    cfg = cfg or config()
    today = today or datetime.now(tz(cfg)).strftime("%Y-%m-%d")
    due = mem.db.execute("SELECT * FROM learn_items WHERE due_day <= ? ORDER BY due_day LIMIT 1", (today,)).fetchone()
    if due:
        return dict(due)
    counts = {t: 0 for t in topics(mem)}
    for r in mem.db.execute("SELECT topic, COUNT(*) n FROM learn_items GROUP BY topic"):
        if r["topic"] in counts:
            counts[r["topic"]] = r["n"]
    topic = min(counts, key=counts.get)
    avoid = [r["question"] for r in mem.db.execute("SELECT question FROM learn_items WHERE topic=? ORDER BY id DESC LIMIT 5",
                                                   (topic,))]
    reply = parse_json(complete(DRILL.format(topic=topic, avoid=json.dumps(avoid)), cfg))
    with mem.db:
        iid = mem.db.execute("INSERT INTO learn_items(topic, question, answer, due_day) VALUES (?,?,?,?)",
                             (topic, str(reply["question"]), str(reply["answer"]), today)).lastrowid
    return dict(mem.db.execute("SELECT * FROM learn_items WHERE id=?", (iid,)).fetchone())


def schedule(item, grade):
    """SM-2: good answers push the next review further out; a miss brings it back tomorrow."""
    ease, reps, interval = item["ease"], item["reps"], item["interval_days"]
    if grade < 3:
        reps, interval = 0, 1
    else:
        reps += 1
        interval = 1 if reps == 1 else 6 if reps == 2 else round(interval * ease)
    ease = max(1.3, ease + 0.1 - (5 - grade) * (0.08 + (5 - grade) * 0.02))
    return ease, reps, interval


def answer_drill(mem, item_id, text, cfg=None):
    ensure(mem)
    cfg = cfg or config()
    item = dict(mem.db.execute("SELECT * FROM learn_items WHERE id=?", (item_id,)).fetchone())
    reply = parse_json(complete(GRADE.format(q=item["question"], a=item["answer"], mine=text[:2000]), cfg))
    grade = max(0, min(5, int(reply.get("grade", 0))))
    ease, reps, interval = schedule(item, grade)
    due = (datetime.now(tz(cfg)) + timedelta(days=interval)).strftime("%Y-%m-%d")
    with mem.db:
        mem.db.execute("UPDATE learn_items SET ease=?, reps=?, interval_days=?, due_day=?, last_grade=? WHERE id=?",
                       (ease, reps, interval, due, grade, item_id))
    return {"grade": grade, "feedback": str(reply.get("feedback", "")), "model": item["answer"], "next_in_days": interval}


# ---------------------------------------------------------------------- customer interviews
INTERVIEW = """This is a customer interview the owner ran for a startup idea (transcribed automatically; Hindi
and English mixed). Lines marked "you" are the owner asking; "someone else" is the interviewee.

{lines}

Pull out what the interviewee actually said. Reply with JSON only:
{{"person": "name or role if said, else null",
  "pains": ["problems they described, in their words, one each"],
  "jobs": ["what they are trying to get done"],
  "current_solutions": ["what they use or do today"],
  "quotes": [{{"line": line id, "text": "a striking exact quote"}}],
  "themes": ["2-5 short theme labels, reusable across interviews, e.g. 'pricing', 'trust', 'time spent'"],
  "follow_up": "the one thing to ask or test next"}}"""


def interview_start(mem, person=""):
    ensure(mem)
    with mem.db:
        return mem.db.execute("INSERT INTO interviews(person, start_ms, created_ms) VALUES (?,?,?)",
                              (person.strip()[:80] or None, now(), now())).lastrowid


def open_interview(mem):
    ensure(mem)
    row = mem.db.execute("SELECT * FROM interviews WHERE end_ms IS NULL ORDER BY id DESC LIMIT 1").fetchone()
    return dict(row) if row else None


def interview_stop(mem, iid=None):
    ensure(mem)
    iv = open_interview(mem) if iid is None else dict(mem.db.execute("SELECT * FROM interviews WHERE id=?", (iid,)).fetchone())
    if not iv:
        return None
    with mem.db:
        mem.db.execute("UPDATE interviews SET end_ms=? WHERE id=?", (now(), iv["id"]))
    return iv["id"]


def interview_analyse(mem, iid, cfg=None):
    """Run after the audio is transcribed (the transcriber may lag the interview by some minutes)."""
    ensure(mem)
    cfg = cfg or config()
    iv = dict(mem.db.execute("SELECT * FROM interviews WHERE id=?", (iid,)).fetchone())
    rows = mem.db.execute("SELECT * FROM segments WHERE source='audio' AND start_ms >= ? AND start_ms < ? ORDER BY start_ms",
                          (iv["start_ms"] - 60_000, (iv["end_ms"] or now()) + 60_000)).fetchall()
    if not rows:
        return None
    lines = "\n".join(f"[{r['id']}] {'you' if r['speaker'] == 'me' else 'someone else'}: {r['text']}" for r in rows)
    result = parse_json(complete(INTERVIEW.format(lines=lines[:24000]), cfg))
    with mem.db:
        mem.db.execute("UPDATE interviews SET result=?, person=COALESCE(person, ?) WHERE id=?",
                       (json.dumps(result, ensure_ascii=False), result.get("person"), iid))
        mem.db.execute("UPDATE conversations SET kind='interview' WHERE id IN (SELECT DISTINCT conversation_id FROM "
                       "segments WHERE start_ms >= ? AND start_ms < ?)", (iv["start_ms"] - 60_000, (iv["end_ms"] or now()) + 60_000))
    return result


def problem_board(mem):
    """Themes across every analysed interview, most frequent first, with the pains and quotes behind them."""
    ensure(mem)
    themes = {}
    n = 0
    for r in mem.db.execute("SELECT * FROM interviews WHERE result IS NOT NULL"):
        res = json.loads(r["result"])
        n += 1
        who = res.get("person") or r["person"] or f"interview {r['id']}"
        for t in {str(x).strip().lower() for x in res.get("themes") or [] if str(x).strip()}:
            entry = themes.setdefault(t, {"theme": t, "interviews": 0, "people": [], "pains": [], "quotes": []})
            entry["interviews"] += 1
            entry["people"].append(who)
            entry["pains"] += res.get("pains") or []
            entry["quotes"] += [q.get("text") for q in res.get("quotes") or [] if isinstance(q, dict)]
    return n, sorted(themes.values(), key=lambda e: -e["interviews"])


# ---------------------------------------------------------------------- prototype queue
def queue_build(mem, spec):
    ensure(mem)
    slug = re.sub(r"[^a-z0-9]+", "-", spec.lower())[:40].strip("-") or "prototype"
    with mem.db:
        return mem.db.execute("INSERT INTO builds(spec, slug, key, status, created_ms) VALUES (?,?,?,?,?)",
                              (spec.strip()[:4000], slug, secrets.token_urlsafe(18), "queued", now())).lastrowid


def builds(mem, status=None):
    ensure(mem)
    sql = "SELECT * FROM builds" + (" WHERE status=?" if status else "") + " ORDER BY id DESC"
    return [dict(r) for r in mem.db.execute(sql, [status] if status else [])]


def build_by_key(mem, key):
    ensure(mem)
    row = mem.db.execute("SELECT * FROM builds WHERE key=?", (key,)).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------- Accenture joining checklist
def joining_add(mem, item):
    ensure(mem)
    with mem.db:
        return mem.db.execute("INSERT INTO joining(item, created_ms) VALUES (?,?)", (item.strip()[:300], now())).lastrowid


def joining_done(mem, iid):
    ensure(mem)
    with mem.db:
        return mem.db.execute("UPDATE joining SET done=1 WHERE id=?", (iid,)).rowcount


def joining_list(mem, cfg=None):
    ensure(mem)
    date = kv_get(mem, "joining_date")
    days = None
    if date:
        days = (datetime.strptime(date, "%Y-%m-%d").date() - datetime.now(tz(cfg or config())).date()).days
    return {"date": date, "days_left": days, "items": [dict(r) for r in mem.db.execute("SELECT * FROM joining ORDER BY done, id")]}
