"""DDP (ME 594) copilot: the lab journal becomes a structured experiment log, photos and data files are
linked to it, your own analysis script is rerun on new data with a note on what changed, and thesis
chapters are assembled from your notes, figures and papers, with a countdown to the report and talk.

Chapter drafts are starting points built from your own material: rewrite them in your words and follow
your department's and guide's rules on AI assistance.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import time
from datetime import datetime
from pathlib import Path

import life
from common import HOME, config, stamp, tz
from llm import complete, parse_json

SCHEMA = """
CREATE TABLE IF NOT EXISTS lab_log(entry_id INTEGER PRIMARY KEY, experiment TEXT, parameters TEXT, results TEXT,
  issues TEXT, next TEXT, tags TEXT);
CREATE TABLE IF NOT EXISTS lab_files(id INTEGER PRIMARY KEY, entry_id INTEGER, ts_ms INTEGER, kind TEXT, path TEXT,
  caption TEXT);
CREATE TABLE IF NOT EXISTS analysis_runs(id INTEGER PRIMARY KEY, ts_ms INTEGER, ok INTEGER, stdout TEXT,
  figures TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS chapters(n INTEGER PRIMARY KEY, title TEXT, path TEXT, updated_ms INTEGER, cites TEXT);
"""
DEFAULTS = {"report_day": "2027-06-23", "talk_day": "2027-06-30", "analysis_cmd": "", "timeout_s": 900}
OUTLINE = ["Introduction", "Literature review", "Methodology", "Experimental setup", "Results and discussion",
           "Conclusions and future work"]
IMAGE = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
DATA = {".csv", ".tsv", ".xlsx", ".xls", ".json", ".txt", ".mat", ".dat", ".npz", ".npy", ".parquet", ".h5", ".bag",
        ".db3", ".mcap", ".log"}


def ensure(mem):
    life.ensure(mem)
    if not getattr(mem, "_ddp", False):
        mem.db.executescript(SCHEMA)
        mem._ddp = True
    return mem


def settings(cfg=None):
    return {**DEFAULTS, **((cfg or config()).get("ddp") or {})}


def folder(*parts):
    path = HOME.joinpath("ddp", *parts)
    path.mkdir(parents=True, exist_ok=True)
    return path


def now():
    return int(time.time() * 1000)


# ------------------------------------------------------------------ countdown
def countdown(cfg=None, today=None):
    s = settings(cfg)
    today = today or datetime.now(tz(cfg or config())).date()
    out = []
    for label, key in (("report", "report_day"), ("presentation", "talk_day")):
        try:
            days = (datetime.strptime(s[key], "%Y-%m-%d").date() - today).days
        except (TypeError, ValueError):
            continue
        if days >= 0:
            out.append((label, s[key], days))
    return out


def countdown_line(cfg=None, today=None):
    parts = [f"{label} in {days} days ({day[8:]}/{day[5:7]})" for label, day, days in countdown(cfg, today)]
    return ("DDP: " + ", ".join(parts)) if parts else ""


# ------------------------------------------------------------------ structured lab log
STRUCTURE = """These are entries from a mechanical engineering student's DDP lab journal (often dictated, Hindi
and English mixed). For each, pull out what was done. Keep numbers and units exactly as written; don't guess
values that aren't there.

{entries}

