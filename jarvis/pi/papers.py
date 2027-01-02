"""Paper library for the DDP: add a paper by DOI, arXiv id or link (or send its PDF), keep a reading
list with notes, cite it in BibTeX, IEEE or APA, and watch arXiv and OpenAlex each night for new papers
on your topics. PDFs go into the library (library.py), so answers cite their pages.

Metadata comes from Crossref (DOIs), arXiv and OpenAlex: free, no keys, nothing about you is sent
except the paper id or the topic words.
"""
import json
import re
import time
import unicodedata
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS papers(id INTEGER PRIMARY KEY, key TEXT UNIQUE, doi TEXT, arxiv TEXT, title TEXT,
  authors TEXT, year INTEGER, venue TEXT, volume TEXT, issue TEXT, pages TEXT, publisher TEXT, kind TEXT,
  url TEXT, abstract TEXT, doc_id INTEGER, status TEXT DEFAULT 'to read', notes TEXT DEFAULT '',
  added_ms INTEGER, source TEXT DEFAULT 'you');
CREATE INDEX IF NOT EXISTS papers_doi ON papers(doi);
CREATE INDEX IF NOT EXISTS papers_arxiv ON papers(arxiv);
CREATE TABLE IF NOT EXISTS paper_topics(topic TEXT PRIMARY KEY, added_ms INTEGER);
CREATE TABLE IF NOT EXISTS paper_seen(id INTEGER PRIMARY KEY, ext TEXT UNIQUE, topic TEXT, title TEXT, url TEXT,
  ident TEXT, year INTEGER, ts_ms INTEGER, norm TEXT);
