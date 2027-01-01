#!/usr/bin/env python3
"""Jarvis audio receiver for the Pi.

Stores the audio chunks the Jarvis phone app uploads in ~/jarvis/inbox, for the transcriber to pick up.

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


class Receiver(BaseHTTPRequestHandler):
    server_version = "jarvis-receiver/1"
    # Set per server in make_server().
    token = ""
    inbox = Path()
    min_free = 0

    def log_message(self, fmt, *args):  # one compact line per request on stderr (journalctl)
        sys.stderr.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {self.client_address[0]} {fmt % args}\n")

    def _reply(self, code, payload):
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
        self._reply(401, {"ok": False, "error": "bad token"})
        return False

    def do_GET(self):
        if self.path != "/health":
            return self._reply(404, {"ok": False, "error": "not found"})
        if not self._authorised():
            return
        free = shutil.disk_usage(self.inbox).free
        waiting = sum(1 for _ in self.inbox.glob("*.aac"))
        self._reply(200, {"ok": True, "free_mb": free // (1024 * 1024), "inbox": waiting})

    def do_POST(self):
        if self.path != "/upload":
            return self._reply(404, {"ok": False, "error": "not found"})
        if not self._authorised():
            return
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


def make_server(bind, port, token, inbox, min_free_bytes):
    inbox = Path(inbox)
    inbox.mkdir(parents=True, exist_ok=True)
    for leftover in inbox.glob(".*.part"):  # from a crash mid-write; the phone still has the chunk
        leftover.unlink()
    handler = type("BoundReceiver", (Receiver,), {"token": token, "inbox": inbox, "min_free": min_free_bytes})
    return ThreadingHTTPServer((bind, port), handler)


def main():
    home = Path(os.environ.get("JARVIS_HOME", Path.home() / "jarvis"))
    port = int(os.environ.get("JARVIS_PORT", "8770"))
    token_file = Path(os.environ.get("JARVIS_TOKEN_FILE", Path.home() / ".config" / "jarvis" / "token"))
    token = load_token(token_file)
    bind = os.environ.get("JARVIS_BIND") or tailscale_ip()
    if not bind:
        raise SystemExit("No Tailscale address found (is tailscale up?). Not starting: this receiver "
                         "never listens on all interfaces. Set JARVIS_BIND only if you know why.")
    min_free = int(os.environ.get("JARVIS_MIN_FREE_MB", "1500")) * 1024 * 1024
    server = make_server(bind, port, token, home / "inbox", min_free)
    print(f"Jarvis receiver on http://{bind}:{port}  ->  {home / 'inbox'}", file=sys.stderr)
    # The token itself is never logged (this output goes to the system journal).
    print(f"Token for the app: cat {token_file}", file=sys.stderr)
    server.serve_forever()


if __name__ == "__main__":
    main()
