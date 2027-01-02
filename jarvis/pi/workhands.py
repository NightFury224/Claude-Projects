"""Work hands: research on demand, documents drafted from your memory, Claude Code jobs in your project
folders (you approve the diff before anything in the real folder changes), and page watches.

Code jobs run in a separate git worktree with file tools only (Read/Edit/Write/Glob/Grep scoped to that
worktree: no shell, no network). Applying the diff is an act after your tap; committing and pushing stay yours.
"""
import hashlib
import json
import re
import shutil
import subprocess
import time
import urllib.request
from datetime import datetime
from pathlib import Path

import hands
from common import HOME, config, tz
from llm import complete, parse_json

SCHEMA = """
CREATE TABLE IF NOT EXISTS code_jobs(id INTEGER PRIMARY KEY, folder TEXT, task TEXT, worktree TEXT, status TEXT,
  diff TEXT, note TEXT, created_ms INTEGER);
CREATE TABLE IF NOT EXISTS web_watches(id INTEGER PRIMARY KEY, url TEXT, condition TEXT, every_h REAL DEFAULT 6,
  last_ms INTEGER, last_hash TEXT, met INTEGER DEFAULT 0, evidence TEXT, created_ms INTEGER);
"""
RESEARCH = """Research this for the owner, a final-year engineering student in India starting work soon: {topic}

Search and read the web. Be specific and current, give numbers with units, and say where sources disagree.
Markdown, under 800 words, ending with a "Sources" list of the links you used."""
DRAFT = """Draft this document for the owner from the material below: {what}

Use only facts from the material; where something needed is missing, write [TODO: what]. Plain, specific,
in the owner's voice (first person). Markdown.

MATERIAL FROM HIS MEMORY:
{material}

Reply with JSON only: {{"title": "short title", "markdown": "the document"}}"""
WATCH = """Here is the current text of a web page the owner is watching, and his condition. Is the condition met
right now? Judge only from the page.

CONDITION: {condition}
PAGE ({url}):
{text}

Reply with JSON only: {{"met": true or false, "evidence": "the words on the page that decide it, or why not"}}"""


def ensure(mem):
    hands.ensure(mem)
    if not getattr(mem, "_workhands", False):
        mem.db.executescript(SCHEMA)
        mem._workhands = True
    return mem


def now():
    return int(time.time() * 1000)


# ------------------------------------------------------------------ research and drafts
def research(mem, topic, cfg=None, run=None):
    import brain
    import library
    import research as R
    run = run or R.claude_agent
    import tempfile
    with tempfile.TemporaryDirectory(prefix="jarvis-research-") as work:
        report = run(RESEARCH.format(topic=topic), "WebSearch,WebFetch", work, timeout=1500, extra=("--max-turns", "30"))
    day = datetime.now(tz(cfg or config())).strftime("%Y-%m-%d")
    did = library.add_text(library.ensure(mem), f"Research: {topic} ({day})", report, source="research",
                           collection="research")
    hands.log(mem, None, "research", f"doc {did}: {topic}")
    return did, report


def draft(mem, what, cfg=None, emb=None):
    import ask
    import library
    cfg = cfg or config()
    lines, facts, summaries, _, extra = ask.gather(mem, what, cfg, emb)
    material = "\n".join([f"- {f.get('subject', '')}: {f.get('statement', '')}" for f in facts[:30]] +
                         [f"- {s.get('title') or ''}: {s.get('summary') or ''}" for s in summaries[:15]] +
                         [f"- [{d.get('title', '')}] {d.get('text', '')[:400]}" for d in (extra.get("docs") or [])[:8]] +
                         [f"- {l.get('text', '')}" for l in lines[:40]])
    r = parse_json(complete(DRAFT.format(what=what, material=material[:20000] or "none"), cfg))
    folder = HOME / "drafts"
    folder.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-z0-9]+", "-", str(r.get("title") or what).lower()).strip("-")[:50] or "draft"
    path = folder / f"{datetime.now(tz(cfg)).strftime('%Y-%m-%d')}-{slug}.md"
    path.write_text(f"# {r.get('title') or what}\n\n{r.get('markdown', '').strip()}\n", encoding="utf-8")
    hands.log(mem, None, "draft", str(path))
    return path


# ------------------------------------------------------------------ code agent
def code_folders(cfg=None):
    return {k: str(Path(v).expanduser()) for k, v in ((cfg or config()).get("code_folders") or {}).items()}


def git(folder, *args, check=True):
    return subprocess.run(["git", "-C", str(folder), *args], capture_output=True, text=True, check=check)


