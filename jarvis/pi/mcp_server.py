#!/usr/bin/env python3
"""Jarvis memory as an MCP server, so every Claude chat on the Pi can look things up in your memory.

It talks MCP over stdin/stdout (no network port at all) and needs only Python's standard library.
Register it once for every Claude Code session of this user:
    claude mcp add --scope user jarvis -- python3 ~/jarvis/mcp_server.py

Tools: search_memory, recent_conversations, get_conversation, memory_facts, open_promises, remember.
"""
import json
import sys
import traceback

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
    {"name": "remember",
     "description": "Save a note to the owner's memory, for something they asked you to remember.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
]


def who(row):
    if row["source"] != "audio":
        return "note"
    return {"me": "you", "other": "someone else"}.get(row["speaker"], "unknown")


def run_tool(name, args, mem, cfg):
    if name == "search_memory":
        days = args.get("days")
        rows = mem.search(str(args.get("query", "")),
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
