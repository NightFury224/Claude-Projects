"""Your automations: when something happens, a safe action runs by itself (level 4), is logged and is
listed in the evening digest. A new rule spends its first week in dry run: it says what it would have done.

  /rule file every Swiggy or Zomato payment as food
  /rule when I arrive at the lab, turn on Do Not Disturb
  /rule tell me when a paper about visual SLAM comes in

Triggers: transaction, paper, arrival, mail, event (a calendar event starts), time (daily at HH:MM).
Actions, all local or on your own phone: notify, categorise, add_to_list, add_paper, phone (dnd on/off).
"""
import json
import re
import time
from datetime import datetime

import hands
from llm import complete, parse_json

SCHEMA = """
CREATE TABLE IF NOT EXISTS rules(id INTEGER PRIMARY KEY, text TEXT, trig TEXT, cond TEXT, action TEXT, params TEXT,
  enabled INTEGER DEFAULT 1, created_ms INTEGER, last_ms INTEGER, runs INTEGER DEFAULT 0);
"""
TRIGGERS = {"transaction": "a payment or credit lands in your ledger (fields: counterparty, amount, direction, category)",
            "paper": "the paper watch finds a new paper (fields: topic, title)",
            "arrival": "you arrive at a named place (fields: place)",
            "mail": "new mail arrives (fields: from, subject, category)",
            "event": "a calendar event starts (fields: title, where)",
            "event_end": "a calendar event ends (fields: title, where)",
            "time": "every day at a time (fields: at, HH:MM)"}
ACTIONS = {"notify": "send you a message (params: text, may use {field})",
           "categorise": "set the category of the transaction (params: category)",
           "add_to_list": "add an item to one of your lists (params: list, item)",
           "add_paper": "add the paper to your library's reading list (no params)",
           "phone": "on your phone: Do Not Disturb on or off (params: do: dnd_on | dnd_off)"}
PARSE = """Turn the owner's automation request into one rule. Triggers: {triggers}
Actions: {actions}
Conditions are words that must appear in a trigger field (case-insensitive), or amount_min / amount_max.
If the request needs anything else (paying, sending mail or messages, submitting, anything at work), reply
{{"error": "why not"}}.

REQUEST: {text}

Reply with JSON only: {{"trigger": "...", "when": {{"field": "words" or number}}, "action": "...",
"params": {{}}, "summary": "the rule in one short sentence"}}"""


def ensure(mem):
    hands.ensure(mem)
    if not getattr(mem, "_rules", False):
        mem.db.executescript(SCHEMA)
        mem._rules = True
    return mem


def now():
    return int(time.time() * 1000)


def parse(text, cfg=None):
    r = parse_json(complete(PARSE.format(triggers=json.dumps(TRIGGERS), actions=json.dumps(ACTIONS), text=text), cfg))
    if r.get("error"):
        raise ValueError(str(r["error"]))
    if r.get("trigger") not in TRIGGERS or r.get("action") not in ACTIONS:
        raise ValueError("I couldn't turn that into a rule I'm allowed to run.")
    if r["action"] == "phone" and (r.get("params") or {}).get("do") not in ("dnd_on", "dnd_off"):
        raise ValueError("On the phone a rule can only turn Do Not Disturb on or off.")
    if r["trigger"] == "time" and not re.fullmatch(r"\d{2}:\d{2}", str((r.get("when") or {}).get("at", ""))):
        raise ValueError("A daily rule needs a time, like 07:45.")
    return r


def add(mem, text, rule):
    ensure(mem)
    with mem.db:
        rid = mem.db.execute("INSERT INTO rules(text, trig, cond, action, params, created_ms) VALUES (?,?,?,?,?,?)",
                             (text[:300], rule["trigger"], json.dumps(rule.get("when") or {}), rule["action"],
                              json.dumps(rule.get("params") or {}), now())).lastrowid
    hands.log(mem, None, "rule added", f"#{rid}: {rule.get('summary') or text}")
    return rid


def rules(mem, enabled_only=False):
    ensure(mem)
    sql = "SELECT * FROM rules" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY id"
    out = []
    for r in mem.db.execute(sql):
        d = dict(r)
        d["cond"], d["params"] = json.loads(d["cond"]), json.loads(d["params"])
        d["dry_run"] = in_dry_run(mem, d["id"])
        out.append(d)
    return out