def code_job(mem, name, task, cfg=None, run=None, send=None):
    """Run a Claude Code job on a copy of one of your project folders and offer the diff for your tap."""
    import research as R
    ensure(mem)
    cfg = cfg or config()
    folders = code_folders(cfg)
    if name not in folders:
        raise ValueError(f"Add the folder to config.json first: \"code_folders\": {{\"{name}\": \"~/path\"}}. "
                         f"Known: {', '.join(folders) or 'none'}")
    src = Path(folders[name])
    if git(src, "rev-parse", "--is-inside-work-tree", check=False).returncode != 0:
        raise ValueError(f"{src} isn't a git repository; code jobs only run on git folders, so every change is a diff.")
    with mem.db:
        jid = mem.db.execute("INSERT INTO code_jobs(folder, task, status, created_ms) VALUES (?,?,?,?)",
                             (name, task[:2000], "running", now())).lastrowid
    wt = HOME / "code" / f"{jid}-{name}"
    wt.parent.mkdir(parents=True, exist_ok=True)
    git(src, "worktree", "add", "--detach", str(wt), "HEAD")
    dirty = git(src, "diff", "HEAD", check=False).stdout     # your uncommitted work comes along
    if dirty.strip():
        subprocess.run(["git", "-C", str(wt), "apply", "-"], input=dirty, text=True, check=False)
        git(wt, "add", "-A", check=False)
        git(wt, "-c", "user.email=jarvis@localhost", "-c", "user.name=Jarvis", "commit", "-q", "-m", "your work in progress",
            check=False)
    run = run or R.claude_agent
    prompt = (f"In this project folder, do this task: {task}\n\nMake the smallest change that does it, matching the "
              f"project's style. Don't run anything (you have no shell). End with 3 lines: what you changed, how to "
              f"check it, anything left undone.")
    try:
        note = run(prompt, "Read,Edit,Write,Glob,Grep", str(wt), timeout=2400, extra=("--max-turns", "60"),
                   allow="Read(*),Edit(*),Write(*),Glob(*),Grep(*)")
    except Exception as e:  # noqa: BLE001
        note = f"failed: {e}"
    git(wt, "add", "-A", check=False)
    diff = git(wt, "diff", "--cached", "HEAD", check=False).stdout
    with mem.db:
        mem.db.execute("UPDATE code_jobs SET worktree=?, status=?, diff=?, note=? WHERE id=?",
                       (str(wt), "ready" if diff.strip() else "no change", diff[:200000], note[:4000], jid))
    if not diff.strip():
        cleanup(mem, jid)
        return {"id": jid, "diff": "", "note": note}
    stat = git(wt, "diff", "--cached", "--stat", "HEAD", check=False).stdout
    preview = f"{note.strip()[:1200]}\n\n{stat.strip()[-1500:]}"
    action = hands.propose(mem, "code", "code.apply", f"Apply code job {jid} to {name}: {task[:80]}", preview,
                           {"job": jid}, needs=3, send=send)
    return {"id": jid, "diff": diff, "note": note, "action": action}


@hands.executor("code.apply")
def apply(mem, payload):
    """Your tap: the job's diff goes into your real folder as uncommitted changes (commit and push are yours)."""
    job = dict(mem.db.execute("SELECT * FROM code_jobs WHERE id=?", (payload["job"],)).fetchone())
    src = Path(code_folders()[job["folder"]])
    p = subprocess.run(["git", "-C", str(src), "apply", "--3way", "-"], input=job["diff"], text=True,
                       capture_output=True)
    if p.returncode != 0:
        raise RuntimeError(f"the diff didn't apply cleanly: {(p.stderr or p.stdout).strip()[:400]}")
    cleanup(mem, job["id"], "applied")
    return f"applied to {src} (not committed)"


def cleanup(mem, jid, status=None):
    row = mem.db.execute("SELECT folder, worktree FROM code_jobs WHERE id=?", (jid,)).fetchone()
    if row and row["worktree"]:
        src = code_folders().get(row["folder"])
        if src:
            git(src, "worktree", "remove", "--force", row["worktree"], check=False)
        shutil.rmtree(row["worktree"], ignore_errors=True)
    if status:
        with mem.db:
            mem.db.execute("UPDATE code_jobs SET status=? WHERE id=?", (status, jid))


# ------------------------------------------------------------------ page watches
def watch_add(mem, url, condition, every_h=6):
    if not re.match(r"https?://", url):
        raise ValueError("A watch needs a link starting with http:// or https://")
    with ensure(mem).db:
        return mem.db.execute("INSERT INTO web_watches(url, condition, every_h, created_ms) VALUES (?,?,?,?)",
                              (url, condition.strip()[:300], float(every_h), now())).lastrowid


def watches(mem):
    return [dict(r) for r in ensure(mem).db.execute("SELECT * FROM web_watches ORDER BY id")]


def watch_remove(mem, wid):
    with ensure(mem).db:
        return mem.db.execute("DELETE FROM web_watches WHERE id=?", (wid,)).rowcount


def fetch_text(url):
    import library
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (jarvis page watch)"})
    with urllib.request.urlopen(req, timeout=30) as r:
        html = r.read(3_000_000).decode("utf-8", "replace")
    return library._main_text(html)


def check_watches(mem, cfg=None, fetch=None, judge=None, send=None):
    """Due watches are fetched; the model judges the condition only when the page changed. You hear when it
    becomes true (level 1: Jarvis never buys, books or submits from a watch)."""
    ensure(mem)
    cfg = cfg or config()
    fetch = fetch or fetch_text
    judge = judge or (lambda prompt: parse_json(complete(prompt, cfg)))
    out = []
    for w in watches(mem):
        if w["last_ms"] and now() - w["last_ms"] < w["every_h"] * 3_600_000:
            continue
        try:
            text = fetch(w["url"])[:12000]
        except Exception as e:  # noqa: BLE001
            hands.log(mem, None, "watch failed", f"{w['url']}: {e}")
            continue
        h = hashlib.sha256(text.encode()).hexdigest()
        with mem.db:
            mem.db.execute("UPDATE web_watches SET last_ms=? WHERE id=?", (now(), w["id"]))
        if h == w["last_hash"]:
            continue
        r = judge(WATCH.format(condition=w["condition"], url=w["url"], text=text))
        met = bool(r.get("met"))
        with mem.db:
            mem.db.execute("UPDATE web_watches SET last_hash=?, met=?, evidence=? WHERE id=?",
                           (h, int(met), str(r.get("evidence", ""))[:600], w["id"]))
        if met and not w["met"]:
            out.append(hands.propose(mem, "web", "notice", f"Watch {w['id']}: {w['condition']}",
                                     f"{r.get('evidence', '')}\n{w['url']}", needs=1, send=send))
    return out
