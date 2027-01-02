"""The Jarvis memory store: one SQLite file with full-text search.

Tables
  chunks         one row per 5-minute audio chunk: kept, silent or dropped
  conversations  runs of speech with no gap longer than conversation_gap_min
  segments       transcript lines with absolute times, speaker ("me", "other", "?") and language;
                 notes you send (Telegram, app) are segments too, with source "note" or "memo"
  facts          things learned, each with when it became true and when it stopped being true,
                 typed as fact, assumption, conclusion or promise

Until a conversation is final (no speech for a gap) it is invisible to search. With me_min_ms above 0
(keep_all_speech off) a conversation that closes without enough of your voice is deleted, and its audio
files are returned to the caller for deletion; with me_min_ms 0 every conversation is kept.
"""
import json
import re
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS vec_stale(kind TEXT, item_id INTEGER);
CREATE TABLE IF NOT EXISTS chunks(
  name TEXT PRIMARY KEY, start_ms INTEGER, duration_ms INTEGER, status TEXT,
  speech_ms INTEGER DEFAULT 0, me_ms INTEGER DEFAULT 0, lang TEXT, audio_path TEXT, processed_ms INTEGER,
  speech_start_ms INTEGER, speech_end_ms INTEGER);
CREATE TABLE IF NOT EXISTS conversations(
  id INTEGER PRIMARY KEY, start_ms INTEGER, end_ms INTEGER, final INTEGER DEFAULT 0,
  title TEXT, summary TEXT, summarized_ms INTEGER);
CREATE TABLE IF NOT EXISTS segments(
  id INTEGER PRIMARY KEY, conversation_id INTEGER, chunk TEXT, start_ms INTEGER, end_ms INTEGER,
  speaker TEXT, lang TEXT, text TEXT, source TEXT DEFAULT 'audio');