Reply with JSON only: {{"entries": [{{"id": entry id, "experiment": "short name of the experiment or task",
"parameters": {{"name": "value with unit"}}, "results": "what came out, with numbers", "issues": "problems, or empty",
"next": "what to do next, or empty", "tags": ["2-4 short labels"]}}]}}"""


def structure_pending(mem, cfg=None, limit=20):
    """Turn new lab journal entries into structured rows (run from the notes timer)."""
    ensure(mem)
    rows = mem.db.execute("SELECT j.* FROM lab_journal j LEFT JOIN lab_log l ON l.entry_id=j.id "
                          "WHERE l.entry_id IS NULL ORDER BY j.id LIMIT ?", (limit,)).fetchall()
    if not rows:
        return 0
    text = "\n".join(f"[{r['id']}] {stamp(r['ts_ms'], cfg or config())}: {r['text']}" for r in rows)
    reply = parse_json(complete(STRUCTURE.format(entries=text[:16000]), cfg))
    ids = {r["id"] for r in rows}
    done = 0
    with mem.db:
        for e in reply.get("entries") or []:
            if not isinstance(e, dict) or e.get("id") not in ids:
                continue
            mem.db.execute("INSERT OR REPLACE INTO lab_log VALUES (?,?,?,?,?,?,?)",
                           (e["id"], str(e.get("experiment") or "")[:200],
                            json.dumps(e.get("parameters") or {}, ensure_ascii=False)[:4000],
                            str(e.get("results") or "")[:2000], str(e.get("issues") or "")[:1000],
                            str(e.get("next") or "")[:1000], json.dumps(e.get("tags") or [], ensure_ascii=False)))
            done += 1
    return done


def lab_log(mem, since_ms=0, limit=200):
    ensure(mem)
    out = []
    for r in mem.db.execute("SELECT j.id, j.ts_ms, j.text, l.* FROM lab_journal j LEFT JOIN lab_log l "
                            "ON l.entry_id=j.id WHERE j.ts_ms >= ? ORDER BY j.ts_ms DESC LIMIT ?", (since_ms, limit)):
        e = dict(r)
        e["parameters"] = json.loads(e.get("parameters") or "{}")
        e["tags"] = json.loads(e.get("tags") or "[]")
        e["files"] = [dict(f) for f in mem.db.execute("SELECT id, kind, path, caption FROM lab_files WHERE entry_id=?",
                                                      (e["id"],))]
        out.append(e)
    return out


def attach_file(mem, src, name, caption="", when=None):
    """A lab photo or data file: copied into ~/jarvis/ddp/files/DAY/ and linked to the lab entry from the
    last 6 hours (or a new entry made from its caption). Data files also land in ddp/data for analysis."""
    ensure(mem)
    when = when or now()
    day = datetime.fromtimestamp(when / 1000, tz(config())).strftime("%Y-%m-%d")
    safe = re.sub(r"[^\w.\-]+", "_", name)[:120] or "file"
    dest = folder("files", day) / safe
    i = 1
    while dest.exists():
        dest = dest.with_name(f"{Path(safe).stem}-{i}{Path(safe).suffix}")
        i += 1
    shutil.copyfile(src, dest)
    ext = dest.suffix.lower()
    kind = "photo" if ext in IMAGE else "data" if ext in DATA else "file"
    if kind == "data":
        shutil.copyfile(dest, folder("data") / dest.name)
    caption = re.sub(r"^(lab|data)\b[:\s-]*", "", caption.strip(), flags=re.I)
    row = mem.db.execute("SELECT id FROM lab_journal WHERE ts_ms >= ? ORDER BY ts_ms DESC LIMIT 1",
                         (when - 6 * 3600_000,)).fetchone()
    entry = row[0] if row and not caption else life.lab_entry(mem, caption or f"{kind}: {dest.name}", when,
                                                              source="file")
    with mem.db:
        fid = mem.db.execute("INSERT INTO lab_files(entry_id, ts_ms, kind, path, caption) VALUES (?,?,?,?,?)",
                             (entry, when, kind, str(dest), caption)).lastrowid
    return {"id": fid, "entry_id": entry, "kind": kind, "path": str(dest)}


# ------------------------------------------------------------------ rerun the analysis
CHANGED = """The owner's DDP analysis script just ran on new data. Compare this run's output with the last
one and explain in 2-5 plain sentences what changed and whether it matters (numbers, trends, anything odd).
If nothing important changed, say so.

LAST RUN:
{before}

