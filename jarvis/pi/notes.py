#!/usr/bin/env python3
"""Notes for finished conversations: a title, a short summary, and the facts worth keeping
(decisions, plans, names and roles, numbers, dates, promises), each with when it became true.
A later conversation that shows an older fact stopped being true ends that fact instead of
deleting it, so "what did I think about X in October" still works.

Run by a systemd timer (hourly); each run handles up to 20 conversations.
  notes.py          summarise what is waiting
  notes.py show     print the latest notes
"""
import sys
from datetime import datetime

from common import HOME, config, stamp, tz
from llm import LLMError, complete, parse_json
from memory import FACT_KINDS, Memory

PROMPT = """You keep notes for a personal memory assistant. Below is one conversation from the
owner's day, transcribed automatically from their phone (words can be wrong; Hindi and English
are mixed). Lines marked "you" are the owner; "someone else" is anyone else.

{existing}CONVERSATION ({when}):
{lines}

Reply with JSON only:
{{"title": "at most 6 words",
  "summary": "2 to 4 sentences, second person (you discussed...)",
  "facts": [{{"subject": "person, project or thing", "statement": "one self-contained sentence",
             "kind": "fact | assumption | conclusion | promise",
             "due": "YYYY-MM-DD HH:MM or null (promises only)", "lines": [line ids]}}],
  "ended": [ids of the existing facts above that this conversation shows are no longer true]}}

Only facts worth recalling later: decisions, plans, commitments, names and roles, numbers, dates.
A promise is something the owner or someone else committed to do. Use [] when nothing qualifies."""


def summarise(mem, conv, cfg):
    full = mem.conversation(conv["id"])
    if not full or not full["lines"]:
        mem.set_summary(conv["id"], "", "")
        return None
    lines = "\n".join(f"[{l['id']}] {'you' if l['speaker'] == 'me' else 'someone else'}: {l['text']}"
                      for l in full["lines"])[:20000]
    words = " ".join(l["text"] for l in full["lines"])
    related = mem.facts(words[:400], current_only=True, limit=10)
    existing = ""
    if related:
        existing = "EXISTING FACTS:\n" + "\n".join(
            f"[F{f['id']}] {f['subject']}: {f['statement']}" for f in related) + "\n\n"
    reply = parse_json(complete(PROMPT.format(existing=existing, when=stamp(conv["start_ms"], cfg),
                                              lines=lines), cfg))
    mem.set_summary(conv["id"], str(reply.get("title", ""))[:80], str(reply.get("summary", ""))[:1200])
    valid_ids = {l["id"] for l in full["lines"]}
    added = 0
    for f in reply.get("facts") or []:
        if not isinstance(f, dict) or not f.get("statement"):
            continue
        kind = f.get("kind") if f.get("kind") in FACT_KINDS else "fact"
        line_ids = [i for i in f.get("lines") or [] if i in valid_ids]
        first = min((l["start_ms"] for l in full["lines"] if l["id"] in line_ids), default=conv["start_ms"])
        mem.add_fact(str(f.get("subject", ""))[:80], str(f["statement"])[:400], kind, first, conv["id"],
                     line_ids, parse_due(f.get("due"), cfg) if kind == "promise" else None)
        added += 1
    related_ids = {f["id"] for f in related}
    for fid in reply.get("ended") or []:
        fid = int(str(fid).lstrip("F")) if str(fid).lstrip("F").isdigit() else None
        if fid in related_ids:
            mem.end_fact(fid, conv["start_ms"])
    return added


def parse_due(text, cfg):
    if not text or str(text).lower() == "null":
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(str(text), fmt).replace(tzinfo=tz(cfg)).timestamp() * 1000)
        except ValueError:
            pass
    return None


def run(limit=20):
    cfg = config()
    mem = Memory(HOME / "memory.db")
    done = 0
    for conv in mem.unsummarized(limit):
        try:
            facts = summarise(mem, conv, cfg)
            done += 1
            print(f"conversation {conv['id']} ({stamp(conv['start_ms'], cfg)}): {facts} facts", file=sys.stderr)
        except (LLMError, ValueError) as e:
            print(f"conversation {conv['id']}: {e}; will retry next run", file=sys.stderr)
            break  # a model outage: stop, don't burn through the queue
    mem.close()
    return done


def show(n=10):
    cfg = config()
    mem = Memory(HOME / "memory.db")
    for c in mem.conversations(limit=n):
        print(f"{stamp(c['start_ms'], cfg)}  {c.get('title') or '(no notes yet)'}\n    {c.get('summary') or ''}")
    for p in mem.open_promises():
        due = f" (due {stamp(p['due_ms'], cfg)})" if p.get("due_ms") else ""
        print(f"PROMISE: {p['statement']}{due}")


if __name__ == "__main__":
    show() if sys.argv[1:] == ["show"] else run()
