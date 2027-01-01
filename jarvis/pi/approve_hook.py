#!/usr/bin/env python3
"""Claude Code PermissionRequest hook: approve a Pi chat's action from your phone.

When a Claude Code session on the Pi is about to ask permission for a tool call, this hook sends
the request to you on Telegram (through telegram_bot.py) with Allow / Deny buttons and waits for
your tap. Only your own Telegram account's taps count.

If the bot isn't running, or you don't answer within JARVIS_APPROVAL_WAIT seconds (default 300),
the hook steps aside and the normal permission prompt decides: silence never means yes.
Anything that looks like a secret (tokens, passwords, keys) is blanked out before the request
leaves the Pi, since Telegram messages pass through Telegram's servers.

Add to a session's .claude/settings.local.json (or ~/.claude/settings.json for every session):
  {"hooks": {"PermissionRequest": [{"matcher": "*", "hooks": [{"type": "command",
     "command": "python3 /home/USER/jarvis/approve_hook.py", "timeout": 330}]}]}}
"""
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("JARVIS_HOME", Path.home() / "jarvis"))
WAIT = int(os.environ.get("JARVIS_APPROVAL_WAIT", "300"))
BOT_ALIVE_S = 180

SECRET_PATTERNS = [
    (re.compile(r"(?i)\b(pass(word)?|passwd|pwd|token|secret|api[_-]?key|auth|bearer|cookie|session)"
                r"(\s*[=:]\s*|\s+)(['\"]?)[^\s'\"&]{4,}"), r"\1\3\4[hidden]"),
    (re.compile(r"(?i)authorization:\s*\S+(\s+\S+)?"), "Authorization: [hidden]"),
    (re.compile(r"(https?://)[^/\s:@]+:[^/\s@]+@"), r"\1[hidden]@"),
    (re.compile(r"\b(sk-[A-Za-z0-9_-]{10,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abpr]-[A-Za-z0-9-]{10,}"
                r"|AIza[0-9A-Za-z_-]{20,}|\d{8,10}:[A-Za-z0-9_-]{30,})"), "[hidden]"),
    (re.compile(r"\b[A-Za-z0-9+/_-]{32,}={0,2}\b"), "[hidden]"),   # long random-looking strings
    (re.compile(r"ntfy\.sh/[A-Za-z0-9_-]+"), "ntfy.sh/[hidden]"),  # private alert topics
]


def redact(text):
    for pattern, repl in SECRET_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def summarise(tool, inp):
    if tool == "Bash":
        text = inp.get("command", "")
        if inp.get("description"):
            text = f"{inp['description']}\n$ {text}"
    elif tool in ("Edit", "Write", "MultiEdit", "NotebookEdit", "Read"):
        text = inp.get("file_path") or inp.get("notebook_path") or ""
    elif tool in ("WebFetch", "WebSearch"):
        text = inp.get("url") or inp.get("query") or ""
    else:
        text = json.dumps(inp, ensure_ascii=False)
    text = redact(str(text))
    return text if len(text) <= 700 else text[:700] + " …"


def bot_alive():
    beat = HOME / "approvals" / ".bot_alive"
    return beat.exists() and time.time() - beat.stat().st_mtime < BOT_ALIVE_S


def main():
    try:
        event = json.load(sys.stdin)
    except ValueError:
        return  # no decision: the normal prompt handles it
    if event.get("hook_event_name") not in (None, "PermissionRequest") or not bot_alive():
        return
    folder = HOME / "approvals"
    rid = secrets.token_hex(8)
    request, decision = folder / f"{rid}.json", folder / f"{rid}.decision"
    tool = event.get("tool_name", "?")
    where = Path(event.get("cwd") or "").name or "A Pi chat"
    request.write_text(json.dumps({"tool": tool, "where": f"The chat in {where}",
                                   "summary": summarise(tool, event.get("tool_input") or {}),
                                   "created_ms": int(time.time() * 1000)}))
    try:
        deadline = time.time() + WAIT
        while time.time() < deadline:
            if decision.exists():
                choice = decision.read_text().strip()
                out = {"behavior": "allow"} if choice == "allow" else \
                      {"behavior": "deny", "message": "Denied from your phone (Telegram)."}
                print(json.dumps({"hookSpecificOutput": {"hookEventName": "PermissionRequest", "decision": out}}))
                return
            time.sleep(1)
    finally:
        request.unlink(missing_ok=True)
        decision.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