def disable(mem, rid):
    with ensure(mem).db:
        return mem.db.execute("UPDATE rules SET enabled=0 WHERE id=?", (rid,)).rowcount


def in_dry_run(mem, rid):
    row = ensure(mem).db.execute("SELECT created_ms FROM rules WHERE id=?", (rid,)).fetchone()
    return bool(row) and now() - row[0] < hands.DRY_RUN_DAYS * 86_400_000


def matches(cond, data):
    for key, want in (cond or {}).items():
        if key == "amount_min":
            if float(data.get("amount") or 0) < float(want):
                return False
        elif key == "amount_max":
            if float(data.get("amount") or 0) > float(want):
                return False
        elif key == "at":
            if data.get("at") != want:
                return False
        else:
            have = str(data.get(key, "")).lower()
            options = [w.strip().lower() for w in re.split(r"\bor\b|,|\|", str(want)) if w.strip()]
            if not any(o in have for o in options):
                return False
    return True


def emit(mem, trigger, data, send=None):
    """Something happened; run the rules that match. Returns the hand actions created."""
    ensure(mem)
    out = []
    for r in rules(mem, enabled_only=True):
        if r["trig"] != trigger or not matches(r["cond"], data):
            continue
        with mem.db:
            mem.db.execute("UPDATE rules SET last_ms=?, runs=runs+1 WHERE id=?", (now(), r["id"]))
        title = f"Rule {r['id']}: {r['action']} — {r['text'][:120]}"
        out.append(hands.propose(mem, "rules", "rule.run", title, json.dumps(data, ensure_ascii=False)[:600],
                                 {"rule": r["id"], "action": r["action"], "params": r["params"], "data": data},
                                 needs=3, rule_id=r["id"], send=send))
    return out


def tick_time(mem, when=None, send=None):
    """Daily "time" rules, called every few minutes: each fires once a day at or after its time."""
    when = when or datetime.now()
    at = when.strftime("%H:%M")
    day = when.strftime("%Y-%m-%d")
    fired = []
    for r in rules(mem, enabled_only=True):
        if r["trig"] != "time":
            continue
        key = f"rule-time:{r['id']}:{day}"
        if r["cond"].get("at", "99:99") <= at and not hands._state(mem, key):
            hands._set_state(mem, key, True)
            fired += emit_one(mem, r, {"at": r["cond"].get("at")}, send)
    return fired


def emit_one(mem, r, data, send=None):
    title = f"Rule {r['id']}: {r['action']} — {r['text'][:120]}"
    return [hands.propose(mem, "rules", "rule.run", title, "", {"rule": r["id"], "action": r["action"],
                                                                "params": r["params"], "data": data},
                          needs=3, rule_id=r["id"], send=send)]


def _fill(template, data):
    return re.sub(r"\{(\w+)\}", lambda m: str(data.get(m.group(1), m.group(0))), str(template or ""))


@hands.executor("rule.run")
def run(mem, payload):
    action, params, data = payload["action"], payload.get("params") or {}, payload.get("data") or {}
    if action == "notify":
        import brief
        brief.send(_fill(params.get("text") or "Rule {rule}", {**data, "rule": payload["rule"]}))
        return "told you"
    if action == "categorise":
        if not data.get("tx_id"):
            return "no transaction to categorise"
        with mem.db:
            mem.db.execute("UPDATE transactions SET category=? WHERE id=?", (params.get("category", "other"), data["tx_id"]))
        return f"filed as {params.get('category')}"
    if action == "add_to_list":
        import everyday
        everyday.list_add(mem, params.get("list") or "todo", _fill(params.get("item") or "{title}", data), "rule")
        return "added to your list"
    if action == "add_paper":
        import papers
        if not data.get("ident"):
            return "that paper has no DOI or arXiv id"
        p, _ = papers.add(papers.ensure(mem), data["ident"])
        return f"added [{p['key']}]"
    if action == "phone":
        import devices
        devices.queue_phone(mem, {"do": params.get("do")})
        return f"phone: {params.get('do')}"
    raise ValueError(f"unknown rule action {action}")
