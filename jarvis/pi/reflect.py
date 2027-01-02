#!/usr/bin/env python3
"""Nightly reflection (03:15): Jarvis rereads yesterday and writes down what mattered.

From the day's conversations, notes, facts and promises it writes:
  - reflections: a few higher-level observations (themes, progress, open loops), the "memory stream ->
    reflection" step of Generative Agents
  - people/place/project page summaries for everything touched that day
  - core facts about you that became clear (job, routines, preferences), conservatively
  - answers to the questions you are likely to ask tomorrow, worked out in advance (sleep-time compute)
  - cards for the morning brief
On Sundays it also writes a weekly reflection. Uses Claude on your plan (llm.py).

  reflect.py                 yesterday
  reflect.py 2027-01-05      a given day
"""
import json
import sys
from datetime import datetime, timedelta

import brain
from common import HOME, config, local, stamp, tz
from llm import LLMError, complete, parse_json
from memory import Memory

PROMPT = """You are the reflective part of a personal memory assistant. Below is one day of the owner's
life as Jarvis recorded it: conversations (with summaries), notes, facts learned and open promises.
Transcripts are automatic and can contain errors; Hindi and English are mixed.

DAY: {day}
ABOUT THE OWNER (known so far): {core}

{material}

Reply with JSON only:
{{"reflections": ["2 to 5 observations about the day in the second person: themes, progress, decisions,
                   open loops, anything that changed; each self-contained"],
  "pages": [{{"name": "a person, place or project from the material", "summary": "1-2 sentences: who or what
             this is to the owner and where things stand"}}],
  "core": [{{"key": "short label, e.g. job, home, gym routine", "value": "a stable fact about the owner's life
            or preferences that the material makes clear"}}],
  "anticipate": [{{"question": "a question the owner is likely to ask soon", "answer": "its answer from the
                  material", "cites": ["#line or F fact ids used"]}}],
  "cards": [{{"kind": "promise | followup | prep | insight | idea", "title": "at most 8 words",
             "body": "1-2 sentences worth seeing first thing in the morning"}}]}}

Be conservative with "core": only facts that will still be true next month. Use [] when nothing fits."""


def day_bounds(day, cfg):
    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz(cfg))
    return int(start.timestamp() * 1000), int((start + timedelta(days=1)).timestamp() * 1000)


def material(mem, day, cfg):
    lo, hi = day_bounds(day, cfg)
    out = []
    convs = list(reversed(mem.conversations(lo, hi, limit=60)))
    for c in convs:
        imp = mem.db.execute("SELECT importance FROM conversations WHERE id=?", (c["id"],)).fetchone()
        out.append(f"[C{c['id']}] {stamp(c['start_ms'], cfg)} (importance {imp[0] if imp and imp[0] else '?'}): "
                   f"{c.get('title') or 'conversation'}. {c.get('summary') or ''}")
        if not c.get("summary"):  # not summarised yet: include a few lines instead
            full = mem.conversation(c["id"])
            for line in (full or {}).get("lines", [])[:12]:
                who = "you" if line["speaker"] == "me" else "someone else"
                out.append(f"  [#{line['id']}] {who}: {line['text']}")
    for n in mem.db.execute("SELECT * FROM segments WHERE source != 'audio' AND start_ms >= ? AND start_ms < ?",
                            (lo, hi)):
        out.append(f"[#{n['id']}] note: {n['text']}")
    for f in mem.db.execute("SELECT * FROM facts WHERE created_ms >= ? AND created_ms < ?", (lo, hi + 6 * 3_600_000)):
        out.append(f"[F{f['id']}] ({f['kind']}) {f['subject']}: {f['statement']}")
    for p in mem.open_promises()[:15]:
        due = f" due {stamp(p['due_ms'], cfg)}" if p.get("due_ms") else ""
        out.append(f"[F{p['id']}] open promise{due}: {p['statement']}")
    try:
        import timeline
        out += timeline.day_lines(mem, lo, hi, cfg)
    except Exception:  # noqa: BLE001 - the timeline (M4) is optional
        pass
    return convs, "\n".join(out)[:30000]


def reflect(mem, day, cfg, emb=None, weekly=False):
    brain.ensure(mem)
    convs, text = material(mem, day, cfg)
    if not text.strip():
        return {"skipped": "nothing recorded"}
    core = "; ".join(f"{k}: {v}" for k, v in brain.core_profile(mem).items()) or "nothing yet"
    reply = parse_json(complete(PROMPT.format(day=day + (" (and the week before it)" if weekly else ""),
                                              core=core, material=text), cfg))
    kind = "weekly" if weekly else "daily"
    for r in reply.get("reflections") or []:
        if str(r).strip():
            brain.add_reflection(mem, day, kind, str(r), emb)
    for p in reply.get("pages") or []:
        if isinstance(p, dict) and p.get("name") and p.get("summary"):
            ent = brain.find_entity(mem, str(p["name"]))
            if ent:
                with mem.db:
                    mem.db.execute("UPDATE entities SET summary=?, updated_ms=? WHERE id=?",
                                   (str(p["summary"])[:600], brain.now(), ent["id"]))
    for c in reply.get("core") or []:
        if isinstance(c, dict) and c.get("key") and c.get("value"):
            brain.set_core(mem, str(c["key"]), str(c["value"]))
    today = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    for a in reply.get("anticipate") or []:
        if isinstance(a, dict) and a.get("question") and a.get("answer"):
            brain.add_reflection(mem, day, "anticipated", f"Q: {a['question']} A: {a['answer']}", emb)
    quiet = brain.quiet_kinds(mem)
    cards = 0
    for c in reply.get("cards") or []:
        if isinstance(c, dict) and c.get("title") and c.get("kind") not in quiet:
            brain.add_card(mem, today, str(c.get("kind", "insight")), str(c["title"]), str(c.get("body", "")))
            cards += 1
    return {"reflections": len(reply.get("reflections") or []), "cards": cards,
            "conversations": len(convs), "core": len(reply.get("core") or [])}


def main(argv):
    cfg = config()
    day = argv[0] if argv else (datetime.now(tz(cfg)) - timedelta(days=1)).strftime("%Y-%m-%d")
    mem = brain.ensure(Memory(HOME / "memory.db"))
    try:
        import notes
        notes.run()  # summaries first, so the reflection reads notes, not raw lines
    except Exception as e:  # noqa: BLE001
        print(f"notes: {e}", file=sys.stderr)
    try:
        import embed
        emb = embed.get(cfg)
    except Exception:  # noqa: BLE001
        emb = None
    try:
        result = reflect(mem, day, cfg, emb, weekly=datetime.strptime(day, "%Y-%m-%d").weekday() == 5)
        print(json.dumps({"day": day, **result}), file=sys.stderr)
    except (LLMError, ValueError) as e:
        print(f"reflection for {day} failed: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        mem.close()


if __name__ == "__main__":
    main(sys.argv[1:])
