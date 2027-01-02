#!/usr/bin/env python3
"""Notes for finished conversations: a title, a short summary, and the facts worth keeping
(decisions, plans, names and roles, numbers, dates, promises), each with when it became true.
A later conversation that shows an older fact stopped being true ends that fact instead of
deleting it, so "what did I think about X in October" still works.

Run by a systemd timer (hourly); each run handles up to 20 conversations.
  notes.py          summarise what is waiting
  notes.py show     print the latest notes
  notes.py redo YYYY-MM-DD   write that day's notes again (after transcriber.py retranscribe)
"""
import re
import sys
from datetime import datetime

import brain
from common import HOME, config, local, stamp, tz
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
             "due": "YYYY-MM-DD HH:MM or null (promises only)",
             "by": "promises only: you, or the name of whoever committed", "lines": [line ids]}}],
  "ended": [ids of the existing facts above that this conversation shows are no longer true],
  "wrong": [ids of existing facts marked "this conversation" that its lines don't support (an earlier,
            worse transcript of it was misheard)],
  "importance": 1 to 10 (10 = a decision or commitment that matters for weeks; 1 = small talk),
  "entities": [{{"name": "as said", "kind": "person | place | project | org",
                "role": "how they relate to the owner, e.g. guide, labmate, mentor, investor, customer, or null",
                "aliases": ["other names used for them"]}}],
  "howtos": [{{"title": "how to ...", "steps": "the steps as explained"}}],
  "ideas": ["product, startup or project ideas the owner voiced, one sentence each"],
  "wins": ["things the owner achieved, shipped, fixed, learned or was praised for, one sentence each"],
  "events": [{{"title": "...", "start": "YYYY-MM-DD HH:MM", "end": "YYYY-MM-DD HH:MM or null", "where": "or null",
              "with": ["names"]}}],
  "lists": [{{"list": "shopping | todo | books | ...", "item": "..."}}],
  "money": [{{"who": "name", "amount": number, "direction": "owes you | you owe", "for": "what for"}}]}}

