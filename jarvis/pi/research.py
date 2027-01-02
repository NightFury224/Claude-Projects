#!/usr/bin/env python3
"""Overnight work for the startup and making side of Jarvis.

  research.py radar        research the next startup-radar topic (one per night, in turn) with web search;
                           the report goes into your library and onto tomorrow's morning cards
  research.py build        build the next queued prototype (a static web app) in its own folder;
                           its private tailnet link arrives as a card in the morning
  research.py ddp          draft the weekly DDP update from your lab journal (Fridays)
  research.py papers       look for new papers on your /watch topics (arXiv, OpenAlex); they arrive as cards

Both radar and build use Claude Code on your plan. Research may only search and read the web. Builds may
only read and write files inside that prototype's folder (checked: a write elsewhere is refused), with no
shell and no network.
"""
import json
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import brain
import library
import life
from common import HOME, config, read_secret, tz
from llm import LLMError, find_claude
from memory import Memory

RADAR = """Research this space for an early-stage founder based in India: {topic}

Cover, with a source link for every claim:
1. Who is already doing this (companies and products, what exactly they offer, funding if public), India first.
2. What changed in the last 3 months (launches, funding rounds, regulation, pricing).
3. Signs of demand in India (market size estimates, adoption numbers), saying how reliable each source is.
4. Gaps a new entrant could take, and the strongest reason this might not work.

Write it as a markdown report under 700 words. End with a "Sources" list of the links you used."""

BUILD = """Build a working prototype of this idea as a static web app in the current folder: {spec}

Rules: index.html plus any .js/.css files you need, in this folder only. No build step, no frameworks
from the internet, no network requests (use made-up sample data where real data would go). Make it
usable on a phone screen. Finish by writing README.md with 3 lines: what it does, how to use it, what
is fake."""


def claude_agent(prompt, tools, cwd, model="sonnet", timeout=1800, extra=(), allow=None):
    program = find_claude()
    if not program:
        raise LLMError("Claude Code is not installed for this user")
    token = read_secret("claude_token")
    import os
    env = {**os.environ, **({"CLAUDE_CODE_OAUTH_TOKEN": token} if token else {})}
    args = [program, "-p", "--model", model, "--tools", tools, "--allowedTools", allow or tools, "--strict-mcp-config",
            "--setting-sources", "local", "--no-session-persistence", "--output-format", "text", *extra]
    try:
        out = subprocess.run(args, input=prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
                             cwd=cwd, env=env, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise LLMError(f"took over {timeout // 60} minutes") from None
    if out.returncode != 0 or not out.stdout.strip():
        raise LLMError((out.stderr or out.stdout or f"exit {out.returncode}").strip()[:300])
    return out.stdout.strip()


def radar(mem, cfg, topic=None, run=claude_agent):
    topics = life.kv_get(mem, "radar_topics", [])
    if not topics and not topic:
        return None
    if topic is None:
        turn = life.kv_get(mem, "radar_turn", 0)
        topic = topics[turn % len(topics)]
        life.kv_set(mem, "radar_turn", turn + 1)
    with tempfile.TemporaryDirectory(prefix="jarvis-radar-") as work:
        report = run(RADAR.format(topic=topic), "WebSearch,WebFetch", work, timeout=1200, extra=("--max-turns", "30"))
    day = datetime.now(tz(cfg)).strftime("%Y-%m-%d")
    doc = library.add_text(library.ensure(mem), f"Startup radar: {topic} ({day})", report, source="radar", collection="radar")
    brain.add_card(brain.ensure(mem), day, "radar", f"Radar: {topic}", report[:600] + ("…" if len(report) > 600 else ""))
    return doc


def build(mem, cfg, run=claude_agent):
    queued = [b for b in life.builds(mem, "queued")]
    if not queued:
        return None
    b = queued[-1]  # oldest first
    folder = HOME / "prototypes" / f"{b['id']}-{b['slug']}"
    folder.mkdir(parents=True, exist_ok=True)
    with mem.db:
        mem.db.execute("UPDATE builds SET status='building' WHERE id=?", (b["id"],))
    try:
        # "Write(*)" (not bare "Write") pre-approves writing only inside the working folder; anything
        # outside would need a prompt, and headless runs deny prompts. Reading is scoped the same way,
        # so a prototype can't read your secrets into a page.
        note = run(BUILD.format(spec=b["spec"]), "Write,Edit,Read,Glob", str(folder), timeout=2400,
                   extra=("--max-turns", "60"), allow="Write(*),Edit(*),Read(*),Glob(*)")
        ok = (folder / "index.html").exists()
    except LLMError as e:
        note, ok = str(e), False
    with mem.db:
        mem.db.execute("UPDATE builds SET status=?, done_ms=?, note=? WHERE id=?",
                       ("ready" if ok else "failed", life.now(), note[:2000], b["id"]))
    day = datetime.now(tz(cfg)).strftime("%Y-%m-%d")
    if ok:
        brain.add_card(brain.ensure(mem), day, "prototype", f"Prototype ready: {b['slug']}",
                       f"Open it on your tailnet: /p/{b['key']}/index.html")
    return {"id": b["id"], "ok": ok, "folder": str(folder)}


def main(argv):
    cfg = config()
    mem = brain.ensure(life.ensure(Memory(HOME / "memory.db")))
    try:
        what = argv[0] if argv else "radar"
        if what == "radar":
            print(json.dumps({"radar_doc": radar(mem, cfg)}), file=sys.stderr)
        elif what == "build":
            print(json.dumps({"build": build(mem, cfg)}), file=sys.stderr)
        elif what == "papers":
            import papers
            found = papers.watch(papers.ensure(mem))
            n = papers.watch_cards(mem, found, datetime.now(tz(cfg)).strftime("%Y-%m-%d"))
            import brief
            import rules
            for topic, items in found.items():
                for it in items:
                    rules.emit(mem, "paper", {"topic": topic, "title": it["title"], "ident": it.get("ident")}, brief.send)
            print(json.dumps({"new_papers": n}), file=sys.stderr)
        elif what == "ddp":
            draft = life.ddp_weekly(mem, cfg)
            if draft:
                import brief
                brief.send(f"Draft DDP update for your guide:\n\nSubject: {draft['subject']}\n\n{draft['body']}")
    except LLMError as e:
        print(f"{argv}: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        mem.close()


if __name__ == "__main__":
    main(sys.argv[1:])