CREATE INDEX IF NOT EXISTS seg_time ON segments(start_ms);
CREATE INDEX IF NOT EXISTS seg_conv ON segments(conversation_id);
CREATE INDEX IF NOT EXISTS conv_time ON conversations(start_ms);
CREATE VIRTUAL TABLE IF NOT EXISTS segments_fts USING fts5(
  text, content='segments', content_rowid='id', tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS seg_ai AFTER INSERT ON segments BEGIN
  INSERT INTO segments_fts(rowid, text) VALUES (new.id, new.text); END;
CREATE TRIGGER IF NOT EXISTS seg_ad AFTER DELETE ON segments BEGIN
  INSERT INTO segments_fts(segments_fts, rowid, text) VALUES ('delete', old.id, old.text); END;
CREATE TRIGGER IF NOT EXISTS seg_au AFTER UPDATE OF text ON segments BEGIN
  INSERT INTO segments_fts(segments_fts, rowid, text) VALUES ('delete', old.id, old.text);
  INSERT INTO segments_fts(rowid, text) VALUES (new.id, new.text); END;
CREATE TABLE IF NOT EXISTS facts(
  id INTEGER PRIMARY KEY, subject TEXT, statement TEXT, kind TEXT, valid_from_ms INTEGER,
  valid_to_ms INTEGER, conversation_id INTEGER, segment_ids TEXT, created_ms INTEGER, due_ms INTEGER);
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts USING fts5(
  subject, statement, content='facts', content_rowid='id', tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS fact_ai AFTER INSERT ON facts BEGIN
  INSERT INTO facts_fts(rowid, subject, statement) VALUES (new.id, new.subject, new.statement); END;
CREATE TRIGGER IF NOT EXISTS fact_ad AFTER DELETE ON facts BEGIN
  INSERT INTO facts_fts(facts_fts, rowid, subject, statement)
  VALUES ('delete', old.id, old.subject, old.statement); END;
"""

FACT_KINDS = ("fact", "assumption", "conclusion", "promise")
# Words too common to help a search. English plus common Hinglish fillers.
STOP = set("""a an and are as at be been but by can could did do does for from had has have he her
him his how i if in into is it its me my of on or our she so that the their them then there these
they this to was we were what when where which who why will with would you your about tell said say
did kya hai ka ki ke ko se mein main aur to bhi tha thi""".split())

KIND_FOR_SOURCE_VISIBLE = "(s.source != 'audio' OR c.final = 1)"


class Memory:
    def __init__(self, path, gap_ms=3 * 60_000, me_min_ms=2000):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        self.gap_ms, self.me_min_ms = gap_ms, me_min_ms

    def close(self):
        self.db.close()

    # ------------------------------------------------------------------ writing
    def record_chunk(self, name, start_ms, duration_ms, status, speech_ms=0, me_ms=0, lang=None,
                     audio_path=None, speech_start_ms=None, speech_end_ms=None):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO chunks(name, start_ms, duration_ms, status, speech_ms, me_ms, lang,"
                " audio_path, processed_ms, speech_start_ms, speech_end_ms) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (name, start_ms, duration_ms, status, speech_ms, me_ms, lang,
                 str(audio_path) if audio_path else None, int(time.time() * 1000), speech_start_ms,
                 speech_end_ms))

    def pending(self):
        """Chunks with speech but none of you, waiting to see if a conversation you join reaches them."""
        return [dict(r) for r in self.db.execute("SELECT * FROM chunks WHERE status='pending' ORDER BY start_ms")]

    def open_with_me(self, since_ms):
        """Is a conversation you are speaking in still going on at since_ms?"""
        return self.db.execute(
            "SELECT 1 FROM conversations c WHERE c.final=0 AND c.end_ms >= ? AND EXISTS "
            "(SELECT 1 FROM segments s WHERE s.conversation_id=c.id AND s.speaker='me') LIMIT 1",
            (since_ms,)).fetchone() is not None

    def chunk_done(self, name):
        row = self.db.execute("SELECT status FROM chunks WHERE name=?", (name,)).fetchone()
        return row is not None

    def _conversation_for(self, start_ms):
        """The conversation a line starting at start_ms belongs to, or None for a new one."""
        row = self.db.execute(
            "SELECT id FROM conversations WHERE start_ms - ? <= ? AND end_ms + ? >= ? "
            "ORDER BY final ASC, end_ms DESC LIMIT 1",
            (self.gap_ms, start_ms, self.gap_ms, start_ms)).fetchone()
        return row["id"] if row else None

    def add_segments(self, chunk, segments):
        """segments: dicts with start_ms, end_ms, speaker, lang, text (absolute times)."""
        ids = []
        with self.db:
            for s in sorted(segments, key=lambda s: s["start_ms"]):
                text = (s.get("text") or "").strip()
                if not text:
                    continue
                conv = self._conversation_for(s["start_ms"])
                if conv is None:
                    conv = self.db.execute(
                        "INSERT INTO conversations(start_ms, end_ms) VALUES (?,?)",
                        (s["start_ms"], s["end_ms"])).lastrowid
                else:
                    self.db.execute(
                        "UPDATE conversations SET start_ms=MIN(start_ms,?), end_ms=MAX(end_ms,?), "
                        "summarized_ms=NULL WHERE id=?", (s["start_ms"], s["end_ms"], conv))
                ids.append(self.db.execute(
                    "INSERT INTO segments(conversation_id, chunk, start_ms, end_ms, speaker, lang, text, source)"
                    " VALUES (?,?,?,?,?,?,?, 'audio')",
                    (conv, chunk, s["start_ms"], s["end_ms"], s.get("speaker", "?"), s.get("lang"), text)
                ).lastrowid)
        return ids

    def add_note(self, text, when_ms, source="note", lang=None):
        """Something you chose to record (a Telegram message, a voice memo). Always kept and searchable."""
        with self.db:
            return self.db.execute(
                "INSERT INTO segments(conversation_id, chunk, start_ms, end_ms, speaker, lang, text, source)"
                " VALUES (NULL, NULL, ?, ?, 'me', ?, ?, ?)",
                (when_ms, when_ms, lang, text.strip(), source)).lastrowid

    def me_ms(self, conversation_id):
        row = self.db.execute(
            "SELECT COALESCE(SUM(end_ms - start_ms), 0) AS t FROM segments "
            "WHERE conversation_id=? AND speaker='me'", (conversation_id,)).fetchone()
        return row["t"]

    def finalize(self, horizon_ms):
        """Close every conversation that ended more than a gap before horizon_ms.
        Keeps those you spoke in; deletes the rest. Returns audio paths that are no longer needed."""
        closing = self.db.execute(
            "SELECT id FROM conversations WHERE final=0 AND end_ms < ?", (horizon_ms - self.gap_ms,)).fetchall()
        dropped_chunks = set()
        with self.db:
            for row in closing:
                cid = row["id"]
                if self.me_ms(cid) >= self.me_min_ms:
                    self.db.execute("UPDATE conversations SET final=1 WHERE id=?", (cid,))
                    continue
                for seg in self.db.execute("SELECT DISTINCT chunk FROM segments WHERE conversation_id=?", (cid,)):
                    dropped_chunks.add(seg["chunk"])
                self.db.execute("DELETE FROM segments WHERE conversation_id=?", (cid,))
                self.db.execute("DELETE FROM conversations WHERE id=?", (cid,))
        return self._release_audio(dropped_chunks, "dropped")

    def _release_audio(self, chunk_names, status):
        """Audio of chunks with no transcript left is deleted. Returns the paths to delete."""
        paths = []
        with self.db:
            for name in chunk_names:
                if name is None:
                    continue
                left = self.db.execute("SELECT 1 FROM segments WHERE chunk=? LIMIT 1", (name,)).fetchone()
                if left:
                    continue
                row = self.db.execute("SELECT audio_path FROM chunks WHERE name=?", (name,)).fetchone()
                if row and row["audio_path"]:
                    paths.append(row["audio_path"])
                self.db.execute("UPDATE chunks SET status=?, audio_path=NULL WHERE name=?", (status, name))
        return paths

    def expire_audio(self, before_ms):
        """Raw audio older than before_ms is deleted; transcripts stay. Returns the paths."""
        rows = self.db.execute(
            "SELECT name, audio_path FROM chunks WHERE audio_path IS NOT NULL AND start_ms < ?",
            (before_ms,)).fetchall()
        with self.db:
            for r in rows:
                self.db.execute("UPDATE chunks SET audio_path=NULL WHERE name=?", (r["name"],))
        return [r["audio_path"] for r in rows]

    def forget(self, from_ms, to_ms):
        """Delete everything recorded between two times: transcripts, notes, facts, audio, and their vectors in
        the search-by-meaning index."""
        chunks = {r["chunk"] for r in self.db.execute(
            "SELECT DISTINCT chunk FROM segments WHERE start_ms < ? AND end_ms >= ?", (to_ms, from_ms))}
        chunks |= {r["name"] for r in self.db.execute(
            "SELECT name FROM chunks WHERE start_ms < ? AND start_ms + duration_ms >= ?", (to_ms, from_ms))}
        with self.db:
            seg_ids = [r[0] for r in self.db.execute("SELECT id FROM segments WHERE start_ms < ? AND end_ms >= ?",
                                                     (to_ms, from_ms))]
            n = self.db.execute("DELETE FROM segments WHERE start_ms < ? AND end_ms >= ?",
                                (to_ms, from_ms)).rowcount
            self.db.execute("DELETE FROM conversations WHERE id NOT IN "
                            "(SELECT DISTINCT conversation_id FROM segments WHERE conversation_id IS NOT NULL)")
            fact_ids = [r[0] for r in self.db.execute(
                "SELECT id FROM facts WHERE conversation_id IS NOT NULL AND conversation_id NOT IN "
                "(SELECT id FROM conversations)")]
            self.db.execute("DELETE FROM facts WHERE conversation_id IS NOT NULL AND conversation_id NOT IN "
                            "(SELECT id FROM conversations)")
            self._stale_vectors("segments", seg_ids)
            self._stale_vectors("facts", fact_ids)
        return n, self._release_audio(chunks, "forgotten")

    def _stale_vectors(self, kind, ids):
        """Vectors of deleted items: marked for removal (brain.ensure deletes them; the vector extension isn't
        loaded here) and no longer counted as indexed, so a reused id gets a fresh vector."""
        if not ids or not self.db.execute("SELECT 1 FROM sqlite_master WHERE name='vec_done'").fetchone():
            return
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            marks = ",".join("?" * len(part))
            self.db.execute(f"DELETE FROM vec_done WHERE kind=? AND item_id IN ({marks})", (kind, *part))
            self.db.executemany("INSERT INTO vec_stale VALUES (?, ?)", [(kind, x) for x in part])

    def drop_chunk_lines(self, chunk):
        """A chunk's lines removed (to be transcribed again); its conversations stay. Returns how many."""
        with self.db:
            ids = [r[0] for r in self.db.execute("SELECT id FROM segments WHERE chunk=?", (chunk,))]
            self.db.execute("DELETE FROM segments WHERE chunk=?", (chunk,))
            self._stale_vectors("segments", ids)
        return len(ids)

    def drop_empty_conversations(self):
        """Conversations left with no lines and no facts (after transcribing again) are removed."""
        with self.db:
            return self.db.execute(
                "DELETE FROM conversations WHERE id NOT IN (SELECT DISTINCT conversation_id FROM segments WHERE "
                "conversation_id IS NOT NULL) AND id NOT IN (SELECT DISTINCT conversation_id FROM facts WHERE "
                "conversation_id IS NOT NULL)").rowcount

    # ------------------------------------------------------------------ facts
    def add_fact(self, subject, statement, kind="fact", valid_from_ms=None, conversation_id=None,
                 segment_ids=(), due_ms=None):
        kind = kind if kind in FACT_KINDS else "fact"
        with self.db:
            return self.db.execute(
                "INSERT INTO facts(subject, statement, kind, valid_from_ms, conversation_id, segment_ids,"
                " created_ms, due_ms) VALUES (?,?,?,?,?,?,?,?)",
                (subject.strip(), statement.strip(), kind, valid_from_ms, conversation_id,
                 json.dumps(list(segment_ids)), int(time.time() * 1000), due_ms)).lastrowid

    def delete_fact(self, fact_id):
        """A fact that was wrong (misheard): gone, with its vector and the links to it."""
        with self.db:
            self.db.execute("DELETE FROM facts WHERE id=?", (fact_id,))
            for table, col in (("promise_by", "fact_id"), ("entity_links", "fact_id")):
                if self.db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                    self.db.execute(f"DELETE FROM {table} WHERE {col}=?", (fact_id,))
            self._stale_vectors("facts", [fact_id])

    def end_fact(self, fact_id, valid_to_ms):
        """A later conversation says this stopped being true; it stays, marked with when it ended."""
        with self.db:
            self.db.execute("UPDATE facts SET valid_to_ms=? WHERE id=? AND valid_to_ms IS NULL",
                            (valid_to_ms, fact_id))

    def facts(self, query=None, current_only=False, limit=30):
        where, args = [], []
        if current_only:
            where.append("f.valid_to_ms IS NULL")
        if query:
            match = fts_query(query)
            if not match:
                return []
            sql = ("SELECT f.* FROM facts_fts JOIN facts f ON f.id = facts_fts.rowid WHERE facts_fts MATCH ?"
                   + "".join(" AND " + w for w in where) + " ORDER BY bm25(facts_fts) LIMIT ?")
            return [dict(r) for r in self.db.execute(sql, [match, *args, limit])]
        sql = "SELECT f.* FROM facts f" + (" WHERE " + " AND ".join(where) if where else "") + \
              " ORDER BY f.valid_from_ms DESC LIMIT ?"
        return [dict(r) for r in self.db.execute(sql, [*args, limit])]

    def open_promises(self):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM facts WHERE kind='promise' AND valid_to_ms IS NULL ORDER BY COALESCE(due_ms, 9e15)")]

    # ------------------------------------------------------------------ reading
    def search(self, query, since_ms=None, until_ms=None, speaker=None, limit=20):
        """Best-matching lines, newest first among equals. Only kept conversations and notes."""
        match = fts_query(query)
        if not match:
            return []
        where = [KIND_FOR_SOURCE_VISIBLE]
        args = [match]
        if since_ms is not None:
            where.append("s.start_ms >= ?"); args.append(since_ms)
        if until_ms is not None:
            where.append("s.start_ms < ?"); args.append(until_ms)
        if speaker:
            where.append("s.speaker = ?"); args.append(speaker)
        sql = ("SELECT s.*, bm25(segments_fts) AS score FROM segments_fts "
               "JOIN segments s ON s.id = segments_fts.rowid "
               "LEFT JOIN conversations c ON c.id = s.conversation_id "
               "WHERE segments_fts MATCH ? AND " + " AND ".join(where) +
               " ORDER BY score, s.start_ms DESC LIMIT ?")
        return [dict(r) for r in self.db.execute(sql, [*args, limit])]

    def between(self, since_ms, until_ms, limit=400):
        """Every visible line in a time range, in order."""
        return [dict(r) for r in self.db.execute(
            "SELECT s.* FROM segments s LEFT JOIN conversations c ON c.id = s.conversation_id "
            f"WHERE s.start_ms >= ? AND s.start_ms < ? AND {KIND_FOR_SOURCE_VISIBLE} "
            "ORDER BY s.start_ms LIMIT ?", (since_ms, until_ms, limit))]

    def context(self, segment_id, before=3, after=3):
        """A line with its neighbours in the same conversation."""
        row = self.db.execute("SELECT * FROM segments WHERE id=?", (segment_id,)).fetchone()
        if not row:
            return []
        if row["conversation_id"] is None:
            return [dict(row)]
        rows = self.db.execute(
            "SELECT * FROM segments WHERE conversation_id=? ORDER BY start_ms", (row["conversation_id"],)).fetchall()
        i = next(k for k, r in enumerate(rows) if r["id"] == segment_id)
        return [dict(r) for r in rows[max(0, i - before): i + after + 1]]

    def conversation(self, cid):
        conv = self.db.execute("SELECT * FROM conversations WHERE id=? AND final=1", (cid,)).fetchone()
        if not conv:
            return None
        lines = [dict(r) for r in self.db.execute(
            "SELECT * FROM segments WHERE conversation_id=? ORDER BY start_ms", (cid,))]
        return {**dict(conv), "lines": lines}

    def conversations(self, since_ms=None, until_ms=None, limit=50):
        where, args = ["final=1"], []
        if since_ms is not None:
            where.append("end_ms >= ?"); args.append(since_ms)
        if until_ms is not None:
            where.append("start_ms < ?"); args.append(until_ms)
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM conversations WHERE " + " AND ".join(where) + " ORDER BY start_ms DESC LIMIT ?",
            [*args, limit])]

    def unsummarized(self, limit=20):
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM conversations WHERE final=1 AND summarized_ms IS NULL ORDER BY start_ms LIMIT ?",
            (limit,))]

    def set_summary(self, cid, title, summary):
        with self.db:
            self.db.execute("UPDATE conversations SET title=?, summary=?, summarized_ms=? WHERE id=?",
                            (title, summary, int(time.time() * 1000), cid))

    def segment(self, sid):
        row = self.db.execute("SELECT * FROM segments WHERE id=?", (sid,)).fetchone()
        return dict(row) if row else None

    def audio_for(self, chunk):
        row = self.db.execute("SELECT * FROM chunks WHERE name=?", (chunk,)).fetchone()
        return dict(row) if row else None

    def stats(self):
        q = lambda sql: self.db.execute(sql).fetchone()[0]
        return {
            "conversations": q("SELECT COUNT(*) FROM conversations WHERE final=1"),
            "open_conversations": q("SELECT COUNT(*) FROM conversations WHERE final=0"),
            "lines": q("SELECT COUNT(*) FROM segments"),
            "notes": q("SELECT COUNT(*) FROM segments WHERE source != 'audio'"),
            "facts": q("SELECT COUNT(*) FROM facts WHERE valid_to_ms IS NULL"),
            "chunks_kept": q("SELECT COUNT(*) FROM chunks WHERE status='kept'"),
            "chunks_silent": q("SELECT COUNT(*) FROM chunks WHERE status='silent'"),
            "chunks_dropped": q("SELECT COUNT(*) FROM chunks WHERE status='dropped'"),
        }


def fts_query(text):
    """Free text -> a safe FTS5 query: meaningful words, each quoted, OR-ed, with prefix match."""
    words = [w for w in re.findall(r"[\w\u0900-\u097F]+", text.lower()) if w not in STOP and len(w) > 1]
    words = list(dict.fromkeys(words))[:12]
    return " OR ".join(f'"{w}"*' for w in words)
