"""Ask-anything over your memory: find the relevant moments on the Pi, then have a model answer
from only those, citing each moment so you can replay it.

  answer(memory, "what did Ravi say about the lab timetable last week?")
  -> {"answer": "...", "citations": [{"id", "time", "speaker", "text", "has_audio", ...}], ...}

If no model is reachable the closest moments are returned as they are.
"""
import re
from datetime import datetime, timedelta

from common import config, now_ms, stamp, tz
from llm import LLMError, complete, parse_json

WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MAX_CONTEXT_CHARS = 14000


def _ms(d):
    return int(d.timestamp() * 1000)


def time_window(question, now=None, cfg=None):
    """A time range named in the question -> (since_ms, until_ms, words), else (None, None, None)."""
    q = question.lower()
    now = now or datetime.now(tz(cfg))
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    if "last night" in q:
        return _ms(day - timedelta(hours=6)), _ms(day + timedelta(hours=4)), "last night"
    if re.search(r"\b(today|this morning|this afternoon|this evening|tonight)\b", q):
        return _ms(day), _ms(now) + 1, "today"
    if re.search(r"\byesterday\b|\bkal\b", q):
        return _ms(day - timedelta(days=1)), _ms(day), "yesterday"
    m = re.search(r"\b(\d{1,2}) days? ago\b", q)
    if m:
        d = day - timedelta(days=int(m.group(1)))
        return _ms(d), _ms(d + timedelta(days=1)), f"{m.group(1)} days ago"
    m = re.search(r"\b(?:last|past) (\d{1,2}) days\b", q)
    if m:
        return _ms(day - timedelta(days=int(m.group(1)))), _ms(now) + 1, f"last {m.group(1)} days"
    week = day - timedelta(days=day.weekday())
    if "this week" in q:
        return _ms(week), _ms(now) + 1, "this week"
    if "last week" in q:
        return _ms(week - timedelta(days=7)), _ms(week), "last week"
    month = day.replace(day=1)
    if "this month" in q:
        return _ms(month), _ms(now) + 1, "this month"
    if "last month" in q:
        prev = (month - timedelta(days=1)).replace(day=1)
        return _ms(prev), _ms(month), "last month"
    for i, name in enumerate(WEEKDAYS):
        if re.search(rf"\b(on |last )?{name}\b", q):
            back = (day.weekday() - i) % 7 or 7
            d = day - timedelta(days=back)
            return _ms(d), _ms(d + timedelta(days=1)), name.title()
    return None, None, None


def gather(mem, question, cfg=None):
    """The lines, notes and facts most likely to answer the question, oldest first."""
    since, until, words = time_window(question, cfg=cfg)
    hits = mem.search(question, since, until, limit=25)
    ids, lines = set(), []
    for h in hits:
        for row in mem.context(h["id"], before=2, after=2):
            if row["id"] not in ids:
                ids.add(row["id"])
                lines.append(row)
    if since is not None and len(lines) < 40:
        # "What happened yesterday?" names a time but few searchable words: read that time instead.
        for row in mem.between(since, until, limit=200):
            if row["id"] not in ids:
                ids.add(row["id"])
                lines.append(row)
    lines.sort(key=lambda r: r["start_ms"])
    facts = mem.facts(question, limit=12)
    summaries = [c for c in mem.conversations(since, until, limit=15) if c.get("summary")] if since else []
    return lines, facts, summaries, words


def _render(lines, facts, summaries, cfg):
    out, used = [], 0
    for f in facts:
        period = f"since {stamp(f['valid_from_ms'], cfg)}" if f.get("valid_from_ms") else ""
        if f.get("valid_to_ms"):
            period += f", until {stamp(f['valid_to_ms'], cfg)}"
        out.append(f"[F{f['id']}] ({f['kind']}{', ' + period if period else ''}) {f['subject']}: {f['statement']}")
    for c in summaries:
        out.append(f"[C{c['id']}] conversation {stamp(c['start_ms'], cfg)}: {c.get('title') or ''}. {c['summary']}")
    for r in lines:
        who = "you" if r["speaker"] == "me" else ("note" if r["source"] != "audio" else "someone else")
        text = f"[#{r['id']}] {stamp(r['start_ms'], cfg)}, {who}: {r['text']}"
        used += len(text)
        if used > MAX_CONTEXT_CHARS:
            break
        out.append(text)
    return "\n".join(out)


PROMPT = """You are Jarvis, a personal memory assistant. The person asking is the owner of this memory.
Below are moments from their own conversations (recorded on their phone and transcribed
automatically, so words can be wrong; Hindi and English are mixed), notes they saved, and facts
learned earlier. Lines marked "you" are the owner speaking.

Answer the question using only this material, in the second person ("you told Ravi..."). Cite the
moments you rely on with their ids, like [#123] or [F4]. If the material does not answer it, say
plainly that it isn't in your memory. Two to five sentences. Times are India time. Now: {now}.

QUESTION: {question}

MATERIAL:
{material}

Reply with JSON only: {{"answer": "...", "cited": [123, 456]}}"""


def answer(mem, question, cfg=None):
    cfg = cfg or config()
    question = question.strip()[:500]
    lines, facts, summaries, words = gather(mem, question, cfg)
    by_id = {r["id"]: r for r in lines}
    if not lines and not facts and not summaries:
        return {"answer": "I don't have anything about that in memory yet.", "citations": [], "window": words}
    prompt = PROMPT.format(now=stamp(now_ms(), cfg), question=question,
                           material=_render(lines, facts, summaries, cfg))
    try:
        reply = parse_json(complete(prompt, cfg))
        text = str(reply.get("answer", "")).strip()
        cited = [int(x) for x in reply.get("cited", []) if str(x).lstrip("#").isdigit()]
        cited += [int(x) for x in re.findall(r"\[#(\d+)\]", text)]
        error = None
    except (LLMError, ValueError) as e:
        text, cited, error = "I couldn't reach a model just now; these are the closest moments.", [], str(e)
        cited = [r["id"] for r in sorted(lines, key=lambda r: r["start_ms"], reverse=True)[:5]]
    citations = []
    for cid in dict.fromkeys(cited):
        row = by_id.get(cid) or mem.segment(cid)
        if row:
            citations.append(cite(mem, row, cfg))
    return {"answer": text, "citations": citations, "window": words, **({"error": error} if error else {})}


def cite(mem, row, cfg=None):
    chunk = mem.audio_for(row["chunk"]) if row.get("chunk") else None
    return {"id": row["id"], "time": stamp(row["start_ms"], cfg), "start_ms": row["start_ms"],
            "speaker": row["speaker"], "source": row["source"], "text": row["text"],
            "conversation_id": row.get("conversation_id"),
            "has_audio": bool(chunk and chunk.get("audio_path"))}
