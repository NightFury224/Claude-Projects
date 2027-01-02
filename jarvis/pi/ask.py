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


def gather(mem, question, cfg=None, emb=None):
    """Everything likely to answer the question: lines (by words and meaning), facts, summaries,
    pages of the people/places/projects it names, reflections, how-tos and the core profile.
    The vault is never included."""
    import brain
    brain.ensure(mem)
    since, until, words = time_window(question, cfg=cfg)
    hits = brain.search(mem, question, emb, since, until, limit=25)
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
    facts = brain.search_facts(mem, question, emb)
    summaries = [c for c in mem.conversations(since, until, limit=15) if c.get("summary")] if since else []
    extra = {"pages": [p for p in (brain.page(mem, e["name"]) for e in brain.entities_in(mem, question)[:4]) if p],
             "reflections": brain.search_reflections(mem, question, emb, limit=4),
             "howtos": brain.procedures(mem, question, limit=3) if re.search(r"\bhow\b|kaise", question.lower()) else [],
             "core": brain.core_profile(mem)}
    try:
        import timeline
        extra["context"] = timeline.context_for(timeline.ensure(mem), [r["start_ms"] for r in hits[:8]], cfg)
    except Exception:  # noqa: BLE001 - the timeline (M4) is optional
        extra["context"] = []
    try:
        import library
        extra["docs"] = library.search(library.ensure(mem), question, emb, limit=5)
    except Exception:  # noqa: BLE001
        extra["docs"] = []
    try:
        import photos
        extra["photos"] = [p for p in photos.search(photos.ensure(mem), question, limit=4) if p["caption"] or p["text"]]
    except Exception:  # noqa: BLE001
        extra["photos"] = []
    return lines, facts, summaries, words, extra


def _render(lines, facts, summaries, cfg, extra=None):
    extra = extra or {}
    out, used = [], 0
    if extra.get("core"):
        out.append("ABOUT THE OWNER: " + "; ".join(f"{k}: {v}" for k, v in extra["core"].items()))
    for p in extra.get("pages", []):
        known = "; ".join(f["statement"] for f in p["facts"][:6])
        role = f" ({p['role']})" if p.get("role") else ""
        last = f", last seen {stamp(p['last_seen_ms'], cfg)}" if p.get("last_seen_ms") else ""
        out.append(f"[P{p['id']}] {p['kind']} {p['name']}{role}{last}. {p.get('summary') or ''} {known}".strip())
    for r in extra.get("reflections", []):
        out.append(f"[R{r['id']}] reflection on {r['day']}: {r['text']}")
    for h in extra.get("howtos", []):
        out.append(f"[H{h['id']}] how-to: {h['title']}: {h['steps']}")
    for c in extra.get("context", []):
        out.append(f"[X] {c}")
    for p in extra.get("photos", []):
        out.append(f"[X] photo from your glasses at {stamp(p['ts_ms'], cfg)}: {p.get('caption') or ''} "
                   f"{('(text in it: ' + p['text'][:300] + ')') if p.get('text') else ''}".strip())
    for d in extra.get("docs", []):
        out.append(f"[D{d['id']}] from your library, \"{d['title']}\" page {d['page']}: {d['text']}")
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
moments you rely on with their ids, like [#123], [F4], [P2] or [D7] (a library page). If the material does not answer it, say
plainly that it isn't in your memory. Two to five sentences. Times are India time. Now: {now}.

QUESTION: {question}

MATERIAL:
{material}

Reply with JSON only: {{"answer": "...", "cited": [123, 456]}}"""


def answer(mem, question, cfg=None, emb=None):
    cfg = cfg or config()
    question = question.strip()[:500]
    if emb is None:
        try:
            import embed
            emb = embed.get(cfg)
        except Exception:  # noqa: BLE001 - no numpy/onnx here: words-only search
            emb = None
    lines, facts, summaries, words, extra = gather(mem, question, cfg, emb)
    by_id = {r["id"]: r for r in lines}
    if not lines and not facts and not summaries and not extra["pages"] and not extra["reflections"] \
            and not extra.get("docs"):
        return {"answer": "I don't have anything about that in memory yet.", "citations": [], "window": words}
    prompt = PROMPT.format(now=stamp(now_ms(), cfg), question=question,
                           material=_render(lines, facts, summaries, cfg, extra))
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
    text = re.sub(r"\s*\[X\]", "", text)   # place/payment context is internal, not a citation
    doc_ids = [int(x) for x in re.findall(r"\[D(\d+)\]", text)]
    if error is None:
        doc_ids += [int(str(x)[1:]) for x in reply.get("cited", []) if re.fullmatch(r"D\d+", str(x))]
    docs_by_id = {d["id"]: d for d in extra.get("docs", [])}
    documents = [{"id": i, "title": docs_by_id[i]["title"], "page": docs_by_id[i]["page"], "text": docs_by_id[i]["text"][:300]}
                 for i in dict.fromkeys(doc_ids) if i in docs_by_id]
    return {"answer": text, "citations": citations, "documents": documents, "window": words,
            **({"error": error} if error else {})}


def cite(mem, row, cfg=None):
    chunk = mem.audio_for(row["chunk"]) if row.get("chunk") else None
    return {"id": row["id"], "time": stamp(row["start_ms"], cfg), "start_ms": row["start_ms"],
            "speaker": row["speaker"], "source": row["source"], "text": row["text"],
            "conversation_id": row.get("conversation_id"),
            "has_audio": bool(chunk and chunk.get("audio_path"))}