CREATE INDEX IF NOT EXISTS paper_seen_norm ON paper_seen(norm);
"""
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>]+)", re.I)
ARXIV_RE = re.compile(r"(?:arxiv[:/ ]|arxiv\.org/(?:abs|pdf)/)?\b(\d{4}\.\d{4,5})(?:v\d+)?\b", re.I)
STATUSES = ("to read", "reading", "read")
UA = "jarvis-paper-library/1.0 (personal use)"
ATOM = {"a": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
STOP = {"a", "an", "the", "on", "of", "for", "in", "and", "to", "with", "towards", "toward", "via", "is", "are"}


def ensure(mem):
    if not getattr(mem, "_papers", False):
        mem.db.executescript(SCHEMA)
        mem._papers = True
    return mem


def now():
    return int(time.time() * 1000)


def http_get(url, timeout=30, binary=False):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = r.read(40_000_000)
    return data if binary else data.decode("utf-8", "replace")


# ------------------------------------------------------------------ identifying and fetching
def identify(text):
    """('doi', '10.x/y') or ('arxiv', '1706.03762') or (None, None)."""
    text = (text or "").strip()
    m = DOI_RE.search(urllib.parse.unquote(text))
    if m:
        return "doi", m.group(1).rstrip(".,;)]").lower()
    m = ARXIV_RE.search(text)
    if m and ("arxiv" in text.lower() or re.fullmatch(r"\s*\d{4}\.\d{4,5}(v\d+)?\s*", text)):
        return "arxiv", m.group(1)
    return None, None


def _names(authors):
    return [{"family": a.get("family") or a.get("name", ""), "given": a.get("given", "")} for a in authors]


def from_crossref(doi, get=None):
    get = get or http_get
    m = json.loads(get(f"https://api.crossref.org/works/{urllib.parse.quote(doi)}"))["message"]
    issued = (m.get("issued") or m.get("published") or {}).get("date-parts") or [[None]]
    abstract = re.sub(r"<[^>]+>", " ", m.get("abstract") or "")
    return {"doi": doi.lower(), "title": " ".join((m.get("title") or [""])[0].split()),
            "authors": _names(m.get("author") or []), "year": issued[0][0],
            "venue": (m.get("container-title") or [""])[0], "volume": m.get("volume", ""), "issue": m.get("issue", ""),
            "pages": m.get("page", ""), "publisher": m.get("publisher", ""), "kind": m.get("type", "article"),
            "url": f"https://doi.org/{doi}", "abstract": " ".join(abstract.split())[:4000]}


def _arxiv_entries(xml_text):
    out = []
    for e in ET.fromstring(xml_text).findall("a:entry", ATOM):
        ident = e.findtext("a:id", "", ATOM)
        m = re.search(r"(\d{4}\.\d{4,5})", ident)
        if not m:
            continue
        authors = []
        for a in e.findall("a:author", ATOM):
            parts = " ".join(a.findtext("a:name", "", ATOM).split()).rsplit(" ", 1)
            authors.append({"family": parts[-1], "given": parts[0] if len(parts) > 1 else ""})
        doi = e.findtext("arxiv:doi", "", ATOM)
        out.append({"arxiv": m.group(1), "doi": doi.lower() or None,
                    "title": " ".join(e.findtext("a:title", "", ATOM).split()), "authors": authors,
                    "year": int(e.findtext("a:published", "0000", ATOM)[:4]), "venue": "arXiv",
                    "kind": "preprint", "url": f"https://arxiv.org/abs/{m.group(1)}",
                    "pdf": f"https://arxiv.org/pdf/{m.group(1)}",
                    "abstract": " ".join(e.findtext("a:summary", "", ATOM).split())[:4000]})
    return out


def from_arxiv(arxiv_id, get=None):
    get = get or http_get
    entries = _arxiv_entries(get(f"https://export.arxiv.org/api/query?id_list={arxiv_id}"))
    if not entries:
        raise ValueError(f"arXiv has no paper {arxiv_id}")
    return entries[0]


def cite_key(meta, taken=()):
    first = (meta.get("authors") or [{"family": "anon"}])[0]["family"] or "anon"
    first = unicodedata.normalize("NFKD", first).encode("ascii", "ignore").decode().lower()
    first = re.sub(r"[^a-z]", "", first) or "anon"
    word = next((w for w in re.findall(r"[a-z]+", (meta.get("title") or "").lower()) if w not in STOP), "paper")
    base = f"{first}{meta.get('year') or 'nd'}{word}"
    key, n = base, 0
    while key in taken:
        n += 1
        key = base + "abcdefghijklmnopqrstuvwxyz"[n - 1]
    return key


def find(mem, doi=None, arxiv=None):
    ensure(mem)
    if doi:
        row = mem.db.execute("SELECT * FROM papers WHERE doi=?", (doi.lower(),)).fetchone()
        if row:
            return dict(row)
    if arxiv:
        row = mem.db.execute("SELECT * FROM papers WHERE arxiv=?", (arxiv,)).fetchone()
        if row:
            return dict(row)
    return None


def store(mem, meta, source="you"):
    ensure(mem)
    existing = find(mem, meta.get("doi"), meta.get("arxiv"))
    if existing:
        return existing["id"], False
    taken = {r[0] for r in mem.db.execute("SELECT key FROM papers")}
    with mem.db:
        pid = mem.db.execute(
            "INSERT INTO papers(key, doi, arxiv, title, authors, year, venue, volume, issue, pages, publisher, kind, "
            "url, abstract, added_ms, source) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (cite_key(meta, taken), meta.get("doi"), meta.get("arxiv"), meta.get("title"),
             json.dumps(meta.get("authors") or [], ensure_ascii=False), meta.get("year"), meta.get("venue"),
             meta.get("volume"), meta.get("issue"), meta.get("pages"), meta.get("publisher"), meta.get("kind"),
             meta.get("url"), meta.get("abstract"), now(), source)).lastrowid
    return pid, True


def add(mem, text, get=None, fetch_pdf=True):
    """Add a paper from a DOI, arXiv id or link. Returns (paper, new). arXiv PDFs go into the library."""
    get = get or http_get
    kind, ident = identify(text)
    if not kind:
        raise ValueError("I need a DOI (10.xxxx/...), an arXiv id (2401.01234) or a link containing one.")
    if find(mem, ident if kind == "doi" else None, ident if kind == "arxiv" else None):
        return get_paper(mem, find(mem, ident if kind == "doi" else None, ident if kind == "arxiv" else None)["id"]), False
    meta = from_crossref(ident, get) if kind == "doi" else from_arxiv(ident, get)
    pid, new = store(mem, meta)
    if new and fetch_pdf and meta.get("pdf"):
        try:
            attach_pdf_bytes(mem, pid, get(meta["pdf"], timeout=90, binary=True), f"{meta['arxiv']}.pdf")
        except Exception:  # noqa: BLE001 - the metadata is saved either way; the PDF can be sent later
            pass
    return get_paper(mem, pid), new


def attach_pdf_bytes(mem, pid, data, name):
    import tempfile
    from pathlib import Path
    import library
    if not data.startswith(b"%PDF"):
        raise ValueError("not a PDF")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / re.sub(r"[^\w.\-]+", "_", name)
        path.write_bytes(data)
        did = library.add_file(library.ensure(mem), path, path.name, collection="papers")
    p = get_paper(mem, pid)
    with mem.db:
        mem.db.execute("UPDATE documents SET title=? WHERE id=?", (p["title"], did))
        mem.db.execute("UPDATE papers SET doc_id=? WHERE id=?", (did, pid))
    return did


def add_pdf(mem, path, name=None, get=None):
    """A PDF you send: stored in the library; its DOI (or arXiv id) on the first pages fills in the
    details. Returns (paper or None, doc_id)."""
    get = get or http_get
    import library
    library.ensure(mem)
    did = library.add_file(mem, path, name, collection="papers")
    first = " ".join(r[0] for r in mem.db.execute(
        "SELECT text FROM library_chunks WHERE doc_id=? ORDER BY page, id LIMIT 4", (did,)))
    kind, ident = identify(first)
    if not kind:
        m = re.search(r"arXiv:(\d{4}\.\d{4,5})", first)
        kind, ident = ("arxiv", m.group(1)) if m else (None, None)
    if not kind:
        return None, did
    try:
        meta = from_crossref(ident, get) if kind == "doi" else from_arxiv(ident, get)
    except Exception:  # noqa: BLE001 - offline or unknown id: keep the PDF, no details
        return None, did
    pid, _ = store(mem, meta)
    with mem.db:
        mem.db.execute("UPDATE papers SET doc_id=COALESCE(doc_id, ?) WHERE id=?", (did, pid))
        mem.db.execute("UPDATE documents SET title=? WHERE id=?", (meta["title"], did))
    return get_paper(mem, pid), did


# ------------------------------------------------------------------ reading list
def get_paper(mem, pid):
    ensure(mem)
    row = mem.db.execute("SELECT * FROM papers WHERE id=? OR key=?", (pid, str(pid))).fetchone()
    if not row:
        return None
    p = dict(row)
    p["authors"] = json.loads(p["authors"] or "[]")
    return p


def papers(mem, query="", status=None, limit=50):
    ensure(mem)
    sql, args = "SELECT id FROM papers WHERE 1=1", []
    if status:
        sql += " AND status=?"
        args.append(status)
    if query:
        sql += " AND (title LIKE ? OR authors LIKE ? OR abstract LIKE ? OR notes LIKE ? OR key LIKE ?)"
        args += [f"%{query}%"] * 5
    sql += " ORDER BY CASE status WHEN 'reading' THEN 0 WHEN 'to read' THEN 1 ELSE 2 END, id DESC LIMIT ?"
    return [get_paper(mem, r[0]) for r in mem.db.execute(sql, [*args, limit])]


def set_status(mem, pid, status):
    if status not in STATUSES:
        raise ValueError(f"status is one of: {', '.join(STATUSES)}")
    with ensure(mem).db:
        return mem.db.execute("UPDATE papers SET status=? WHERE id=? OR key=?", (status, pid, str(pid))).rowcount


def add_note(mem, pid, text):
    p = get_paper(mem, pid)
    if not p:
        return 0
    notes = (p["notes"] + "\n" if p["notes"] else "") + text.strip()
    with mem.db:
        return mem.db.execute("UPDATE papers SET notes=? WHERE id=?", (notes[-8000:], p["id"])).rowcount


# ------------------------------------------------------------------ citing
def _initials(given):
    return " ".join(f"{g[0]}." for g in re.split(r"[\s\-]+", given or "") if g)


def _bib_escape(s):
    return str(s or "").replace("&", r"\&").replace("%", r"\%").replace("_", r"\_").replace("#", r"\#")


def bibtex(p):
    kind = {"journal-article": "article", "proceedings-article": "inproceedings", "book-chapter": "incollection",
            "book": "book", "preprint": "misc", "posted-content": "misc"}.get(p.get("kind"), "article")
    fields = {"title": "{" + _bib_escape(p["title"]) + "}",
              "author": " and ".join(f"{a['family']}, {a['given']}".strip(", ") for a in p["authors"]),
              "year": p.get("year")}
    venue_field = {"article": "journal", "inproceedings": "booktitle", "incollection": "booktitle"}.get(kind)
    if venue_field and p.get("venue"):
        fields[venue_field] = _bib_escape(p["venue"])
    for k in ("volume", "pages", "publisher"):
        if p.get(k) and not (kind == "misc" and k == "publisher"):
            fields[k] = _bib_escape(p[k]).replace("-", "--") if k == "pages" else _bib_escape(p[k])
    if p.get("issue"):
        fields["number"] = p["issue"]
    if p.get("doi"):
        fields["doi"] = p["doi"]
    if p.get("arxiv"):
        fields.update({"eprint": p["arxiv"], "archivePrefix": "arXiv"})
    if p.get("url"):
        fields["url"] = p["url"]
    body = ",\n".join(f"  {k} = {{{v}}}" if not str(v).startswith("{") else f"  {k} = {v}"
                      for k, v in fields.items() if v not in (None, ""))
    return f"@{kind}{{{p['key']},\n{body}\n}}"


def ieee(p):
    names = [f"{_initials(a['given'])} {a['family']}".strip() for a in p["authors"]]
    who = names[0] if len(names) == 1 else " and ".join(names) if len(names) == 2 else \
        (", ".join(names[:-1]) + ", and " + names[-1]) if len(names) <= 6 else names[0] + " et al."
    parts = [f"{who}, \u201c{p['title']},\u201d"]
    if p.get("arxiv") and not p.get("volume"):
        parts.append(f"arXiv:{p['arxiv']}, {p.get('year')}.")
        return " ".join(parts)
    venue = p.get("venue") or ""   # plain text: Telegram and the dashboard show it as is
    bits = [b for b in (venue, f"vol. {p['volume']}" if p.get("volume") else "",
                        f"no. {p['issue']}" if p.get("issue") else "",
                        f"pp. {p['pages'].replace('-', chr(8211))}" if p.get("pages") else "", str(p.get("year") or ""))
            if b]
    out = " ".join(parts + [", ".join(bits) + "."])
    return out + (f" doi: {p['doi']}." if p.get("doi") else "")


def apa(p):
    names = [f"{a['family']}, {_initials(a['given'])}".strip(", ") for a in p["authors"]]
    who = names[0] if len(names) == 1 else (", ".join(names[:-1]) + ", & " + names[-1]) if len(names) <= 20 \
        else ", ".join(names[:19]) + ", ... " + names[-1]
    out = f"{who} ({p.get('year') or 'n.d.'}). {p['title']}."
    if p.get("venue") and p.get("venue") != "arXiv":
        out += f" {p['venue']}"
        if p.get("volume"):
            out += f", {p['volume']}" + (f"({p['issue']})" if p.get("issue") else "")
        if p.get("pages"):
            out += f", {p['pages'].replace('-', chr(8211))}"
        out += "."
    elif p.get("arxiv"):
        out += f" arXiv. https://arxiv.org/abs/{p['arxiv']}"
        return out
    return out + (f" https://doi.org/{p['doi']}" if p.get("doi") else "")


STYLES = {"bibtex": bibtex, "ieee": ieee, "apa": apa}


def cite(mem, pids, style="ieee"):
    fmt = STYLES.get(style.lower())
    if not fmt:
        raise ValueError("style is one of: bibtex, ieee, apa")
    return [fmt(p) for p in (get_paper(mem, i) for i in pids) if p]


def bib_file(mem, keys=None):
    ensure(mem)
    rows = papers(mem, limit=10_000)
    if keys is not None:
        rows = [p for p in rows if p["key"] in set(keys)]
    return "\n\n".join(bibtex(p) for p in sorted(rows, key=lambda p: p["key"])) + "\n"


# ------------------------------------------------------------------ nightly watch
def add_topic(mem, topic):
    with ensure(mem).db:
        mem.db.execute("INSERT OR IGNORE INTO paper_topics VALUES (?, ?)", (topic.strip()[:200], now()))


def remove_topic(mem, topic):
    with ensure(mem).db:
        return mem.db.execute("DELETE FROM paper_topics WHERE lower(topic)=lower(?)", (topic.strip(),)).rowcount


def topics(mem):
    return [r[0] for r in ensure(mem).db.execute("SELECT topic FROM paper_topics ORDER BY added_ms")]


def _openalex(topic, since, get):
    q = urllib.parse.urlencode({"search": topic, "filter": f"from_publication_date:{since}",
                                "sort": "relevance_score:desc", "per-page": 10})
    out = []
    for w in json.loads(get(f"https://api.openalex.org/works?{q}")).get("results", []):
        doi = (w.get("doi") or "").replace("https://doi.org/", "").lower() or None
        out.append({"ext": "oa:" + (w.get("id") or "").rsplit("/", 1)[-1], "title": w.get("display_name") or "",
                    "url": (w.get("primary_location") or {}).get("landing_page_url") or w.get("doi") or w.get("id"),
                    "ident": doi, "year": w.get("publication_year")})
    return out


def _arxiv_new(topic, get):
    words = " AND ".join(f"all:{urllib.parse.quote(w)}" for w in re.findall(r"\w+", topic)[:6])
    xml_text = get(f"https://export.arxiv.org/api/query?search_query={words}&sortBy=submittedDate"
                   f"&sortOrder=descending&max_results=10")
    return [{"ext": "arxiv:" + e["arxiv"], "title": e["title"], "url": e["url"], "ident": e["arxiv"],
             "year": e["year"]} for e in _arxiv_entries(xml_text)]


def watch(mem, get=None, days=14, per_topic=5):
    """New papers per topic since the last fortnight, skipping any seen before or already in the library.
    Returns {topic: [items with an 's' number to add them with /paper sN]}."""
    get = get or http_get
    ensure(mem)
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    have = {r[0] for r in mem.db.execute("SELECT doi FROM papers WHERE doi IS NOT NULL")} | \
           {r[0] for r in mem.db.execute("SELECT arxiv FROM papers WHERE arxiv IS NOT NULL")}
    found = {}
    for topic in topics(mem):
        items = []
        for source in (lambda: _arxiv_new(topic, get), lambda: _openalex(topic, since, get)):
            try:
                items += source()
            except Exception:  # noqa: BLE001 - one source down shouldn't stop the other
                continue
        new = []
        for it in items:
            t = re.sub(r"\W+", " ", it["title"].lower()).strip()
            if not t:
                continue
            seen = mem.db.execute("SELECT 1 FROM paper_seen WHERE ext=? OR norm=?", (it["ext"], t)).fetchone()
            with mem.db:   # everything met is remembered, so the same paper (from either source) comes once
                cur = mem.db.execute("INSERT OR IGNORE INTO paper_seen(ext, topic, title, url, ident, year, ts_ms, norm) "
                                     "VALUES (?,?,?,?,?,?,?,?)", (it["ext"], topic, it["title"], it["url"], it["ident"],
                                                                  it["year"], now(), t))
            if seen or (it["ident"] and it["ident"] in have) or len(new) >= per_topic:
                continue
            new.append({**it, "s": cur.lastrowid})
        if new:
            found[topic] = new
    return found


def seen_item(mem, sid):
    row = ensure(mem).db.execute("SELECT * FROM paper_seen WHERE id=?", (sid,)).fetchone()
    return dict(row) if row else None


def watch_cards(mem, found, day):
    import brain
    brain.ensure(mem)
    for topic, items in found.items():
        body = "\n".join(f"• {it['title'][:140]} ({it['year'] or ''}) — /paper s{it['s']}" for it in items)
        brain.add_card(mem, day, "papers", f"New papers: {topic}", body)
    return sum(len(v) for v in found.values())
