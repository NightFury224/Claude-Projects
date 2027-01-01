"""Tests for the Pi receiver: run with  python3 -m unittest test_receiver  (no installs needed)."""
import hashlib
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import receiver

TOKEN = "t" * 40


class ReceiverTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.inbox = Path(self.dir.name) / "inbox"
        self.server = receiver.make_server("127.0.0.1", 0, TOKEN, self.inbox, min_free_bytes=0)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.dir.cleanup()

    def call(self, path, data=None, token=TOKEN, **headers):
        request = urllib.request.Request(self.url + path, data=data, method="POST" if data is not None else "GET")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        for key, value in headers.items():
            request.add_header(key.replace("_", "-"), value)
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def upload(self, data, start="1767290000000", duration="300000", sha=None, **kw):
        return self.call("/upload", data, X_Start_Ms=start, X_Duration_Ms=duration,
                         X_Sha256=sha or hashlib.sha256(data).hexdigest(), **kw)

    def test_health_needs_the_token(self):
        self.assertEqual(self.call("/health", token="")[0], 401)
        self.assertEqual(self.call("/health", token="wrong" * 8)[0], 401)
        code, body = self.call("/health")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertIn("free_mb", body)

    def test_upload_is_stored_and_echoes_the_checksum(self):
        data = b"\xff\xf1" + bytes(range(256)) * 40
        code, body = self.upload(data)
        self.assertEqual(code, 200)
        self.assertEqual(body["sha256"], hashlib.sha256(data).hexdigest())
        stored = self.inbox / "1767290000000_300000.aac"
        self.assertEqual(stored.read_bytes(), data)
        self.assertEqual(list(self.inbox.glob(".*.part")), [])  # no temp files left behind

    def test_the_same_chunk_twice_is_harmless(self):
        data = b"audio" * 500
        self.assertEqual(self.upload(data)[0], 200)
        self.assertEqual(self.upload(data)[0], 200)  # a retry after a lost reply
        self.assertEqual(len(list(self.inbox.glob("*.aac"))), 1)

    def test_upload_without_token_is_refused_and_not_stored(self):
        self.assertEqual(self.upload(b"audio" * 500, token="")[0], 401)
        self.assertEqual(list(self.inbox.glob("*")), [])

    def test_checksum_mismatch_is_refused(self):
        code, _ = self.upload(b"audio" * 500, sha="0" * 64)
        self.assertEqual(code, 400)
        self.assertEqual(list(self.inbox.glob("*")), [])

    def test_headers_cannot_escape_the_inbox(self):
        for start in ("../../etc/passwd", "1767290000000/../x", "abc", ""):
            self.assertEqual(self.upload(b"audio" * 500, start=start)[0], 400, start)
        self.assertEqual(self.upload(b"audio" * 500, duration="../1")[0], 400)
        self.assertEqual(list(self.inbox.glob("*")), [])

    def test_low_disk_is_refused_with_507(self):
        self.server.RequestHandlerClass.min_free = 10 ** 18  # "needs" an exabyte free
        self.assertEqual(self.upload(b"audio" * 500)[0], 507)
        self.assertEqual(list(self.inbox.glob("*")), [])

    def test_unknown_paths_404(self):
        self.assertEqual(self.call("/nope")[0], 404)

    def test_token_file_is_created_private(self):
        path = Path(self.dir.name) / "cfg" / "token"
        token = receiver.load_token(path)
        self.assertGreaterEqual(len(token), 40)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(receiver.load_token(path), token)  # stable across restarts

    def test_leftover_part_files_are_cleaned_on_start(self):
        self.inbox.mkdir(exist_ok=True)
        (self.inbox / ".1_1.aac.abcd.part").write_bytes(b"half")
        receiver.make_server("127.0.0.1", 0, TOKEN, self.inbox, 0).server_close()
        self.assertEqual(list(self.inbox.glob(".*.part")), [])


if __name__ == "__main__":
    unittest.main()
