"""Hands: memory turned into done work. Every action sits at one of five levels:

  1 notice               tells you (a bill due, a promise you made, a deadline creeping up)
  2 prepare              drafts, fills in, lays out; nothing leaves the Pi
  3 act after your tap   sends, books or runs after Allow on Telegram; messages and mail wait 30 s with Undo
  4 act within a rule    runs by itself under a rule you set; logged, and listed in the evening digest
  never                  moving money, trading, signing, final submits on portals, anything inside
                         Accenture's systems: refused here, whatever asks for it

Across every hand: a preview before acting, an audit log of everything done, a week of dry run for every
new rule (it says what it would have done), per-hand trust you raise or lower with /trust, and /stop on
Telegram pauses every hand at once.
"""
import json
import re
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS hand_actions(id INTEGER PRIMARY KEY, hand TEXT, kind TEXT, needs INTEGER, title TEXT,
  preview TEXT, payload TEXT, status TEXT, created_ms INTEGER, decided_ms INTEGER, due_ms INTEGER, done_ms INTEGER,
  result TEXT, rule_id INTEGER, message_id INTEGER, undo_s INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS hand_actions_status ON hand_actions(status, due_ms);
CREATE TABLE IF NOT EXISTS hand_log(id INTEGER PRIMARY KEY, action_id INTEGER, ts_ms INTEGER, event TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS hand_trust(hand TEXT PRIMARY KEY, level INTEGER);
CREATE TABLE IF NOT EXISTS hands_state(key TEXT PRIMARY KEY, value TEXT);
"""
LEVELS = {1: "notice", 2: "prepare", 3: "act after your tap", 4: "act within a rule"}
# hand: (what it does, highest level it may reach, starting level)
HANDS = {
    "followups": ("nudges for promises, yours and other people's", 3, 2),
    "mail": ("mail triage, reply drafts and sending", 3, 3),
    "calendar": ("events from conversation into your calendar", 4, 3),
    "meetings": ("a brief before each meeting, notes after", 2, 2),
    "crm": ("keep-in-touch reminders and birthdays", 2, 1),
    "money": ("bills, subscriptions, who owes whom, payment requests you pay yourself", 2, 1),
    "vault": ("expiry reminders for your documents", 1, 1),
    "lists": ("shopping and other lists from conversation", 4, 2),
    "research": ("research on demand, saved with sources", 2, 2),
    "drafts": ("documents drafted from your memory", 2, 2),
    "code": ("Claude Code jobs in your project folders; you approve the diff", 3, 3),
    "web": ("page watches: prices, availability, notices", 1, 1),
    "phone": ("alarms, timers, navigation and Do Not Disturb on your phone", 4, 3),
    "laptop": ("tasks on your laptop through Claude Code, in folders you allow", 3, 3),
    "rules": ("your automations", 4, 4),
}
NEVER_KINDS = {"pay", "transfer", "trade", "invest", "sign", "submit", "withdraw"}
# Links into Accenture's systems or your banking. (An email address isn't a system: mail to work addresses
# is only drafted, never sent, by the mail hand.)
NEVER_TEXT = re.compile(r"https?://[^\s\"']*accenture\.(?:com|net)|myaccenture|accenture\.sharepoint|\bupi pin\b|"
                        r"\bnet ?banking\b", re.I)
UNDO_S = 30
DRY_RUN_DAYS = 7


class NeverError(RuntimeError):
    """An action Jarvis never takes."""


def ensure(mem):
    if not getattr(mem, "_hands", False):
        mem.db.executescript(SCHEMA)
        mem._hands = True
    return mem


def now():
    return int(time.time() * 1000)


def _state(mem, key, default=None):
    row = ensure(mem).db.execute("SELECT value FROM hands_state WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _set_state(mem, key, value):
    with ensure(mem).db:
        mem.db.execute("INSERT OR REPLACE INTO hands_state VALUES (?, ?)", (key, json.dumps(value)))


def log(mem, action_id, event, detail=""):
    with ensure(mem).db:
        mem.db.execute("INSERT INTO hand_log(action_id, ts_ms, event, detail) VALUES (?,?,?,?)",
                       (action_id, now(), event, str(detail)[:2000]))


# ------------------------------------------------------------------ trust and the stop switch
def trust(mem, hand):
    row = ensure(mem).db.execute("SELECT level FROM hand_trust WHERE hand=?", (hand,)).fetchone()
    return row[0] if row else HANDS.get(hand, ("", 1, 1))[2]


def set_trust(mem, hand, level):
    if hand not in HANDS:
        raise ValueError(f"No hand called {hand}. Hands: {', '.join(HANDS)}")
    top = HANDS[hand][1]
    level = max(1, min(int(level), top))
    with ensure(mem).db:
        mem.db.execute("INSERT OR REPLACE INTO hand_trust VALUES (?, ?)", (hand, level))
    log(mem, None, "trust", f"{hand} -> {level}")
    return level


def paused(mem):
    return bool(_state(mem, "paused", False))


def stop(mem):
    _set_state(mem, "paused", True)
    log(mem, None, "stop", "every hand paused")


def go(mem):
    _set_state(mem, "paused", False)
    log(mem, None, "go", "hands resumed")
    held = [dict(r) for r in mem.db.execute("SELECT * FROM hand_actions WHERE status='held' ORDER BY id")]
    return held


# ------------------------------------------------------------------ proposing and deciding
def check_never(kind, title="", preview="", payload=None):
    verb = kind.split(".")[-1]
    if verb in NEVER_KINDS or kind.split(".")[0] in NEVER_KINDS:
        raise NeverError(f"Jarvis never does '{verb}': moving money, trading, signing and final submits are yours.")
    text = " ".join([title, preview, json.dumps(payload or {}, ensure_ascii=False)])
    if NEVER_TEXT.search(text):
        raise NeverError("Jarvis doesn't act inside Accenture's systems or your banking; do that yourself.")


def propose(mem, hand, kind, title, preview="", payload=None, needs=3, undo_s=0, send=None, rule_id=None):
    """Offer an action. needs: 1 notice, 2 prepare, 3 act. What happens depends on the hand's trust:
    an act below trust 3 is only prepared; at 3 it waits for your tap; a rule can run it (level 4).
    Returns the action row."""
    ensure(mem)
    if hand not in HANDS:
        raise ValueError(f"unknown hand {hand}")
    try:
        check_never(kind, title, preview, payload)
    except NeverError as e:
        log(mem, None, "refused", f"{hand}/{kind}: {title}: {e}")
        raise
    level = trust(mem, hand)
    status = {1: "noticed", 2: "prepared"}.get(needs, "asked")
    if needs >= 3 and level < 3:
        status = "prepared"             # below trust 3 an act is only prepared; /trust raises it
    if rule_id is not None and needs >= 3:
        status = "auto" if level >= 4 else "asked"
    if paused(mem) and status in ("asked", "auto"):
        status = "held"
    with mem.db:
        aid = mem.db.execute(
            "INSERT INTO hand_actions(hand, kind, needs, title, preview, payload, status, created_ms, rule_id, undo_s) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)", (hand, kind, needs, title[:300], preview[:3500],
                                             json.dumps(payload or {}, ensure_ascii=False), status, now(), rule_id,
                                             undo_s)).lastrowid
    log(mem, aid, "proposed", f"{status}: {title}")
    action = get(mem, aid)
    if status == "auto":
        from rules import in_dry_run  # a rule's first week: say what it would have done
        if in_dry_run(mem, rule_id):
            _finish(mem, aid, "dry_run", "would have done this (the rule's first week)")
        else:
            _schedule(mem, aid)
    elif send is not None and status in ("noticed", "prepared", "asked"):
        head = {"noticed": "👀", "prepared": "📝", "asked": "✋"}[status]
        body = f"{head} {title}" + (f"\n\n{preview}" if preview else "")
        if status == "prepared" and needs >= 3:
            body += f"\n\n(Prepared only. /trust {hand} 3 lets me do this after your tap.)"
        buttons = [("Allow", f"ha:{aid}:allow"), ("Deny", f"ha:{aid}:deny"), ("Later", f"ha:{aid}:later")] \
            if status == "asked" else None
        mid = send(body, buttons)
        if mid:
            with mem.db:
                mem.db.execute("UPDATE hand_actions SET message_id=? WHERE id=?", (mid, aid))
    return get(mem, aid)


def get(mem, aid):
    row = ensure(mem).db.execute("SELECT * FROM hand_actions WHERE id=?", (aid,)).fetchone()
    if not row:
        return None
    a = dict(row)
    a["payload"] = json.loads(a["payload"] or "{}")
    return a


def decide(mem, aid, decision):
    """Your tap: allow, deny, later or undo. Returns (reply for the button, text for the message)."""
    a = get(mem, aid)
    if not a:
        return "That action is gone.", None
    if decision == "undo":
        if a["status"] != "scheduled":
            return "Too late to undo: it already ran." if a["status"] == "done" else "Nothing to undo.", None
        _finish(mem, aid, "undone", "undone by you")
        return "Undone.", f"↩️ Undone: {a['title']}"
    if a["status"] not in ("asked", "deferred", "held"):
        return f"Already {a['status']}.", None
    if decision == "deny":
        _finish(mem, aid, "denied", "denied by you")
        return "Denied.", f"✖️ Denied: {a['title']}"
    if decision == "later":
        with mem.db:
            mem.db.execute("UPDATE hand_actions SET status='deferred', decided_ms=? WHERE id=?", (now(), aid))
        log(mem, aid, "deferred")
        return "I'll ask again tonight.", f"⏳ Later: {a['title']}"
    if paused(mem):
        return "Hands are paused. /go to resume.", None
    with mem.db:
        mem.db.execute("UPDATE hand_actions SET decided_ms=? WHERE id=?", (now(), aid))
    log(mem, aid, "allowed")
    _schedule(mem, aid)
    a = get(mem, aid)
    if a["status"] == "scheduled":
        return "Allowed.", f"⏱ {a['title']}\nGoing in {a['undo_s']} s."
    return "Done." if a["status"] == "done" else a["status"], \
        f"{'✅' if a['status'] == 'done' else '⚠️'} {a['title']}" + (f"\n{a['result']}" if a.get("result") else "")


def _schedule(mem, aid):
    a = get(mem, aid)
    if a["undo_s"]:
        with mem.db:
            mem.db.execute("UPDATE hand_actions SET status='scheduled', due_ms=? WHERE id=?",
                           (now() + a["undo_s"] * 1000, aid))
        log(mem, aid, "scheduled", f"in {a['undo_s']} s")
    else:
        execute(mem, aid)


def _finish(mem, aid, status, result=""):
    with mem.db:
        mem.db.execute("UPDATE hand_actions SET status=?, done_ms=?, result=? WHERE id=?",
                       (status, now(), str(result)[:2000], aid))
    log(mem, aid, status, result)


EXECUTORS = {}   # kind -> function(mem, payload) -> result text


def executor(kind):
    def register(fn):
        EXECUTORS[kind] = fn
        return fn
    return register


def _load(kind):
    if kind not in EXECUTORS:
        module = {"mail": "mailhand", "calendar": "calhand", "code": "workhands", "lists": "everyday",
                  "phone": "devices", "laptop": "devices", "notify": "everyday", "drafts": "workhands",
                  "research": "workhands", "followups": "everyday", "rule": "rules", "web": "workhands"
                  }.get(kind.split(".")[0])
        if module:
            __import__(module)
    return EXECUTORS.get(kind)


def execute(mem, aid):
    a = get(mem, aid)
    try:
        check_never(a["kind"], a["title"], a["preview"], a["payload"])
        fn = _load(a["kind"])
        if not fn:
            raise RuntimeError(f"no hand can do {a['kind']}")
        result = fn(mem, a["payload"])
        _finish(mem, aid, "done", result or "")
    except NeverError as e:
        _finish(mem, aid, "refused", str(e))
    except Exception as e:  # noqa: BLE001 - an action failing is reported, never retried silently
        _finish(mem, aid, "failed", f"{type(e).__name__}: {e}")
    return get(mem, aid)


def run_due(mem):
    """Actions whose undo window has passed (called every few seconds by the Telegram bot)."""
    if paused(mem):
        return []
    done = []
    for r in ensure(mem).db.execute("SELECT id FROM hand_actions WHERE status='scheduled' AND due_ms <= ?",
                                    (now(),)).fetchall():
        done.append(execute(mem, r[0]))
    return done


# ------------------------------------------------------------------ reading back
def recent(mem, since_ms=None, limit=40):
    ensure(mem)
    rows = mem.db.execute("SELECT * FROM hand_actions WHERE created_ms >= ? ORDER BY id DESC LIMIT ?",
                          (since_ms or 0, limit)).fetchall()
    return [dict(r) for r in rows]


def digest_lines(mem, since_ms):
    """For the evening brief: what the hands did today, and what still waits for you."""
    rows = recent(mem, since_ms, 100)
    icon = {"done": "✅", "dry_run": "🧪", "denied": "✖️", "failed": "⚠️", "refused": "⛔", "undone": "↩️",
            "asked": "✋", "deferred": "⏳", "held": "⏸", "prepared": "📝", "noticed": "👀", "scheduled": "⏱"}
    out = []
    for r in reversed(rows):
        if r["status"] in ("noticed",):
            continue
        label = "would have: " if r["status"] == "dry_run" else ""
        out.append(f"{icon.get(r['status'], '•')} {label}{r['title']}" + (" (rule)" if r["rule_id"] else ""))
    waiting = ensure(mem).db.execute("SELECT id, title FROM hand_actions WHERE status IN ('deferred', 'held') "
                                     "ORDER BY id").fetchall()
    return out, [dict(w) for w in waiting]
