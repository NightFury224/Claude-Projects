#!/usr/bin/env python3
"""Jarvis memory as an MCP server, so every Claude chat on the Pi can look things up in your memory.

It talks MCP over stdin/stdout (no network port at all) and needs only Python's standard library.
Register it once for every Claude Code session of this user:
    claude mcp add --scope user jarvis -- python3 ~/jarvis/mcp_server.py

Tools: search_memory, recent_conversations, get_conversation, memory_facts, open_promises, remember,
person_page, list_people, howto, reflections, ideas, brag_document. (The vault is never exposed here.)
"""
import json
import sys
import traceback
from pathlib import Path

from common import HOME, config, now_ms, stamp
from memory import Memory

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

TOOLS = [
    {"name": "search_memory",
     "description": "Search the owner's recorded conversations and saved notes (English and Hindi/Hinglish, "
                    "transcribed automatically). Returns matching lines with their time, who spoke "
                    "('you' is the owner) and a conversation id to open for context.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "words to look for"},
         "days": {"type": "number", "description": "only the last N days (optional)"},
         "only_me": {"type": "boolean", "description": "only lines the owner said"}},
         "required": ["query"]}},
    {"name": "recent_conversations",
     "description": "The owner's conversations in the last N days with their titles and summaries, newest first.",
     "inputSchema": {"type": "object", "properties": {"days": {"type": "number", "default": 1}}}},
    {"name": "get_conversation",
     "description": "One whole conversation, line by line, by its id (from search_memory or recent_conversations).",
     "inputSchema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}},
    {"name": "memory_facts",
     "description": "Facts learned from conversations (decisions, plans, names and roles, numbers, dates), each "
                    "with when it became true and, if it changed, when it stopped being true.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "person, project or topic (optional)"},
         "include_ended": {"type": "boolean", "description": "also facts that are no longer true"}}}},
    {"name": "open_promises",
     "description": "Things the owner or others committed to do that are still open, with due times if known.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "person_page",
     "description": "Everything known about one person, place, project or organisation: role, facts with dates, "
                    "recent conversations, open promises and who else they are linked with.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}},
    {"name": "list_people",
     "description": "People, places, projects or organisations in memory, optionally by role (mentor, investor, "
                    "guide, customer...).",
     "inputSchema": {"type": "object", "properties": {
         "kind": {"type": "string", "enum": ["person", "place", "project", "org"]},
         "role": {"type": "string"}}}},
    {"name": "howto",
     "description": "How-tos the owner explained or was told (steps), matching a topic.",
     "inputSchema": {"type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]}},
    {"name": "reflections",
     "description": "Jarvis's nightly reflections on the owner's days: themes, patterns, what mattered.",
     "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer", "default": 7}}}},
    {"name": "ideas",
     "description": "Ideas the owner has voiced (product, startup, project), most often repeated first.",
     "inputSchema": {"type": "object", "properties": {"recurring_only": {"type": "boolean"}}}},
    {"name": "brag_document",
     "description": "The owner's wins, achievements and praise, by day, for reviews and reflection.",
     "inputSchema": {"type": "object", "properties": {"since": {"type": "string", "description": "YYYY-MM-DD"}}}},
    {"name": "papers",
     "description": "The owner's DDP paper library: reading list with status and notes, searchable, with "
                    "citations in IEEE, APA or BibTeX. The full text of saved PDFs is in search_memory's library.",
     "inputSchema": {"type": "object", "properties": {
         "query": {"type": "string", "description": "words in title, authors, abstract or notes (optional)"},
         "style": {"type": "string", "enum": ["ieee", "apa", "bibtex"], "description": "citation style"}}}},
    {"name": "lab_log",
     "description": "The owner's DDP lab journal as a structured experiment log: what was done, parameters, "
                    "results, issues and next steps, with linked photos and data files; plus the report countdown.",
     "inputSchema": {"type": "object", "properties": {"days": {"type": "number", "description": "last N days (default 30)"}}}},
    {"name": "remember",
     "description": "Save a note to the owner's memory, for something they asked you to remember.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
]


