"""Photos from the memory glasses (and anything else that posts to /photo), on your timeline.

Each photo is kept as a JPEG under ~/jarvis/photos/DAY/, with its text read locally by Tesseract if it is
installed. A one-line description by Claude is OFF unless you turn it on ("photos": {"describe": true} in
config.json): photos of the people around you would go to Anthropic. Photos are kept for keep_days (7), except
those taken within a bookmarked moment.
"""
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from pathlib import Path

from common import HOME, config, local

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos(id INTEGER PRIMARY KEY, ts_ms INTEGER, path TEXT, source TEXT, text TEXT DEFAULT '',
  caption TEXT DEFAULT '', size INTEGER);
CREATE INDEX IF NOT EXISTS photos_ts ON photos(ts_ms);
CREATE VIRTUAL TABLE IF NOT EXISTS photos_fts USING fts5(text, caption, content='photos', content_rowid='id');
CREATE TRIGGER IF NOT EXISTS photos_ai AFTER INSERT ON photos BEGIN
  INSERT INTO photos_fts(rowid, text, caption) VALUES (new.id, new.text, new.caption); END;
CREATE TRIGGER IF NOT EXISTS photos_au AFTER UPDATE ON photos BEGIN
  INSERT INTO photos_fts(photos_fts, rowid, text, caption) VALUES ('delete', old.id, old.text, old.caption);
  INSERT INTO photos_fts(rowid, text, caption) VALUES (new.id, new.text, new.caption); END;
CREATE TRIGGER IF NOT EXISTS photos_ad AFTER DELETE ON photos BEGIN
  INSERT INTO photos_fts(photos_fts, rowid, text, caption) VALUES ('delete', old.id, old.text, old.caption); END;
"""
DEFAULTS = {"describe": False, "keep_days": 7}
DESCRIBE = ("Look at the image file {name} with the Read tool. In one sentence, say what is in it that someone might "
            "later want to find: objects and where they are, any readable text, the kind of place. Don't guess who "
            "people are. Reply with the sentence only.")


def ensure(mem):
    if not getattr(mem, "_photos", False):
        mem.db.executescript(SCHEMA)
        mem._photos = True
    return mem


def settings(cfg=None):
    return {**DEFAULTS, **((cfg or config()).get("photos") or {})}


def read_text(path):
    if not shutil.which("tesseract"):
        return ""
    out = subprocess.run(["tesseract", str(path), "-", "-l", "eng+hin"], capture_output=True, text=True, timeout=120)
    if out.returncode != 0:
        out = subprocess.run(["tesseract", str(path), "-"], capture_output=True, text=True, timeout=120)
    return re.sub(r"\s+", " ", out.stdout or "").strip()[:2000]


def add(mem, data, taken_ms=None, source="glasses", cfg=None, home=HOME, ocr=read_text):
    if not data.startswith(b"\xff\xd8"):
        raise ValueError("not a JPEG")
    ensure(mem)
    taken_ms = int(taken_ms or time.time() * 1000)
    day = local(taken_ms, cfg or config()).strftime("%Y-%m-%d")
    folder = Path(home) / "photos" / day
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{taken_ms}.jpg"
    path.write_bytes(data)
    text = ocr(path) if ocr else ""
    with mem.db:
        return mem.db.execute("INSERT INTO photos(ts_ms, path, source, text, size) VALUES (?,?,?,?,?)",
                              (taken_ms, str(path), source, text, len(data))).lastrowid


def get(mem, pid):
    row = ensure(mem).db.execute("SELECT * FROM photos WHERE id=?", (pid,)).fetchone()
    return dict(row) if row else None


def between(mem, lo, hi):
    return [dict(r) for r in ensure(mem).db.execute("SELECT * FROM photos WHERE ts_ms >= ? AND ts_ms < ? ORDER BY ts_ms",
                                                    (lo, hi))]


def search(mem, query, limit=5):
    from memory import fts_query
    ensure(mem)
    match = fts_query(query)
    if not match:
        return []
    return [dict(r) for r in mem.db.execute(
        "SELECT p.* FROM photos_fts JOIN photos p ON p.id = photos_fts.rowid WHERE photos_fts MATCH ? "
        "ORDER BY bm25(photos_fts), p.ts_ms DESC LIMIT ?", (match, limit))]


def describe_pending(mem, cfg=None, run=None, limit=20):
    """Only if you turned it on: a one-line description of each new photo, by Claude Code reading that one file."""
    cfg = cfg or config()
    if not settings(cfg)["describe"]:
        return 0
    import research
    run = run or research.claude_agent
    done = 0
    for p in [dict(r) for r in ensure(mem).db.execute("SELECT * FROM photos WHERE caption='' ORDER BY id DESC LIMIT ?",
                                                       (limit,))]:
        with tempfile.TemporaryDirectory(prefix="jarvis-photo-") as work:   # only this photo is in reach
            shutil.copyfile(p["path"], Path(work) / "photo.jpg")
            try:
                caption = run(DESCRIBE.format(name="photo.jpg"), "Read", work, model="haiku", timeout=120,
                              extra=("--max-turns", "3"), allow="Read(*)")
            except Exception:  # noqa: BLE001 - try again next round
                continue
        with mem.db:
            mem.db.execute("UPDATE photos SET caption=? WHERE id=?", (caption.strip()[:400], p["id"]))
        done += 1
    return done


def cleanup(mem, cfg=None, now_ms=None):
    """Photos older than keep_days go, unless taken within a bookmarked (starred) moment."""
    ensure(mem)
    keep_ms = int(settings(cfg)["keep_days"]) * 86_400_000
    cutoff = (now_ms or int(time.time() * 1000)) - keep_ms
    starred = []
    try:
        starred = [(r[0], r[1]) for r in mem.db.execute("SELECT start_ms, end_ms FROM bookmarks")]
    except Exception:  # noqa: BLE001 - no bookmarks yet
        pass
    gone = 0
    for p in [dict(r) for r in mem.db.execute("SELECT id, ts_ms, path FROM photos WHERE ts_ms < ?", (cutoff,))]:
        if any(s - 60_000 <= p["ts_ms"] <= e + 60_000 for s, e in starred):
            continue
        Path(p["path"]).unlink(missing_ok=True)
        with mem.db:
            mem.db.execute("DELETE FROM photos WHERE id=?", (p["id"],))
        gone += 1
    return gone
