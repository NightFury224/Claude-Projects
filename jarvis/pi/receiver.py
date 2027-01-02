#!/usr/bin/env python3
"""Jarvis server for the Pi: receives the phone's audio, and answers questions about your memory.

Stores the audio chunks the Jarvis phone app uploads in ~/jarvis/inbox, for the transcriber to pick up.

Routes (all need the token):
  GET  /health                 disk space, waiting chunks, whether your voice is enrolled, memory counts
  POST /upload                 one audio chunk (headers X-Start-Ms, X-Duration-Ms, X-Sha256)
  POST /ask      {"question"}  an answer from your memory, with the moments it cites
  GET  /search?q=&days=        matching moments, newest first
  GET  /conversations?days=1   recent conversations with their titles and summaries
  GET  /conversation?id=       one conversation, line by line
  GET  /clip?id=               the audio of one moment (a few seconds around it), while it is kept
  POST /enrol                  a recording of you (about 30 s) to learn your voice
  GET  /enrol/status           how the last enrolment went
  POST /memo                   a voice note (audio) or {"text"} to remember
  POST /forget   {"minutes"}   delete everything from the last N minutes, audio and transcripts
  GET  /entity?name=           a person, place or project page      GET /people?kind=&role=
  POST /star     {"minutes"}   mark the last N minutes as important (or {"id": segment})
  GET  /ideas  GET /brag?since=YYYY-MM-DD  GET /reflections?limit=
  GET  /vault  POST /vault {"label","value","note"}  POST /vault/delete {"id"}
                               IDs and numbers for you only: never sent to any model
  POST /owntracks              location from the OwnTracks app (HTTP mode; password = the token)
  POST /health  POST /sms  POST /laptop      health days, bank SMS, laptop activity from your devices
  POST /library (file, header X-Filename)  POST /library/link {"url"}  GET /library
  GET  /timeline?day=YYYY-MM-DD   GET /money?month=YYYY-MM   GET /places  POST /places {"name","lat","lon"}
  GET  /ui                     the dashboard (a page; it asks for the token and keeps it in the browser)

Safety:
- It listens ONLY on this machine's Tailscale address, so only your own devices on the tailnet can
  reach it: not the LAN, and not the internet (the blog's Tailscale Funnel on port 443 does not
  expose it). It refuses to start rather than fall back to listening everywhere.
- Every request needs the token in ~/.config/jarvis/token (created on first run, readable only by you).
- A chunk is acknowledged only after it is on disk and its SHA-256 matches what the phone sent, so the
  phone deletes its copy only when the Pi really has it.
- It refuses uploads when free disk space is low (HTTP 507); the phone keeps the chunk and retries.

Run:  python3 receiver.py            (prints the token and address to put in the app)
Env:  JARVIS_HOME (~/jarvis) · JARVIS_PORT (8770) · JARVIS_BIND (the Tailscale IPv4 by default)
      JARVIS_MIN_FREE_MB (1500) · JARVIS_TOKEN_FILE (~/.config/jarvis/token)
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

MAX_BYTES = 50 * 1024 * 1024  # a 5-minute chunk is ~1.2 MB; this is a generous ceiling


def load_token(path):
    """The shared secret. Created on first run and readable only by its owner."""
    path = Path(path)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(32) + "\n")
        path.chmod(0o600)
    token = path.read_text().strip()
    if len(token) < 20:
        raise SystemExit(f"{path} holds too short a token; delete it to make a new one.")
    return token


def tailscale_ip():
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    ip = out.stdout.strip().splitlines()[0] if out.stdout.strip() else ""
    return ip if re.fullmatch(r"100\.\d+\.\d+\.\d+", ip) else None


class _Counting:
    """The reply stream, counting the bytes sent (for resources.py)."""
    def __init__(self, f):
        self.f, self.n = f, 0

    def write(self, b):
        self.n += len(b)
        return self.f.write(b)

    def __getattr__(self, name):
        return getattr(self.f, name)


import threading  # noqa: E402

_TRAFFIC, _TRAFFIC_LOCK, _TRAFFIC_FLUSHED = {}, threading.Lock(), [time.time()]


def count_traffic(path, bytes_in, bytes_out):
    """Data each route moved, written to resources.db about once a minute."""
    with _TRAFFIC_LOCK:
        c = _TRAFFIC.setdefault(path, [0, 0, 0])
        c[0] += bytes_in
        c[1] += bytes_out
        c[2] += 1
        if time.time() - _TRAFFIC_FLUSHED[0] < 60:
            return
        counts = dict(_TRAFFIC)
        _TRAFFIC.clear()
        _TRAFFIC_FLUSHED[0] = time.time()
    try:
        import resources
        resources.record_traffic(counts)
    except Exception:  # noqa: BLE001 - never fail a request over bookkeeping
        pass


class Receiver(BaseHTTPRequestHandler):
    server_version = "jarvis-receiver/1"
    # Set per server in make_server().
    token = ""
    inbox = Path()
    home = Path()
    min_free = 0

    def setup(self):
        super().setup()
        self.wfile = _Counting(self.wfile)

    def _counted(self, handler):
        path = urlparse(self.path).path
        sent = self.wfile.n
        try:
            handler()
        finally:
            try:
                got = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                got = 0
            known = path in ("/ui",) or path.startswith("/p/") or path in getattr(self, "_routes_seen", ())
            count_traffic(path if known else "other", got, self.wfile.n - sent)

    def do_GET(self):
        self._counted(self._get)

    def do_POST(self):
        self._counted(self._post)

    def log_message(self, fmt, *args):  # one compact line per request on stderr (journalctl)
        sys.stderr.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {self.client_address[0]} {fmt % args}\n")

    def _reply(self, code, payload):
        if code >= 400 and code != 401:   # say why in the journal (never the token; payloads carry no secrets)
            sys.stderr.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {self.client_address[0]} "
                             f"{urlparse(self.path).path} -> {code}: {payload.get('error', '')}"
                             f"{' (' + self.headers.get('X-Start-Ms', '') + ')' if self.headers.get('X-Start-Ms') else ''}\n")
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorised(self):
        given = self.headers.get("Authorization", "")
        expected = f"Bearer {self.token}"
        if hmac.compare_digest(given.encode(), expected.encode()):
            return True
        if given.startswith("Basic "):  # OwnTracks: any username, the token as password
            try:
                _, _, password = base64.b64decode(given[6:]).decode().partition(":")
            except (ValueError, UnicodeDecodeError):
                password = ""
            if hmac.compare_digest(password.encode(), self.token.encode()):
                return True
        self._reply(401, {"ok": False, "error": "bad token"})
        return False

    def _memory(self):
        from common import config
        from memory import Memory
        cfg = config()
        return Memory(self.home / "memory.db", gap_ms=cfg["conversation_gap_min"] * 60_000,
                      me_min_ms=int(cfg["me_min_seconds"] * 1000)), cfg

    def _body(self, limit=MAX_BYTES):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0 or length > limit:
            return None
        return self.rfile.read(length)

    def _json_body(self):
        data = self._body(64 * 1024)
        try:
            return json.loads(data) if data else {}
        except ValueError:
            return {}

    def _get(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        routes = {"/health": self.health, "/search": self.search, "/conversations": self.list_conversations,
                  "/conversation": self.one_conversation, "/clip": self.clip, "/enrol/status": self.enrol_status,
                  "/entity": self.entity, "/people": self.people, "/ideas": self.ideas, "/brag": self.brag,
                  "/reflections": self.reflections, "/vault": self.vault_list, "/timeline": self.timeline_day,
                  "/money": self.money, "/places": self.places, "/library": self.library_list,
                  "/work": self.work, "/phone/tasks": self.device_tasks, "/laptop/tasks": self.device_tasks,
                  "/calendar.ics": self.calendar_ics, "/photo": self.photo_get, "/resources": self.resources_get}
        routes.update(getattr(self, "extra_get", {}))
        self._routes_seen = routes
        if url.path == "/ui":  # the dashboard page itself holds no data; every call it makes needs the token
            return self._page()
        if url.path.startswith("/p/"):  # a prototype: its unguessable link is the key (tailnet only)
            return self._prototype(url.path)
        if url.path not in routes:
            return self._reply(404, {"ok": False, "error": "not found"})
        if not self._authorised():
            return
        try:
            routes[url.path](q)
        except (ValueError, KeyError) as e:
            self._reply(400, {"ok": False, "error": str(e)})

    def _post(self):
        routes = {"/upload": self.upload, "/ask": self.ask, "/enrol": self.enrol, "/memo": self.memo,
                  "/forget": self.forget, "/star": self.star, "/vault": self.vault_add, "/vault/delete": self.vault_delete,
                  "/owntracks": self.owntracks, "/health": self.health_in, "/sms": self.sms_in, "/laptop": self.laptop_in,
                  "/places": self.places_add, "/library": self.library_add, "/library/link": self.library_link,
                  "/phone/tasks/ack": self.device_ack, "/laptop/tasks/ack": self.device_ack, "/photo": self.photo_in,
                  "/device": self.device_in}
        routes.update(getattr(self, "extra_post", {}))
        self._routes_seen = routes
        path = urlparse(self.path).path
        if path not in routes:
            return self._reply(404, {"ok": False, "error": "not found"})
        if not self._authorised():
            return
        try:
            routes[path]()
        except (ValueError, KeyError) as e:
            self._reply(400, {"ok": False, "error": str(e)})

    # ------------------------------------------------------------------ memory routes
    def health(self, q):
        free = shutil.disk_usage(self.inbox).free
        waiting = sum(1 for _ in self.inbox.glob("*.aac"))
        body = {"ok": True, "free_mb": free // (1024 * 1024), "inbox": waiting,
                "voice_enrolled": (self.home / "voiceprint.npy").exists()}
        if (self.home / "memory.db").exists():
            mem, _ = self._memory()
            body["memory"] = mem.stats()
            mem.close()
        self._reply(200, body)

    def resources_get(self, q):
        import resources
        rep = resources.report(float(q.get("hours", 24) or 24))
        self._reply(200, {"ok": True, "report": rep, "lines": resources.lines(rep)})

    def device_in(self):
        """A phone, laptop or wearable's own usage samples (resources.py)."""
        import resources
        n = resources.ingest_device(self._json_body())
        self._reply(200, {"ok": True, "stored": n})

    def search(self, q):
        from ask import cite
        from common import now_ms
        mem, cfg = self._memory()
        days = float(q.get("days", 0) or 0)
        rows = mem.search(q.get("q", ""), since_ms=now_ms() - int(days * 86_400_000) if days else None, limit=30)
        self._reply(200, {"ok": True, "results": [cite(mem, r, cfg) for r in rows]})
        mem.close()

    def list_conversations(self, q):
        from common import now_ms, stamp
        mem, cfg = self._memory()
        days = float(q.get("days", 1) or 1)
        convs = mem.conversations(since_ms=now_ms() - int(days * 86_400_000), limit=100)
        self._reply(200, {"ok": True, "conversations": [
            {"id": c["id"], "time": stamp(c["start_ms"], cfg), "start_ms": c["start_ms"], "end_ms": c["end_ms"],
             "title": c.get("title"), "summary": c.get("summary")} for c in convs]})
        mem.close()

    def one_conversation(self, q):
        from ask import cite
        mem, cfg = self._memory()
        conv = mem.conversation(int(q["id"]))
        mem_lines = [cite(mem, l, cfg) for l in conv["lines"]] if conv else None
        mem.close()
        if conv is None:
            return self._reply(404, {"ok": False, "error": "no such conversation"})
        self._reply(200, {"ok": True, "id": conv["id"], "title": conv.get("title"), "summary": conv.get("summary"),
                          "lines": mem_lines})

    def clip(self, q):
        mem, _ = self._memory()
        seg = mem.segment(int(q["id"]))
        chunk = mem.audio_for(seg["chunk"]) if seg and seg.get("chunk") else None
        mem.close()
        if not chunk or not chunk.get("audio_path") or not Path(chunk["audio_path"]).exists():
            return self._reply(404, {"ok": False, "error": "audio no longer kept for this moment"})
        offset = max(0.0, (seg["start_ms"] - chunk["start_ms"]) / 1000 - 1.5)
        length = (seg["end_ms"] - seg["start_ms"]) / 1000 + 3.0
        out = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-ss", f"{offset:.2f}", "-t",
                              f"{length:.2f}", "-i", chunk["audio_path"], "-ac", "1", "-c:a", "aac", "-b:a", "48k",
                              "-f", "adts", "pipe:1"], capture_output=True, timeout=30)
        if out.returncode != 0 or not out.stdout:
            return self._reply(500, {"ok": False, "error": "could not cut the clip"})
        self.send_response(200)
        self.send_header("Content-Type", "audio/aac")
        self.send_header("Content-Length", str(len(out.stdout)))
        self.end_headers()
        self.wfile.write(out.stdout)

    def enrol_status(self, q):
        result = self.home / "enrol" / "result.json"
        body = json.loads(result.read_text()) if result.exists() else {}
        body["enrolled"] = (self.home / "voiceprint.npy").exists()
        body["waiting"] = any(p.name != "result.json" for p in (self.home / "enrol").glob("*")) \
            if (self.home / "enrol").exists() else False
        self._reply(200, {"ok": True, **body})

    def ask(self):
        from ask import answer
        question = str(self._json_body().get("question", "")).strip()
        if not question:
            return self._reply(400, {"ok": False, "error": "no question"})
        mem, cfg = self._memory()
        try:
            result = answer(mem, question, cfg)
        finally:
            mem.close()
        self._reply(200, {"ok": True, **result})

    def _save_audio(self, folder, name):
        data = self._body()
        if not data:
            return self._reply(400, {"ok": False, "error": "no audio"})
        folder = self.home / folder
        folder.mkdir(parents=True, exist_ok=True)
        temp = folder / f".{name}.part"
        temp.write_bytes(data)
        os.replace(temp, folder / name)
        return name

    def enrol(self):
        ext = {"audio/wav": ".wav", "audio/ogg": ".ogg"}.get(self.headers.get("Content-Type", ""), ".aac")
        name = self._save_audio("enrol", f"enrol_{int(time.time() * 1000)}{ext}")
        if name:
            self._reply(200, {"ok": True, "stored": name, "note": "learning your voice; check /enrol/status"})

    def memo(self):
        from common import now_ms
        if self.headers.get("Content-Type", "").startswith("application/json"):
            text = str(self._json_body().get("text", "")).strip()
            if not text:
                return self._reply(400, {"ok": False, "error": "no text"})
            mem, _ = self._memory()
            sid = mem.add_note(text[:4000], now_ms(), source="note-app")
            mem.close()
            return self._reply(200, {"ok": True, "id": sid})
        name = self._save_audio("memos", f"{now_ms()}_app.aac")
        if name:
            self._reply(200, {"ok": True, "stored": name})

    def forget(self):
        from common import now_ms
        minutes = float(self._json_body().get("minutes", 0))
        if not 0 < minutes <= 24 * 60:
            return self._reply(400, {"ok": False, "error": "minutes must be between 1 and 1440"})
        to_ms = now_ms() + 60_000
        from_ms = to_ms - int(minutes * 60_000) - 60_000
        mem, _ = self._memory()
        n, paths = mem.forget(from_ms, to_ms)
        mem.close()
        # Audio not transcribed yet (inbox, pending) from that time goes too.
        for folder in ("inbox", "pending"):
            for f in (self.home / folder).glob("*.aac"):
                m = re.match(r"(\d{10,16})_(\d{1,9})$", f.stem)
                if m and int(m.group(1)) < to_ms and int(m.group(1)) + int(m.group(2)) >= from_ms:
                    paths.append(str(f))
        for p in paths:
            Path(p).unlink(missing_ok=True)
        self._reply(200, {"ok": True, "lines_deleted": n, "audio_deleted": len(paths)})

    # ------------------------------------------------------------------ Brain 2
    def _brain(self):
        import brain
        mem, cfg = self._memory()
        return brain, brain.ensure(mem), cfg

    def entity(self, q):
        brain, mem, cfg = self._brain()
        page = brain.page(mem, q.get("name", ""))
        mem.close()
        if not page:
            return self._reply(404, {"ok": False, "error": "nobody by that name in memory"})
        self._reply(200, {"ok": True, **page})

    def people(self, q):
        brain, mem, _ = self._brain()
        rows = brain.entities(mem, q.get("kind") or None, q.get("role") or None)
        mem.close()
        self._reply(200, {"ok": True, "entities": rows})

    def ideas(self, q):
        brain, mem, _ = self._brain()
        rows = brain.ideas(mem, recurring_only=q.get("recurring") == "1")
        mem.close()
        self._reply(200, {"ok": True, "ideas": rows})

    def brag(self, q):
        brain, mem, _ = self._brain()
        rows = brain.brag_entries(mem, q.get("since") or None)
        mem.close()
        self._reply(200, {"ok": True, "brag": rows})

    def reflections(self, q):
        brain, mem, _ = self._brain()
        rows = [dict(r) for r in mem.db.execute("SELECT * FROM reflections ORDER BY id DESC LIMIT ?",
                                               (int(q.get("limit", 10)),))]
        mem.close()
        self._reply(200, {"ok": True, "reflections": rows})

    def star(self):
        body = self._json_body()
        brain, mem, _ = self._brain()
        n = brain.star(mem, [int(body["id"])]) if body.get("id") else brain.star_recent(mem, float(body.get("minutes", 5)))
        mem.close()
        self._reply(200, {"ok": True, "starred": n})

    def vault_list(self, q):
        brain, mem, _ = self._brain()
        rows = brain.vault_list(mem)
        mem.close()
        self._reply(200, {"ok": True, "vault": rows})

    def vault_add(self):
        body = self._json_body()
        if not body.get("label") or not body.get("value"):
            return self._reply(400, {"ok": False, "error": "label and value needed"})
        brain, mem, _ = self._brain()
        vid = brain.vault_add(mem, str(body["label"]), str(body["value"]), str(body.get("note", "")))
        mem.close()
        self._reply(200, {"ok": True, "id": vid})

    def vault_delete(self):
        body = self._json_body()
        brain, mem, _ = self._brain()
        n = brain.vault_delete(mem, int(body.get("id", 0)))
        mem.close()
        self._reply(200, {"ok": True, "deleted": n})

    # ------------------------------------------------------------------ M4: the timeline
    def _page(self):
        page = Path(__file__).with_name("ui.html")
        body = page.read_bytes() if page.exists() else b"<p>ui.html missing</p>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _prototype(self, path):
        import life
        parts = path.split("/", 3)
        if len(parts) < 4 or not re.fullmatch(r"[\w-]{16,40}", parts[2]):
            return self._reply(404, {"ok": False, "error": "not found"})
        mem, _ = self._memory()
        b = life.build_by_key(life.ensure(mem), parts[2])
        mem.close()
        if not b or b["status"] != "ready":
            return self._reply(404, {"ok": False, "error": "not found"})
        folder = (self.home / "prototypes" / f"{b['id']}-{b['slug']}").resolve()
        target = (folder / (parts[3] or "index.html")).resolve()
        if folder not in target.parents or not target.is_file():  # nothing outside its own folder
            return self._reply(404, {"ok": False, "error": "not found"})
        types = {".html": "text/html; charset=utf-8", ".js": "text/javascript", ".css": "text/css", ".json": "application/json",
                 ".svg": "image/svg+xml", ".png": "image/png", ".md": "text/plain; charset=utf-8"}
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", types.get(target.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline' data:; connect-src 'none'")
        self.end_headers()
        self.wfile.write(body)

    def _timeline(self):
        import timeline
        mem, cfg = self._memory()
        return timeline, timeline.ensure(mem), cfg

    def _notify(self, text):
        try:
            import brief
            brief.send(text)
        except Exception as e:  # noqa: BLE001 - a reminder that can't be sent must not break location
            sys.stderr.write(f"reminder not sent: {e}\n")

    def owntracks(self):
        tl, mem, _ = self._timeline()
        try:
            out = tl.ingest_owntracks(mem, self._json_body(), notify=self._notify)
        finally:
            mem.close()
        body = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def health_in(self):
        tl, mem, _ = self._timeline()
        n = tl.ingest_health(mem, json.loads(self._body(5_000_000) or b"{}"))
        mem.close()
        self._reply(200, {"ok": True, "days": n})

    def sms_in(self):
        tl, mem, _ = self._timeline()
        body = json.loads(self._body(5_000_000) or b"{}")
        n = tl.ingest_sms(mem, body.get("messages", []))
        mem.close()
        self._reply(200, {"ok": True, "transactions": n})

    def laptop_in(self):
        tl, mem, _ = self._timeline()
        body = json.loads(self._body(20_000_000) or b"{}")
        n = tl.ingest_laptop(mem, body.get("events", []))
        mem.close()
        self._reply(200, {"ok": True, "hours": n})

    def timeline_day(self, q):
        from datetime import datetime, timedelta
        from common import tz
        tl, mem, cfg = self._timeline()
        day = q.get("day") or datetime.now(tz(cfg)).strftime("%Y-%m-%d")
        start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=tz(cfg))
        lo, hi = int(start.timestamp() * 1000), int((start + timedelta(days=1)).timestamp() * 1000)
        items = tl.day_items(mem, lo, hi, cfg)
        mem.close()
        self._reply(200, {"ok": True, "day": day, "items": items, "episodes": tl.episodes(items)})

    def money(self, q):
        from datetime import datetime
        from common import tz
        tl, mem, cfg = self._timeline()
        month = q.get("month") or datetime.now(tz(cfg)).strftime("%Y-%m")
        y, m = map(int, month.split("-"))
        lo = int(datetime(y, m, 1, tzinfo=tz(cfg)).timestamp() * 1000)
        hi = int(datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=tz(cfg)).timestamp() * 1000)
        out = {"month": month, **tl.money_summary(mem, lo, hi), "subscriptions": tl.subscriptions(mem)}
        mem.close()
        self._reply(200, {"ok": True, **out})

    def places(self, q):
        tl, mem, _ = self._timeline()
        rows = [dict(r) for r in mem.db.execute("SELECT * FROM places ORDER BY name")]
        mem.close()
        self._reply(200, {"ok": True, "places": rows})

    def places_add(self):
        body = self._json_body()
        tl, mem, _ = self._timeline()
        try:
            pid = tl.name_place(mem, str(body["name"]), body.get("lat"), body.get("lon"), float(body.get("radius_m", 150)))
        finally:
            mem.close()
        self._reply(200, {"ok": True, "id": pid})

    def library_add(self):
        import library
        import tempfile
        name = re.sub(r"[^\w.\- ]+", "_", self.headers.get("X-Filename", "document"))[:120]
        data = self._body()
        if not data:
            return self._reply(400, {"ok": False, "error": "no file"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / name
            path.write_bytes(data)
            mem, _ = self._memory()
            try:
                doc = library.add_file(mem, path, name, self.headers.get("X-Collection"))
            finally:
                mem.close()
        self._reply(200, {"ok": True, "id": doc})

    def library_link(self):
        import library
        url = str(self._json_body().get("url", ""))
        mem, _ = self._memory()
        try:
            doc = library.add_link(mem, url)
        except (ValueError, OSError) as e:
            return self._reply(400, {"ok": False, "error": str(e)})
        finally:
            mem.close()
        self._reply(200, {"ok": True, "id": doc})

    def device_tasks(self, q):
        """The phone or the laptop companion collects the tasks you approved (each handed out once)."""
        import devices
        device = urlparse(self.path).path.split("/")[1]
        mem, _ = self._memory()
        tasks = devices.tasks_for(devices.ensure(mem), device)
        mem.close()
        self._reply(200, {"ok": True, "tasks": tasks})

    def device_ack(self):
        import devices
        body = json.loads(self._body(200_000) or b"{}")
        mem, _ = self._memory()
        n = devices.report(devices.ensure(mem), int(body.get("id", 0)), bool(body.get("ok")), body.get("result", ""))
        t = devices.task(mem, int(body.get("id", 0))) if n else None
        mem.close()
        if t and t["device"] == "laptop":
            try:
                import brief
                brief.send(f"💻 Laptop task {t['id']} {'done' if body.get('ok') else 'failed'}: "
                           f"{str(body.get('result', ''))[:3500]}")
            except Exception as e:  # noqa: BLE001
                print(f"laptop report: {e}", file=sys.stderr)
        self._reply(200 if n else 404, {"ok": bool(n)})

    def photo_in(self):
        """A photo from the memory glasses (via the app): onto the timeline."""
        import photos
        data = self._body(8_000_000)
        mem, cfg = self._memory()
        try:
            pid = photos.add(photos.ensure(mem), data, int(self.headers.get("X-Taken-Ms") or 0) or None,
                             self.headers.get("X-Source", "glasses")[:20], cfg, self.home)
        except ValueError as e:
            mem.close()
            return self._reply(400, {"ok": False, "error": str(e)})
        mem.close()
        self._reply(200, {"ok": True, "id": pid})

    def photo_get(self, q):
        import photos
        mem, _ = self._memory()
        p = photos.get(photos.ensure(mem), int(q.get("id", 0)))
        mem.close()
        path = Path(p["path"]) if p else None
        if not path or not path.exists() or (self.home / "photos").resolve() not in path.resolve().parents:
            return self._reply(404, {"ok": False, "error": "not found"})
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def calendar_ics(self, q):
        """Your Jarvis calendar for the phone's calendar app (ICSx5: username anything, password the token)."""
        import calhand
        mem, cfg = self._memory()
        body = calhand.ics(calhand.ensure(mem), cfg).encode()
        mem.close()
        self.send_response(200)
        self.send_header("Content-Type", "text/calendar; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def work(self, q):
        """The dashboard's Work tab: DDP countdown, lab log, papers, thesis chapters, Accenture checklist."""
        import ddp
        import life
        import papers
        mem, cfg = self._memory()
        mem = ddp.ensure(papers.ensure(mem))
        lab = ddp.lab_log(mem, limit=30)
        for e in lab:
            e["files"] = [{"kind": f["kind"], "name": Path(f["path"]).name} for f in e["files"]]
        out = {"countdown": [{"what": w, "day": d, "days": n} for w, d, n in ddp.countdown(cfg)],
               "lab": lab, "papers": [{k: p[k] for k in ("id", "key", "title", "year", "status", "venue")}
                                      | {"cite": papers.ieee(p)} for p in papers.papers(mem, limit=100)],
               "chapters": ddp.chapters(mem), "watch": papers.topics(mem), "joining": life.joining_list(mem, cfg),
               "certs": life.certs(mem)}
        mem.close()
        self._reply(200, {"ok": True, **out})

    def library_list(self, q):
        import library
        mem, _ = self._memory()
        rows = library.documents(library.ensure(mem))
        mem.close()
        self._reply(200, {"ok": True, "documents": rows})

    # ------------------------------------------------------------------ upload
    def upload(self):
        start = self.headers.get("X-Start-Ms", "")
        duration = self.headers.get("X-Duration-Ms", "")
        sha = self.headers.get("X-Sha256", "").lower()
        # Only digits go into the file name, so a header can never point outside the inbox.
        if not (re.fullmatch(r"\d{10,16}", start) and re.fullmatch(r"\d{1,9}", duration)
                and re.fullmatch(r"[0-9a-f]{64}", sha)):
            return self._reply(400, {"ok": False, "error": "bad chunk headers"})
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if length <= 0:
            return self._reply(400, {"ok": False, "error": "empty upload"})
        if length > MAX_BYTES:
            return self._reply(413, {"ok": False, "error": "too large"})
        if shutil.disk_usage(self.inbox).free < self.min_free + length:
            return self._reply(507, {"ok": False, "error": "low on disk space"})

        data = self.rfile.read(length)
        if len(data) != length or hashlib.sha256(data).hexdigest() != sha:
            return self._reply(400, {"ok": False, "error": "checksum mismatch"})

        name = f"{start}_{duration}.aac"
        temp = self.inbox / f".{name}.{secrets.token_hex(4)}.part"
        with open(temp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, self.inbox / name)  # atomic: the transcriber never sees half a file
        self._reply(200, {"ok": True, "sha256": sha, "stored": name})


def make_server(bind, port, token, inbox, min_free_bytes, home=None):
    inbox = Path(inbox)
    inbox.mkdir(parents=True, exist_ok=True)
    for leftover in inbox.glob(".*.part"):  # from a crash mid-write; the phone still has the chunk
        leftover.unlink()
    home = Path(home) if home else inbox.parent
    handler = type("BoundReceiver", (Receiver,), {"token": token, "inbox": inbox, "home": home,
                                                  "min_free": min_free_bytes})
    return ThreadingHTTPServer((bind, port), handler)


def main():
    home = Path(os.environ.get("JARVIS_HOME", Path.home() / "jarvis"))
    port = int(os.environ.get("JARVIS_PORT", "8770"))
    from common import SECRETS
    token_file = Path(os.environ.get("JARVIS_TOKEN_FILE", SECRETS / "token"))
    token = load_token(token_file)
    bind = os.environ.get("JARVIS_BIND") or tailscale_ip()
    if not bind:
        raise SystemExit("No Tailscale address found (is tailscale up?). Not starting: this receiver "
                         "never listens on all interfaces. Set JARVIS_BIND only if you know why.")
    min_free = int(os.environ.get("JARVIS_MIN_FREE_MB", "1500")) * 1024 * 1024
    server = make_server(bind, port, token, home / "inbox", min_free, home)
    print(f"Jarvis receiver on http://{bind}:{port}  ->  {home / 'inbox'}", file=sys.stderr)
    # The token itself is never logged (this output goes to the system journal).
    print(f"Token for the app: cat {token_file}", file=sys.stderr)
    server.serve_forever()


if __name__ == "__main__":
    main()