Only facts worth recalling later: decisions, plans, commitments, names and roles, numbers, dates.
A promise is something the owner or someone else committed to do. Only name entities that were
named in the conversation. Events only when a specific date and time were agreed (resolve "Thursday at 4"
against the conversation's date). Lists: things to buy or do mentioned in passing ("we're out of milk").
Money: only amounts actually stated. Use [] when nothing qualifies."""


def summarise(mem, conv, cfg):
    full = mem.conversation(conv["id"])
    if not full or not full["lines"]:
        mem.set_summary(conv["id"], "", "")
        return None
    lines = "\n".join(f"[{l['id']}] {'you' if l['speaker'] == 'me' else 'someone else'}: {l['text']}"
                      for l in full["lines"])[:20000]
    words = " ".join(l["text"] for l in full["lines"])
    # Its own facts from an earlier pass (the conversation grew, or was transcribed again), then related ones.
    own = [dict(r) for r in mem.db.execute("SELECT * FROM facts WHERE conversation_id=? AND valid_to_ms IS NULL "
                                           "ORDER BY id LIMIT 40", (conv["id"],))]
    related = [f for f in mem.facts(words[:400], current_only=True, limit=10) if f.get("conversation_id") != conv["id"]]
    existing = ""
    if own or related:
        existing = "EXISTING FACTS (already saved: don't repeat them):\n" + "\n".join(
            f"[F{f['id']}] {f['subject']}: {f['statement']}" + (" (this conversation)" if f in own else "")
            for f in own + related) + "\n\n"
    reply = parse_json(complete(PROMPT.format(existing=existing, when=stamp(conv["start_ms"], cfg),
                                              lines=lines), cfg))
    mem.set_summary(conv["id"], str(reply.get("title", ""))[:80], str(reply.get("summary", ""))[:1200])
    valid_ids = {l["id"] for l in full["lines"]}
    own_ids = {f["id"] for f in own}
    for fid in reply.get("wrong") or []:   # misheard before; only this conversation's own facts can go
        fid = int(str(fid).lstrip("F")) if str(fid).lstrip("F").isdigit() else None
        if fid in own_ids:
            mem.delete_fact(fid)
            own_ids.discard(fid)
    seen = [f"{f['subject']}: {f['statement']}" for f in own + related if f["id"] in own_ids or f in related]
    added = 0
    for f in reply.get("facts") or []:
        if not isinstance(f, dict) or not f.get("statement"):
            continue
        text = f"{f.get('subject', '')}: {f['statement']}"
        if any(similar(text, s) for s in seen):   # already saved (a rewrite repeats what it knew)
            continue
        seen.append(text)
        kind = f.get("kind") if f.get("kind") in FACT_KINDS else "fact"
        line_ids = [i for i in f.get("lines") or [] if i in valid_ids]
        first = min((l["start_ms"] for l in full["lines"] if l["id"] in line_ids), default=conv["start_ms"])
        fid = mem.add_fact(str(f.get("subject", ""))[:80], str(f["statement"])[:400], kind, first, conv["id"],
                           line_ids, parse_due(f.get("due"), cfg) if kind == "promise" else None)
        if kind == "promise" and f.get("by") not in (None, "", "null"):
            try:
                import everyday
                everyday.set_promise_by(mem, fid, str(f["by"]))
            except Exception as e:  # noqa: BLE001 - notes never fail because of a hand
                print(f"promise by: {e}", file=sys.stderr)
        added += 1
    related_ids = {f["id"] for f in related}
    for fid in reply.get("ended") or []:
        fid = int(str(fid).lstrip("F")) if str(fid).lstrip("F").isdigit() else None
        if fid in related_ids:
            mem.end_fact(fid, conv["start_ms"])
    keep_extras(mem, conv, reply, cfg)
    return added


def similar(a, b, at_least=0.85):
    """Two facts saying the same thing in nearly the same words."""
    import difflib
    norm = lambda t: " ".join(re.findall(r"\w+", t.lower()))   # noqa: E731
    return difflib.SequenceMatcher(None, norm(a), norm(b)).ratio() >= at_least


def keep_extras(mem, conv, reply, cfg):
    """Brain 2: importance, people/places/projects, how-tos, ideas and wins from one conversation."""
    brain.ensure(mem)
    cid, when = conv["id"], conv["start_ms"]
    brain.set_importance(mem, cid, reply.get("importance"))
    facts_here = mem.db.execute("SELECT id, subject, statement FROM facts WHERE conversation_id=?", (cid,)).fetchall()
    for e in reply.get("entities") or []:
        if not isinstance(e, dict) or not str(e.get("name", "")).strip():
            continue
        role = e.get("role") if e.get("role") not in (None, "null", "") else None
        eid = brain.upsert_entity(mem, e.get("kind", "person"), str(e["name"])[:80],
                                  [str(a)[:80] for a in e.get("aliases") or []], role)
        brain.link(mem, eid, conversation_id=cid, at_ms=when)
        names = [str(e["name"]).lower()] + [str(a).lower() for a in e.get("aliases") or []]
        for f in facts_here:
            if any(n and (n in f["subject"].lower() or n in f["statement"].lower()) for n in names):
                brain.link(mem, eid, fact_id=f["id"], at_ms=when)
    for h in reply.get("howtos") or []:
        if isinstance(h, dict) and h.get("title") and h.get("steps"):
            brain.add_procedure(mem, str(h["title"]), str(h["steps"]), cid)
    for idea in reply.get("ideas") or []:
        if str(idea).strip():
            brain.add_idea(mem, str(idea), when, cid)
    day = local(when, cfg).strftime("%Y-%m-%d")
    for win in reply.get("wins") or []:
        if str(win).strip():
            brain.add_brag(mem, day, str(win), source=f"conversation {cid}")
    keep_for_hands(mem, cid, reply, cfg)


def keep_for_hands(mem, cid, reply, cfg, send=None):
    """M6: events are offered for your calendar (one tap), list items and money owed are noted."""
    try:
        import brief
        import calhand
        import everyday
        send = send or brief.send
        for ev in reply.get("events") or []:
            if isinstance(ev, dict) and ev.get("start"):
                calhand.offer(mem, ev, cid, cfg, send=send)
        for it in reply.get("lists") or []:
            if isinstance(it, dict) and str(it.get("item", "")).strip():
                everyday.list_add(mem, str(it.get("list") or "todo"), str(it["item"]), f"conversation {cid}")
        for m in reply.get("money") or []:
            if isinstance(m, dict) and m.get("who") and isinstance(m.get("amount"), (int, float)) and m["amount"] > 0:
                sign = -1 if "you owe" in str(m.get("direction", "")).lower() else 1
                everyday.owe_add(mem, str(m["who"]), sign * float(m["amount"]), str(m.get("for") or ""),
                                 f"conversation {cid}")
    except Exception as e:  # noqa: BLE001 - notes never fail because of a hand
        print(f"hands from conversation {cid}: {e}", file=sys.stderr)


def parse_due(text, cfg):
    if not text or str(text).lower() == "null":
        return None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(str(text), fmt).replace(tzinfo=tz(cfg)).timestamp() * 1000)
        except ValueError:
            pass
    return None


def analyse_interviews(mem, cfg):
    """Interviews whose audio has been transcribed get their pains, quotes and themes pulled out."""
    import life
    life.ensure(mem)
    newest = mem.db.execute("SELECT MAX(start_ms + duration_ms) FROM chunks WHERE status != 'pending'").fetchone()[0] or 0
    for iv in mem.db.execute("SELECT id, end_ms FROM interviews WHERE result IS NULL AND end_ms IS NOT NULL").fetchall():
        if iv["end_ms"] <= newest:
            try:
                if life.interview_analyse(mem, iv["id"], cfg):
                    print(f"interview {iv['id']} analysed", file=sys.stderr)
            except (LLMError, ValueError) as e:
                print(f"interview {iv['id']}: {e}", file=sys.stderr)


def career_and_lab(mem, cfg):
    """New lab journal entries become structured rows; new joining documents feed the checklist."""
    try:
        import ddp
        import life
        if ddp.structure_pending(ddp.ensure(mem), cfg):
            print("lab log updated", file=sys.stderr)
        r = life.joining_scan(mem, cfg)
        if r and r["added"]:
            import brief
            brief.send(f"Added {len(r['added'])} step(s) from your joining documents to the checklist. /joining")
    except (LLMError, ValueError) as e:
        print(f"lab/joining: {e}", file=sys.stderr)


def dedupe_facts(mem):
    """Near-copies of a fact within one conversation (left by earlier rewrites of its notes): the oldest stays."""
    gone = 0
    for (cid,) in mem.db.execute("SELECT DISTINCT conversation_id FROM facts WHERE conversation_id IS NOT NULL").fetchall():
        kept = []
        for fid, subject, statement in mem.db.execute(
                "SELECT id, subject, statement FROM facts WHERE conversation_id=? ORDER BY id", (cid,)).fetchall():
            text = f"{subject}: {statement}"
            if any(similar(text, k) for k in kept):
                mem.delete_fact(fid)
                gone += 1
            else:
                kept.append(text)
    return gone


def redo(day, cfg=None):
    """That local day's conversations get their notes written again (their own facts shown to the model, which
    drops any the lines don't support). Returns how many conversations."""
    cfg = cfg or config()
    mem = Memory(HOME / "memory.db")
    ids = [r[0] for r in mem.db.execute("SELECT id, start_ms FROM conversations").fetchall()
           if local(r[1], cfg).strftime("%Y-%m-%d") == day]
    with mem.db:
        mem.db.executemany("UPDATE conversations SET summarized_ms=NULL WHERE id=?", [(i,) for i in ids])
    mem.close()
    return len(ids)


def run(limit=20):
    cfg = config()
    mem = Memory(HOME / "memory.db")
    gone = dedupe_facts(mem)
    if gone:
        print(f"removed {gone} repeated facts", file=sys.stderr)
    analyse_interviews(mem, cfg)
    career_and_lab(mem, cfg)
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
    if sys.argv[1:] == ["show"]:
        show()
    elif sys.argv[1:2] == ["redo"] and len(sys.argv) == 3:
        print(f"{redo(sys.argv[2])} conversations will get new notes on the next run (or run notes.py now)")
    else:
        run()
