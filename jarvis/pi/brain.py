"""Brain 2: memory types, people/places/projects pages, search by meaning, and ranking.

Memory types (after MIRIX): core (who you are, standing preferences) · episodic (conversations and
notes, in memory.py) · semantic (facts, in memory.py, plus entity pages) · procedural (how-tos) ·
resources (the library, M4) · vault (IDs and account numbers: **never** put into a model prompt; only
the app and the dashboard on your tailnet can read it).

Search: full-text (FTS5) and meaning (multilingual-e5 vectors in sqlite-vec) fused with reciprocal
rank fusion, then nudged by importance, stars and recency (fading reorders, never deletes).
Entities link to the conversations and facts that mention them, so pages and "who else was
involved" come from the same links.
"""
import json
import math
import re
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS core(key TEXT PRIMARY KEY, value TEXT, updated_ms INTEGER, source TEXT);
CREATE TABLE IF NOT EXISTS procedures(id INTEGER PRIMARY KEY, title TEXT, steps TEXT, conversation_id INTEGER,
  created_ms INTEGER);
CREATE TABLE IF NOT EXISTS vault(id INTEGER PRIMARY KEY, label TEXT, value TEXT, note TEXT, created_ms INTEGER);
CREATE TABLE IF NOT EXISTS entities(id INTEGER PRIMARY KEY, kind TEXT, name TEXT, aliases TEXT DEFAULT '[]',
  summary TEXT, role TEXT, updated_ms INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS ent_name ON entities(kind, name COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS entity_links(entity_id INTEGER, conversation_id INTEGER, fact_id INTEGER, at_ms INTEGER);
CREATE INDEX IF NOT EXISTS el_entity ON entity_links(entity_id);
CREATE INDEX IF NOT EXISTS el_conv ON entity_links(conversation_id);
CREATE TABLE IF NOT EXISTS reflections(id INTEGER PRIMARY KEY, day TEXT, kind TEXT, text TEXT, created_ms INTEGER);
CREATE TABLE IF NOT EXISTS cards(id INTEGER PRIMARY KEY, day TEXT, kind TEXT, title TEXT, body TEXT, cites TEXT,
  created_ms INTEGER, sent_ms INTEGER, feedback INTEGER);
CREATE TABLE IF NOT EXISTS stars(segment_id INTEGER PRIMARY KEY, at_ms INTEGER);
CREATE TABLE IF NOT EXISTS bookmarks(id INTEGER PRIMARY KEY, start_ms INTEGER, end_ms INTEGER, created_ms INTEGER);
CREATE TABLE IF NOT EXISTS ideas(id INTEGER PRIMARY KEY, text TEXT, first_ms INTEGER, last_ms INTEGER,
  mentions INTEGER DEFAULT 1, conversations TEXT DEFAULT '[]', status TEXT DEFAULT 'open');
CREATE TABLE IF NOT EXISTS brag(id INTEGER PRIMARY KEY, day TEXT, text TEXT, source TEXT, created_ms INTEGER);
CREATE TABLE IF NOT EXISTS vec_done(kind TEXT, item_id INTEGER, PRIMARY KEY(kind, item_id));
"""
VEC_KINDS = ("segments", "facts", "reflections", "library")   # "library" = document pieces (M4)
ENTITY_KINDS = ("person", "place", "project", "org")


def ensure(mem):
    """Create the Brain-2 tables (idempotent) and load sqlite-vec if it is installed."""
    if getattr(mem, "_brain", False):
        return mem
    mem.db.executescript(SCHEMA)
    cols = {r[1] for r in mem.db.execute("PRAGMA table_info(conversations)")}
    with mem.db:
        if "importance" not in cols:
            mem.db.execute("ALTER TABLE conversations ADD COLUMN importance INTEGER")
        if "kind" not in cols:
            mem.db.execute("ALTER TABLE conversations ADD COLUMN kind TEXT")
    mem.vec = False
    try:
        import sqlite_vec
        mem.db.enable_load_extension(True)
        sqlite_vec.load(mem.db)
        mem.db.enable_load_extension(False)
        for kind in VEC_KINDS:
            mem.db.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS vec_{kind} USING vec0(embedding float[384])")
        mem.vec = True
        drop_stale(mem)
    except Exception:  # noqa: BLE001 - no sqlite-vec / no extension loading: words-only search
        pass
    mem._brain = True
    return mem


def now():
    return int(time.time() * 1000)


# ---------------------------------------------------------------------- vectors
def index(mem, emb, kind, items):
    """items: [(id, text)] -> stored as vectors of that kind."""
    ensure(mem)
    if not (mem.vec and emb and items):
        return 0
    vecs = emb.passages([t for _, t in items])
    with mem.db:
        for (item_id, _), v in zip(items, vecs):
            mem.db.execute(f"DELETE FROM vec_{kind} WHERE rowid=?", (item_id,))
            mem.db.execute(f"INSERT INTO vec_{kind}(rowid, embedding) VALUES (?, ?)", (item_id, v.tobytes()))
            mem.db.execute("INSERT OR REPLACE INTO vec_done VALUES (?, ?)", (kind, item_id))
    return len(items)


def drop_stale(mem):
    """Vectors of forgotten or replaced lines and facts (memory.Memory marks them in vec_stale) deleted."""
    if not getattr(mem, "vec", False) or not mem.db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='vec_stale'").fetchone():
        return 0
    stale = mem.db.execute("SELECT kind, item_id FROM vec_stale").fetchall()
    if stale:
        with mem.db:
            for kind, item_id in stale:
                if kind in VEC_KINDS:
                    mem.db.execute(f"DELETE FROM vec_{kind} WHERE rowid=?", (item_id,))
            mem.db.execute("DELETE FROM vec_stale")
    return len(stale)


def index_missing(mem, emb, batch=256):
    """Embed whatever has no vector yet (after an install, or if the model was missing for a while)."""
    ensure(mem)
    drop_stale(mem)
    sources = {"segments": "SELECT id, text FROM segments", "facts": "SELECT id, subject || ': ' || statement FROM facts",
               "reflections": "SELECT id, text FROM reflections"}
    if mem.db.execute("SELECT name FROM sqlite_master WHERE name='library_chunks'").fetchone():
        sources["library"] = "SELECT id, text FROM library_chunks"
    total = 0
    for kind, sql in sources.items():
        while True:
            rows = mem.db.execute(f"SELECT * FROM ({sql}) s WHERE id NOT IN "
                                  f"(SELECT item_id FROM vec_done WHERE kind=?) LIMIT ?", (kind, batch)).fetchall()
            if not rows:
                break
            total += index(mem, emb, kind, [(r[0], r[1] or "") for r in rows])
    return total


def nearest(mem, emb, kind, query, k=40):
    """[(id, distance)] of the k items closest in meaning."""
    ensure(mem)
    if not (mem.vec and emb):
        return []
    q = emb.query(query)
    return [(r[0], r[1]) for r in mem.db.execute(
        f"SELECT rowid, distance FROM vec_{kind} WHERE embedding MATCH ? AND k = ? ORDER BY distance",
        (q.tobytes(), k))]


# ---------------------------------------------------------------------- search
def _boost(mem, row, now_ms):
    """Importance, stars and recency nudge the fused score (MemoryBank-style fading, never deletion)."""
    b = 1.0
    if row.get("conversation_id"):
        imp = mem.db.execute("SELECT importance FROM conversations WHERE id=?", (row["conversation_id"],)).fetchone()
        if imp and imp[0]:
            b *= 1 + 0.06 * (int(imp[0]) - 5)
    if mem.db.execute("SELECT 1 FROM stars WHERE segment_id=?", (row["id"],)).fetchone():
        b *= 1.6
    age_days = max(0.0, (now_ms - row["start_ms"]) / 86_400_000)
    return b * (1 + 0.25 * math.exp(-age_days / 30))


def search(mem, query, emb=None, since_ms=None, until_ms=None, speaker=None, limit=20):
    """Hybrid search over transcript lines and notes: words + meaning, fused, then boosted."""
    ensure(mem)
    words = mem.search(query, since_ms, until_ms, speaker, limit=40)
    ranks = {}
    rows = {}
    for i, r in enumerate(words):
        ranks[r["id"]] = ranks.get(r["id"], 0) + 1 / (60 + i)
        rows[r["id"]] = r
    vis = "(s.source != 'audio' OR c.final = 1)"
    for i, (sid, _) in enumerate(nearest(mem, emb, "segments", query, k=60)):
        r = mem.db.execute(f"SELECT s.* FROM segments s LEFT JOIN conversations c ON c.id = s.conversation_id "
                           f"WHERE s.id=? AND {vis}", (sid,)).fetchone()
        if not r:
            continue
        r = dict(r)
        if since_ms is not None and r["start_ms"] < since_ms or until_ms is not None and r["start_ms"] >= until_ms:
            continue
        if speaker and r["speaker"] != speaker:
            continue
        ranks[sid] = ranks.get(sid, 0) + 1 / (60 + i)
        rows[sid] = r
    t = now()
    scored = sorted(((ranks[i] * _boost(mem, rows[i], t), i) for i in ranks), reverse=True)
    out = []
    for score, i in scored[:limit]:
        r = dict(rows[i])
        r["score"] = round(score, 5)
        out.append(r)
    return out


def search_facts(mem, query, emb=None, limit=12):
    ensure(mem)
    found = {f["id"]: f for f in mem.facts(query, limit=limit)}
    for fid, _ in nearest(mem, emb, "facts", query, k=limit):
        row = mem.db.execute("SELECT * FROM facts WHERE id=?", (fid,)).fetchone()
        if row:
            found.setdefault(fid, dict(row))
    return list(found.values())[:limit]


def search_reflections(mem, query, emb=None, limit=5):
    ensure(mem)
    rows = {}
    like = [w for w in re.findall(r"\w{4,}", query.lower())][:6]
    for w in like:
        for r in mem.db.execute("SELECT * FROM reflections WHERE lower(text) LIKE ? ORDER BY id DESC LIMIT 5",
                                (f"%{w}%",)):
            rows[r["id"]] = dict(r)
    for rid, _ in nearest(mem, emb, "reflections", query, k=limit):
        r = mem.db.execute("SELECT * FROM reflections WHERE id=?", (rid,)).fetchone()
        if r:
            rows.setdefault(rid, dict(r))
    return list(rows.values())[:limit]


# ---------------------------------------------------------------------- entities
def _norm(name):
    return re.sub(r"\s+", " ", (name or "").strip())


def find_entity(mem, name, kind=None):
    ensure(mem)
    name = _norm(name)
    if not name:
        return None
    args = [name]
    sql = "SELECT * FROM entities WHERE name = ? COLLATE NOCASE"
    if kind:
        sql += " AND kind = ?"
        args.append(kind)
    row = mem.db.execute(sql, args).fetchone()
    if row:
        return dict(row)
    for row in mem.db.execute("SELECT * FROM entities" + (" WHERE kind=?" if kind else ""), [kind] if kind else []):
        if name.lower() in [a.lower() for a in json.loads(row["aliases"] or "[]")]:
            return dict(row)
    return None


def upsert_entity(mem, kind, name, aliases=(), role=None, summary=None):
    ensure(mem)
    kind = kind if kind in ENTITY_KINDS else "person"
    name = _norm(name)
    if not name:
        return None
    existing = find_entity(mem, name, kind)
    with mem.db:
        if existing:
            al = sorted(set(json.loads(existing["aliases"] or "[]")) | {_norm(a) for a in aliases if _norm(a)} - {name})
            mem.db.execute("UPDATE entities SET aliases=?, role=COALESCE(?, role), summary=COALESCE(?, summary), "
                           "updated_ms=? WHERE id=?", (json.dumps(al), role, summary, now(), existing["id"]))
            return existing["id"]
        return mem.db.execute("INSERT INTO entities(kind, name, aliases, summary, role, updated_ms) VALUES (?,?,?,?,?,?)",
                              (kind, name, json.dumps(sorted({_norm(a) for a in aliases if _norm(a)} - {name})),
                               summary, role, now())).lastrowid


def link(mem, entity_id, conversation_id=None, fact_id=None, at_ms=None):
    ensure(mem)
    if entity_id is None:
        return
    with mem.db:
        mem.db.execute("INSERT INTO entity_links VALUES (?,?,?,?)", (entity_id, conversation_id, fact_id, at_ms or now()))


def related(mem, entity_id, limit=8):
    """Entities that share conversations with this one (one hop of the graph), strongest first."""
    ensure(mem)
    return [dict(r) for r in mem.db.execute(
        "SELECT e.id, e.kind, e.name, e.role, COUNT(DISTINCT b.conversation_id) AS shared FROM entity_links a "
        "JOIN entity_links b ON a.conversation_id = b.conversation_id AND b.entity_id != a.entity_id "
        "JOIN entities e ON e.id = b.entity_id WHERE a.entity_id = ? AND a.conversation_id IS NOT NULL "
        "GROUP BY e.id ORDER BY shared DESC LIMIT ?", (entity_id, limit))]


def page(mem, name):
    """Everything about one person, place, project or organisation."""
    ensure(mem)
    ent = find_entity(mem, name)
    if not ent:
        return None
    eid = ent["id"]
    convs = [dict(r) for r in mem.db.execute(
        "SELECT DISTINCT c.id, c.start_ms, c.title, c.summary FROM entity_links l JOIN conversations c "
        "ON c.id = l.conversation_id WHERE l.entity_id=? AND c.final=1 ORDER BY c.start_ms DESC LIMIT 10", (eid,))]
    names = [ent["name"]] + json.loads(ent["aliases"] or "[]")
    facts, seen = [], set()
    for f in mem.db.execute("SELECT f.* FROM entity_links l JOIN facts f ON f.id = l.fact_id WHERE l.entity_id=? "
                            "ORDER BY f.valid_from_ms DESC", (eid,)):
        seen.add(f["id"])
        facts.append(dict(f))
    for n in names:
        for f in mem.db.execute("SELECT * FROM facts WHERE subject = ? COLLATE NOCASE OR statement LIKE ? "
                                "ORDER BY valid_from_ms DESC LIMIT 30", (n, f"%{n}%")):
            if f["id"] not in seen:
                seen.add(f["id"])
                facts.append(dict(f))
    current = [f for f in facts if not f.get("valid_to_ms")]
    promises = [f for f in current if f["kind"] == "promise"]
    last = convs[0]["start_ms"] if convs else None
    return {**ent, "aliases": json.loads(ent["aliases"] or "[]"), "conversations": convs,
            "facts": [f for f in current if f["kind"] != "promise"], "past_facts": [f for f in facts if f.get("valid_to_ms")],
            "promises": promises, "related": related(mem, eid), "last_seen_ms": last}


def entities(mem, kind=None, role=None, limit=200):
    ensure(mem)
    where, args = [], []
    if kind:
        where.append("kind=?")
        args.append(kind)
    if role:
        where.append("role LIKE ?")
        args.append(f"%{role}%")
    sql = "SELECT * FROM entities" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY updated_ms DESC LIMIT ?"
    return [dict(r) for r in mem.db.execute(sql, [*args, limit])]


def entities_in(mem, text):
    """Known entities named in a piece of text (for questions like "what did Ravi say")."""
    ensure(mem)
    low = f" {text.lower()} "
    out = []
    for r in mem.db.execute("SELECT * FROM entities"):
        names = [r["name"]] + json.loads(r["aliases"] or "[]")
        if any(re.search(rf"(?<!\w){re.escape(n.lower())}(?!\w)", low) for n in names if n):
            out.append(dict(r))
    return out


# ---------------------------------------------------------------------- core, how-tos, vault
def set_core(mem, key, value, source="reflection"):
    ensure(mem)
    with mem.db:
        mem.db.execute("INSERT OR REPLACE INTO core VALUES (?,?,?,?)", (key.strip()[:80], value.strip()[:500], now(), source))


def core_profile(mem):
    ensure(mem)
    return {r["key"]: r["value"] for r in mem.db.execute("SELECT key, value FROM core ORDER BY key")}


def add_procedure(mem, title, steps, conversation_id=None):
    ensure(mem)
    with mem.db:
        return mem.db.execute("INSERT INTO procedures(title, steps, conversation_id, created_ms) VALUES (?,?,?,?)",
                              (title.strip()[:120], steps.strip()[:4000], conversation_id, now())).lastrowid


def procedures(mem, query=None, limit=10):
    ensure(mem)
    if not query:
        return [dict(r) for r in mem.db.execute("SELECT * FROM procedures ORDER BY id DESC LIMIT ?", (limit,))]
    words = [w for w in re.findall(r"\w{3,}", query.lower())][:6]
    rows = {}
    for w in words:
        for r in mem.db.execute("SELECT * FROM procedures WHERE lower(title || ' ' || steps) LIKE ? LIMIT ?",
                                (f"%{w}%", limit)):
            rows[r["id"]] = dict(r)
    return list(rows.values())[:limit]


def vault_add(mem, label, value, note=""):
    """The vault is for IDs and numbers you want at hand. Nothing here ever goes into a model prompt."""
    ensure(mem)
    with mem.db:
        return mem.db.execute("INSERT INTO vault(label, value, note, created_ms) VALUES (?,?,?,?)",
                              (label.strip()[:80], value.strip()[:500], note.strip()[:500], now())).lastrowid


def vault_list(mem):
    ensure(mem)
    return [dict(r) for r in mem.db.execute("SELECT * FROM vault ORDER BY label")]


def vault_delete(mem, vid):
    ensure(mem)
    with mem.db:
        return mem.db.execute("DELETE FROM vault WHERE id=?", (vid,)).rowcount


# ---------------------------------------------------------------------- stars, importance, reflections, cards
def star(mem, segment_ids):
    ensure(mem)
    with mem.db:
        for sid in segment_ids:
            mem.db.execute("INSERT OR REPLACE INTO stars VALUES (?, ?)", (sid, now()))
    return len(segment_ids)


def star_recent(mem, minutes=5):
    """Star everything said in the last few minutes ("that was important"). The moment is also kept as a
    bookmark, because audio from the pendant or phone is often transcribed minutes later: apply_bookmarks
    stars those lines when they arrive."""
    ensure(mem)
    since = now() - minutes * 60_000
    with mem.db:
        mem.db.execute("INSERT INTO bookmarks(start_ms, end_ms, created_ms) VALUES (?,?,?)", (since, now(), now()))
    ids = [r[0] for r in mem.db.execute("SELECT id FROM segments WHERE end_ms >= ?", (since,))]
    return star(mem, ids)


def apply_bookmarks(mem, days=2):
    """Lines transcribed after their moment was bookmarked get their star now."""
    ensure(mem)
    n = 0
    for b in mem.db.execute("SELECT start_ms, end_ms FROM bookmarks WHERE created_ms >= ?",
                            (now() - days * 86_400_000,)).fetchall():
        ids = [r[0] for r in mem.db.execute("SELECT id FROM segments WHERE end_ms >= ? AND start_ms <= ? AND id NOT IN "
                                            "(SELECT segment_id FROM stars)", (b[0], b[1]))]
        if ids:
            n += star(mem, ids)
    return n


def set_importance(mem, conversation_id, importance):
    ensure(mem)
    try:
        imp = max(1, min(10, int(importance)))
    except (TypeError, ValueError):
        return
    with mem.db:
        mem.db.execute("UPDATE conversations SET importance=? WHERE id=?", (imp, conversation_id))


def add_reflection(mem, day, kind, text, emb=None):
    ensure(mem)
    with mem.db:
        rid = mem.db.execute("INSERT INTO reflections(day, kind, text, created_ms) VALUES (?,?,?,?)",
                             (day, kind, text.strip()[:3000], now())).lastrowid
    index(mem, emb, "reflections", [(rid, text)])
    return rid


def add_card(mem, day, kind, title, body, cites=()):
    ensure(mem)
    with mem.db:
        return mem.db.execute("INSERT INTO cards(day, kind, title, body, cites, created_ms) VALUES (?,?,?,?,?,?)",
                              (day, kind, title.strip()[:120], body.strip()[:1500], json.dumps(list(cites)), now())).lastrowid


def unsent_cards(mem, day=None):
    ensure(mem)
    sql = "SELECT * FROM cards WHERE sent_ms IS NULL" + (" AND day=?" if day else "") + " ORDER BY id"
    return [dict(r) for r in mem.db.execute(sql, [day] if day else [])]


def mark_sent(mem, card_id):
    ensure(mem)
    with mem.db:
        mem.db.execute("UPDATE cards SET sent_ms=? WHERE id=?", (now(), card_id))


def card_feedback(mem, card_id, value):
    ensure(mem)
    with mem.db:
        mem.db.execute("UPDATE cards SET feedback=? WHERE id=?", (1 if value > 0 else -1, card_id))


def quiet_kinds(mem, min_votes=5, min_share=0.3):
    """Card kinds you keep thumbing down are no longer sent (the Proactive Agent lesson: restraint)."""
    ensure(mem)
    out = set()
    for r in mem.db.execute("SELECT kind, COUNT(*) n, SUM(feedback > 0) up FROM cards WHERE feedback IS NOT NULL "
                            "GROUP BY kind"):
        if r["n"] >= min_votes and (r["up"] or 0) / r["n"] < min_share:
            out.add(r["kind"])
    return out


# ---------------------------------------------------------------------- ideas and brag (Beyond)
def add_idea(mem, text, at_ms, conversation_id=None, emb=None):
    """A new idea, or another mention of one already noted (matched by meaning when possible)."""
    ensure(mem)
    text = text.strip()[:400]
    match = None
    words = set(re.findall(r"\w{4,}", text.lower()))
    for r in mem.db.execute("SELECT * FROM ideas WHERE status='open'"):
        other = set(re.findall(r"\w{4,}", r["text"].lower()))
        if words and len(words & other) / max(1, len(words | other)) >= 0.5:
            match = dict(r)
            break
    if match is None and emb is not None:
        rows = mem.db.execute("SELECT id, text FROM ideas WHERE status='open'").fetchall()
        if rows:
            vecs = emb.passages([r["text"] for r in rows])
            q = emb.passages([text])[0]
            sims = vecs @ q
            best = int(sims.argmax())
            if float(sims[best]) >= 0.92:
                match = dict(mem.db.execute("SELECT * FROM ideas WHERE id=?", (rows[best]["id"],)).fetchone())
    with mem.db:
        if match:
            convs = json.loads(match["conversations"] or "[]")
            if conversation_id and conversation_id not in convs:
                convs.append(conversation_id)
            mem.db.execute("UPDATE ideas SET mentions=mentions+1, last_ms=MAX(last_ms, ?), conversations=? WHERE id=?",
                           (at_ms, json.dumps(convs), match["id"]))
            return match["id"]
        return mem.db.execute("INSERT INTO ideas(text, first_ms, last_ms, conversations) VALUES (?,?,?,?)",
                              (text, at_ms, at_ms, json.dumps([conversation_id] if conversation_id else []))).lastrowid


def ideas(mem, recurring_only=False, limit=30):
    ensure(mem)
    sql = "SELECT * FROM ideas WHERE status='open'" + (" AND mentions > 1" if recurring_only else "") + \
          " ORDER BY mentions DESC, last_ms DESC LIMIT ?"
    return [dict(r) for r in mem.db.execute(sql, (limit,))]


def add_brag(mem, day, text, source="note"):
    ensure(mem)
    with mem.db:
        return mem.db.execute("INSERT INTO brag(day, text, source, created_ms) VALUES (?,?,?,?)",
                              (day, text.strip()[:600], source, now())).lastrowid


def brag_entries(mem, since_day=None):
    ensure(mem)
    sql = "SELECT * FROM brag" + (" WHERE day >= ?" if since_day else "") + " ORDER BY day, id"
    return [dict(r) for r in mem.db.execute(sql, [since_day] if since_day else [])]