def who(row):
    if row["source"] != "audio":
        return "note"
    return {"me": "you", "other": "someone else"}.get(row["speaker"], "unknown")


def _emb(cfg):
    try:
        import embed
        return embed.get(cfg)
    except Exception:  # noqa: BLE001 - words-only search
        return None


def run_tool(name, args, mem, cfg):
    import brain
    brain.ensure(mem)
    if name == "search_memory":
        days = args.get("days")
        rows = brain.search(mem, str(args.get("query", "")), _emb(cfg),
                            since_ms=now_ms() - int(float(days) * 86_400_000) if days else None,
                            speaker="me" if args.get("only_me") else None, limit=25)
        if not rows:
            return "Nothing in memory matches that."
        return "\n".join(f"{stamp(r['start_ms'], cfg)} · {who(r)} · conversation {r['conversation_id'] or '-'}: "
                         f"{r['text']}" for r in rows)
    if name == "recent_conversations":
        days = float(args.get("days") or 1)
        convs = mem.conversations(since_ms=now_ms() - int(days * 86_400_000), limit=60)
        if not convs:
            return "No conversations recorded in that time."
        return "\n".join(f"[{c['id']}] {stamp(c['start_ms'], cfg)}: {c.get('title') or '(no notes yet)'}"
                         + (f" — {c['summary']}" if c.get("summary") else "") for c in convs)
    if name == "get_conversation":
        conv = mem.conversation(int(args["id"]))
        if not conv:
            return "No such conversation (or it was deleted)."
        head = f"{stamp(conv['start_ms'], cfg)} to {stamp(conv['end_ms'], cfg)}"
        if conv.get("title"):
            head += f": {conv['title']}. {conv.get('summary') or ''}"
        return head + "\n" + "\n".join(f"{stamp(l['start_ms'], cfg)} {who(l)}: {l['text']}" for l in conv["lines"])
    if name == "memory_facts":
        facts = mem.facts(args.get("query") or None, current_only=not args.get("include_ended"), limit=40)
        if not facts:
            return "No facts recorded about that."
        out = []
        for f in facts:
            when = f"since {stamp(f['valid_from_ms'], cfg)}" if f.get("valid_from_ms") else ""
            if f.get("valid_to_ms"):
                when += f", ended {stamp(f['valid_to_ms'], cfg)}"
            out.append(f"({f['kind']}) {f['subject']}: {f['statement']} [{when}]")
        return "\n".join(out)
    if name == "open_promises":
        rows = mem.open_promises()
        if not rows:
            return "No open promises."
        return "\n".join(f"{p['statement']}" + (f" (due {stamp(p['due_ms'], cfg)})" if p.get("due_ms") else "")
                         for p in rows)
    if name == "person_page":
        p = brain.page(mem, str(args.get("name", "")))
        if not p:
            return "Nobody by that name in memory."
        out = [f"{p['kind']}: {p['name']}" + (f" ({p['role']})" if p.get("role") else "")
               + (f", also called {', '.join(p['aliases'])}" if p["aliases"] else "")]
        if p.get("summary"):
            out.append(p["summary"])
        out += [f"- {f['statement']}" for f in p["facts"][:15]]
        out += [f"- promise: {f['statement']}" for f in p["promises"]]
        out += [f"- earlier, no longer true: {f['statement']}" for f in p["past_facts"][:5]]
        out += [f"- {stamp(c['start_ms'], cfg)}: {c.get('title') or 'conversation'} [conversation {c['id']}]"
                for c in p["conversations"]]
        if p["related"]:
            out.append("Linked with: " + ", ".join(f"{r['name']} ({r['shared']})" for r in p["related"]))
        return "\n".join(out)
    if name == "list_people":
        rows = brain.entities(mem, args.get("kind") or None, args.get("role") or None)
        return "\n".join(f"{r['kind']}: {r['name']}" + (f" ({r['role']})" if r.get("role") else "") for r in rows) \
            or "Nobody recorded yet."
    if name == "howto":
        rows = brain.procedures(mem, str(args.get("topic", "")))
        return "\n\n".join(f"{r['title']}:\n{r['steps']}" for r in rows) or "No how-to on that."
    if name == "reflections":
        rows = mem.db.execute("SELECT * FROM reflections ORDER BY id DESC LIMIT ?", (int(args.get("limit") or 7),))
        return "\n".join(f"{r['day']}: {r['text']}" for r in rows) or "No reflections yet."
    if name == "ideas":
        rows = brain.ideas(mem, recurring_only=bool(args.get("recurring_only")))
        return "\n".join(f"({r['mentions']}x) {r['text']}" for r in rows) or "No ideas noted yet."
    if name == "brag_document":
        rows = brain.brag_entries(mem, args.get("since") or None)
        return "\n".join(f"{r['day']}: {r['text']}" for r in rows) or "No wins recorded yet."
    if name == "papers":
        import papers
        papers.ensure(mem)
        fmt = papers.STYLES.get(args.get("style") or "ieee", papers.ieee)
        rows = papers.papers(mem, args.get("query") or "")
        if not rows:
            return "No papers in the library" + (" match that." if args.get("query") else " yet.")
        return "\n\n".join(f"#{p['id']} [{p['key']}] ({p['status']}) {fmt(p)}" +
                            (f"\nNotes: {p['notes']}" if p.get("notes") else "") for p in rows[:25])
    if name == "lab_log":
        import ddp
        rows = ddp.lab_log(ddp.ensure(mem), now_ms() - int(float(args.get("days") or 30) * 86_400_000))
        head = ddp.countdown_line(cfg)
        body = "\n".join(f"{stamp(e['ts_ms'], cfg)} · {e.get('experiment') or 'entry'}: {e['text']}"
                         + (f" | parameters {json.dumps(e['parameters'], ensure_ascii=False)}" if e["parameters"] else "")
                         + (f" | results: {e['results']}" if e.get("results") else "")
                         + (f" | issues: {e['issues']}" if e.get("issues") else "")
                         + (f" | files: {', '.join(Path(f['path']).name for f in e['files'])}" if e["files"] else "")
                         for e in rows)
        return (head + "\n" if head else "") + (body or "No lab entries in that time.")
    if name == "remember":
        text = str(args.get("text", "")).strip()
        if not text:
            raise ValueError("nothing to remember")
        mem.add_note(text[:4000], now_ms(), source="note-claude")
        return "Saved to memory."
    raise ValueError(f"unknown tool {name}")


def handle(msg, mem, cfg):
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:          # a notification (e.g. notifications/initialized): no reply
        return None
    if method == "initialize":
        asked = (msg.get("params") or {}).get("protocolVersion")
        result = {"protocolVersion": asked if asked in VERSIONS else VERSIONS[0],
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "jarvis-memory", "version": "1.0"},
                  "instructions": "The owner's personal memory: their recorded conversations, notes and facts. "
                                  "Search it when they ask about something they said, heard, decided or promised."}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        params = msg.get("params") or {}
        try:
            text, error = run_tool(params.get("name"), params.get("arguments") or {}, mem, cfg), False
        except Exception as e:  # noqa: BLE001 - reported to the model as a tool error
            text, error = f"Error: {e}", True
        result = {"content": [{"type": "text", "text": text}], "isError": error}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def main():
    cfg = config()
    mem = Memory(HOME / "memory.db", gap_ms=cfg["conversation_gap_min"] * 60_000)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            reply = handle(msg, mem, cfg)
        except Exception:  # noqa: BLE001
            traceback.print_exc(file=sys.stderr)
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
