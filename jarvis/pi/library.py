"""Your library: PDFs, notes, slides, scans and links, searchable and answered with page references.

Files come from the app's Share button, Telegram (send a document), or the server's /library route.
PDFs are read page by page (pypdf); images and scans are read with Tesseract if it is installed; links
are fetched and their main text kept (trafilatura). Pieces of about 900 characters are searched by
words (FTS5) and by meaning (the same vectors as conversations). A short summary and tags are added
by the model later (library.py summarise), so adding a file is instant.
"""
import json
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path

from common import HOME

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents(id INTEGER PRIMARY KEY, kind TEXT, title TEXT, source TEXT, path TEXT,
  added_ms INTEGER, summary TEXT, tags TEXT DEFAULT '[]', pages INTEGER, collection TEXT);
CREATE TABLE IF NOT EXISTS library_chunks(id INTEGER PRIMARY KEY, doc_id INTEGER, page INTEGER, text TEXT);
CREATE INDEX IF NOT EXISTS chunk_doc ON library_chunks(doc_id);
CREATE VIRTUAL TABLE IF NOT EXISTS library_fts USING fts5(text, content='library_chunks', content_rowid='id',
  tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS chunk_ai AFTER INSERT ON library_chunks BEGIN
  INSERT INTO library_fts(rowid, text) VALUES (new.id, new.text); END;
CREATE TRIGGER IF NOT EXISTS chunk_ad AFTER DELETE ON library_chunks BEGIN
  INSERT INTO library_fts(library_fts, rowid, text) VALUES ('delete', old.id, old.text); END;
"""
CHUNK = 900
TEXT_EXT = {".txt", ".md", ".csv", ".json", ".py", ".tex", ".html", ".htm"}
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".tif", ".tiff"}


def ensure(mem):
    if not getattr(mem, "_library", False):
        mem.db.executescript(SCHEMA)
        mem._library = True
    return mem


def now():
    return int(time.time() * 1000)


def pieces(text, size=CHUNK):
    """Split text into pieces of about `size` characters at paragraph or sentence boundaries."""
    text = re.sub(r"[ \t]+", " ", text or "").strip()
    out, cur = [], ""
    for para in re.split(r"\n\s*\n|(?<=[.!?])\s+", text):
        if len(cur) + len(para) + 1 > size and cur:
            out.append(cur.strip())
            cur = ""
        cur += para + " "
        while len(cur) > size * 1.5:
            out.append(cur[:size].strip())
            cur = cur[size:]
    if cur.strip():
        out.append(cur.strip())
    return out


def extract(path):
    """[(page, text)] from a file."""
    path = Path(path)
    ext = path.suffix.lower()
    if ext == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(str(path))
        pages = [(i + 1, p.extract_text() or "") for i, p in enumerate(reader.pages)]
        if sum(len(t.strip()) for _, t in pages) < 20 and shutil.which("tesseract") and shutil.which("pdftoppm"):
            return _ocr_pdf(path)  # a scanned PDF: no text layer
        return pages
    if ext in IMAGE_EXT:
        if not shutil.which("tesseract"):
            return [(1, "")]
        out = subprocess.run(["tesseract", str(path), "-", "-l", "eng+hin"], capture_output=True, text=True, timeout=300)
        if out.returncode != 0:  # Hindi data missing: English only
            out = subprocess.run(["tesseract", str(path), "-"], capture_output=True, text=True, timeout=300)
        return [(1, out.stdout)]
    if ext in TEXT_EXT or ext == "":
        text = path.read_text(errors="replace")
        if ext in (".html", ".htm"):
            text = _main_text(text) or text
        return [(1, text)]
    return [(1, "")]


def _ocr_pdf(path):
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["pdftoppm", "-r", "200", "-png", str(path), f"{tmp}/p"], check=True, timeout=900)
        pages = []
        for i, img in enumerate(sorted(Path(tmp).glob("p*.png"))):
            out = subprocess.run(["tesseract", str(img), "-"], capture_output=True, text=True, timeout=300)
            pages.append((i + 1, out.stdout))
        return pages


def _main_text(html):
    try:
        import trafilatura
        return trafilatura.extract(html, include_tables=True) or ""
    except ImportError:
        return re.sub(r"<[^>]+>", " ", html)


def _store(mem, kind, title, source, path, pages, collection=None):
    ensure(mem)
    with mem.db:
        doc = mem.db.execute("INSERT INTO documents(kind, title, source, path, added_ms, pages, collection) "
                             "VALUES (?,?,?,?,?,?,?)",
                             (kind, title[:200], source[:500], str(path) if path else None, now(), len(pages),
                              collection)).lastrowid
        for page, text in pages:
            for piece in pieces(text):
                mem.db.execute("INSERT INTO library_chunks(doc_id, page, text) VALUES (?,?,?)", (doc, page, piece))
    return doc


def add_file(mem, src_path, name=None, collection=None):
    """Copy a file into ~/jarvis/library and index it. Returns the document id."""
    src_path = Path(src_path)
    name = re.sub(r"[^\w.\- ]+", "_", name or src_path.name).strip() or "document"
    folder = HOME / "library"
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / f"{int(time.time())}_{name}"
    shutil.copy(src_path, dest)
    pages = extract(dest)
    kind = "pdf" if dest.suffix.lower() == ".pdf" else ("image" if dest.suffix.lower() in IMAGE_EXT else "text")
    return _store(mem, kind, Path(name).stem.replace("_", " "), name, dest, pages, collection)


def add_text(mem, title, text, source="note", collection=None):
    return _store(mem, "text", title, source, None, [(1, text)], collection)


def add_link(mem, url, collection=None, fetch=None):
    """Fetch a web page and keep its main text. `fetch` can be replaced in tests."""
    if not re.match(r"https?://", url):
        raise ValueError("not a web link")
    if fetch is None:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Jarvis library)"})
        with urllib.request.urlopen(req, timeout=30) as r:
            html = r.read(5_000_000).decode("utf-8", "replace")
    else:
        html = fetch(url)
    title_m = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    title = re.sub(r"\s+", " ", title_m.group(1)).strip() if title_m else url
    return _store(mem, "link", title, url, None, [(1, _main_text(html))], collection)


def documents(mem, since_ms=None, until_ms=None, limit=200):
    ensure(mem)
    where, args = [], []
    if since_ms is not None:
        where.append("added_ms >= ?")
        args.append(since_ms)
    if until_ms is not None:
        where.append("added_ms < ?")
        args.append(until_ms)
    sql = "SELECT * FROM documents" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY added_ms DESC LIMIT ?"
    return [dict(r) for r in mem.db.execute(sql, [*args, limit])]


def search(mem, query, emb=None, limit=8):
    """Best pieces of your documents for a question: words and meaning, fused."""
    import brain
    from memory import fts_query
    ensure(mem)
    ranks, rows = {}, {}
    match = fts_query(query)
    if match:
        for i, r in enumerate(mem.db.execute(
                "SELECT c.* FROM library_fts JOIN library_chunks c ON c.id = library_fts.rowid "
                "WHERE library_fts MATCH ? ORDER BY bm25(library_fts) LIMIT 30", (match,))):
            ranks[r["id"]] = ranks.get(r["id"], 0) + 1 / (60 + i)
            rows[r["id"]] = dict(r)
    for i, (cid, _) in enumerate(brain.nearest(brain.ensure(mem), emb, "library", query, k=30)):
        r = mem.db.execute("SELECT * FROM library_chunks WHERE id=?", (cid,)).fetchone()
        if r:
            ranks[cid] = ranks.get(cid, 0) + 1 / (60 + i)
            rows[cid] = dict(r)
    out = []
    for cid in sorted(ranks, key=ranks.get, reverse=True)[:limit]:
        r = rows[cid]
        doc = mem.db.execute("SELECT title, kind, source FROM documents WHERE id=?", (r["doc_id"],)).fetchone()
        out.append({**r, "title": doc["title"] if doc else "?", "kind": doc["kind"] if doc else "?",
                    "source": doc["source"] if doc else ""})
    return out


def summarise(mem, limit=10):
    """Add a short summary and tags to new documents (uses the model)."""
    from llm import LLMError, complete, parse_json
    ensure(mem)
    done = 0
    for d in mem.db.execute("SELECT * FROM documents WHERE summary IS NULL LIMIT ?", (limit,)).fetchall():
        text = " ".join(r["text"] for r in mem.db.execute(
            "SELECT text FROM library_chunks WHERE doc_id=? ORDER BY id LIMIT 8", (d["id"],)))[:6000]
        if not text.strip():
            with mem.db:
                mem.db.execute("UPDATE documents SET summary='' WHERE id=?", (d["id"],))
            continue
        try:
            reply = parse_json(complete(
                "Summarise this document from the owner's library in 2 sentences and give up to 5 short topic tags. "
                f"Reply with JSON only: {{\"summary\": \"...\", \"tags\": [\"...\"]}}\n\nTITLE: {d['title']}\n\n{text}"))
        except (LLMError, ValueError):
            break
        with mem.db:
            mem.db.execute("UPDATE documents SET summary=?, tags=? WHERE id=?",
                           (str(reply.get("summary", ""))[:600], json.dumps(reply.get("tags") or [])[:300], d["id"]))
        done += 1
    return done


if __name__ == "__main__":
    import sys
    from memory import Memory
    mem = Memory(HOME / "memory.db")
    if sys.argv[1:2] == ["summarise"]:
        print(summarise(mem), "summarised")
    elif len(sys.argv) >= 3 and sys.argv[1] == "add":
        for f in sys.argv[2:]:
            print(add_link(mem, f) if f.startswith("http") else add_file(mem, f), f)
    else:
        print(__doc__)