THIS RUN:
{after}"""


def run_analysis(mem, cfg=None, runner=subprocess.run, explain=True):
    """Run your analysis command (config "ddp": {"analysis_cmd": "python3 analyse.py"}) in ~/jarvis/ddp/analysis.
    It gets DATA_DIR and OUT_DIR; figures it writes to OUT_DIR come back to you."""
    ensure(mem)
    cfg = cfg or config()
    s = settings(cfg)
    if not s["analysis_cmd"]:
        raise ValueError('Set your analysis command first: /analyse set python3 analyse.py (it runs in '
                         '~/jarvis/ddp/analysis, with DATA_DIR and OUT_DIR set).')
    out_dir = folder("analysis", "out", datetime.now(tz(cfg)).strftime("%Y-%m-%d-%H%M%S"))
    env = {**os.environ, "DATA_DIR": str(folder("data")), "OUT_DIR": str(out_dir)}
    try:
        p = runner(shlex.split(s["analysis_cmd"]), cwd=str(folder("analysis")), env=env, capture_output=True,
                   text=True, timeout=int(s["timeout_s"]))
        ok, stdout = p.returncode == 0, ((p.stdout or "") + ("\n" + p.stderr if p.returncode else ""))[-12000:]
    except subprocess.TimeoutExpired:
        ok, stdout = False, f"stopped after {s['timeout_s']} s"
    except OSError as e:
        ok, stdout = False, str(e)
    figures = sorted(str(f) for f in out_dir.iterdir() if f.suffix.lower() in {".png", ".jpg", ".svg", ".pdf"})
    last = mem.db.execute("SELECT stdout FROM analysis_runs WHERE ok=1 ORDER BY id DESC LIMIT 1").fetchone()
    summary = ""
    if ok and explain:
        if last:
            try:
                summary = complete(CHANGED.format(before=last[0][-5000:], after=stdout[-5000:]), cfg).strip()
            except Exception as e:  # noqa: BLE001 - the run itself succeeded
                summary = f"(couldn't compare: {e})"
        else:
            summary = "First run: nothing to compare with yet."
    with mem.db:
        rid = mem.db.execute("INSERT INTO analysis_runs(ts_ms, ok, stdout, figures, summary) VALUES (?,?,?,?,?)",
                             (now(), int(ok), stdout, json.dumps(figures), summary)).lastrowid
    return {"id": rid, "ok": ok, "stdout": stdout, "figures": figures, "summary": summary}


def set_analysis_cmd(cmd):
    path = HOME / "config.json"
    data = json.loads(path.read_text()) if path.exists() else {}
    data.setdefault("ddp", {})["analysis_cmd"] = cmd.strip()
    if path.exists():
        shutil.copyfile(path, path.with_name(f"config.json.bak-{datetime.now():%Y-%m-%d-%H%M}"))
    path.write_text(json.dumps(data, indent=2))


# ------------------------------------------------------------------ thesis
def outline(mem):
    return life.kv_get(mem, "thesis_outline", OUTLINE)


def set_outline(mem, titles):
    life.kv_set(mem, "thesis_outline", [t.strip() for t in titles if t.strip()])


CHAPTER = """Assemble a first draft of chapter {n}, "{title}", of a mechanical engineering dual degree project
(DDP) report, from the owner's own material below. Use only these facts and numbers; where something
needed is missing, write [TODO: what is needed] instead of inventing it. Cite papers only from the PAPERS
list, as [@key]. Refer to figures by file name when relevant. Plain academic English, in Markdown, with
sections (##). Around {words} words.

OTHER CHAPTERS: {outline}

LAB LOG:
{lab}

PAPERS (key: citation — abstract and your notes):
{papers}

FROM YOUR LIBRARY AND NOTES:
{notes}

FIGURES FROM YOUR LATEST ANALYSIS: {figures}

Reply with JSON only: {{"markdown": "the chapter", "cited": ["keys you cited"], "todo": ["what's missing"]}}"""


def draft_chapter(mem, n, cfg=None, words=1200, emb=None):
    import brain
    import library
    import papers as P
    ensure(mem)
    cfg = cfg or config()
    titles = outline(mem)
    if not 1 <= n <= len(titles):
        raise ValueError(f"chapter is 1 to {len(titles)}; /thesis shows the outline")
    title = titles[n - 1]
    lab = "\n".join(f"- {stamp(e['ts_ms'], cfg)[:10]} {e.get('experiment') or ''}: {e['text'][:400]}"
                    + (f" | params {json.dumps(e['parameters'], ensure_ascii=False)}" if e.get("parameters") else "")
                    + (f" | results {e['results']}" if e.get("results") else "")
                    for e in reversed(lab_log(mem, limit=80)))
    plist = P.papers(P.ensure(mem), limit=60)
    ptext = "\n".join(f"- {p['key']}: {P.ieee(p)} — {(p.get('abstract') or '')[:500]} {('Notes: ' + p['notes'][:400]) if p.get('notes') else ''}"
                      for p in plist)
    hits = library.search(library.ensure(mem), f"{title} DDP", emb, limit=8)
    refl = brain.search_reflections(brain.ensure(mem), f"DDP {title}", limit=5)
    notes = "\n".join([f"- [{h.get('title', '')} p.{h.get('page', '')}] {h.get('text', '')[:500]}" for h in hits] +
                      [f"- {r['text']}" for r in refl])
    fig_row = mem.db.execute("SELECT figures FROM analysis_runs WHERE ok=1 ORDER BY id DESC LIMIT 1").fetchone()
    figures = ", ".join(Path(f).name for f in json.loads(fig_row[0])) if fig_row else "none yet"
    reply = parse_json(complete(CHAPTER.format(n=n, title=title, words=words, outline="; ".join(titles),
                                               lab=lab[:14000] or "none yet", papers=ptext[:14000] or "none yet",
                                               notes=notes[:8000] or "none", figures=figures), cfg))
    keys = {p["key"] for p in plist}
    cited = sorted({k for k in re.findall(r"\[@([\w:-]+)\]", reply.get("markdown", "")) if k in keys})
    head = (f"<!-- Draft assembled by Jarvis from your notes on {datetime.now(tz(cfg)):%d %b %Y}. Rewrite it in "
            f"your own words, check every number, and follow your department's rules on AI assistance. -->\n\n")
    body = re.sub(r"^\s*#\s[^\n]*\n", "", reply.get("markdown", "").strip() + "\n", count=1)  # its own title
    md = head + f"# {n}. {title}\n\n" + body.strip() + "\n"
    if reply.get("todo"):
        md += "\n<!-- Missing: " + "; ".join(map(str, reply["todo"]))[:2000] + " -->\n"
    path = folder("thesis") / f"{n:02d}-{re.sub(r'[^a-z0-9]+', '-', title.lower()).strip('-')}.md"
    path.write_text(md, encoding="utf-8")
    all_cited = set(cited)
    for r in mem.db.execute("SELECT cites FROM chapters WHERE n != ?", (n,)):
        all_cited |= set(json.loads(r[0] or "[]"))
    (folder("thesis") / "references.bib").write_text(P.bib_file(mem, all_cited), encoding="utf-8")
    with mem.db:
        mem.db.execute("INSERT OR REPLACE INTO chapters VALUES (?,?,?,?,?)", (n, title, str(path), now(), json.dumps(cited)))
    return {"n": n, "title": title, "path": str(path), "cited": cited, "todo": reply.get("todo") or [],
            "words": len(md.split())}


def chapters(mem):
    ensure(mem)
    done = {r["n"]: dict(r) for r in mem.db.execute("SELECT * FROM chapters")}
    return [{"n": i, "title": t, **({"path": done[i]["path"], "updated_ms": done[i]["updated_ms"]} if i in done else {})}
            for i, t in enumerate(outline(mem), 1)]
