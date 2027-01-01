"""Tests for the Telegram bot and the approval hook, against a fake Telegram API (nothing is sent to
Telegram). Run: NO_PROXY=127.0.0.1 python3 test_telegram.py"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).parent
OWNER, STRANGER = 111, 999


class FakeTelegram(BaseHTTPRequestHandler):
    updates, sent, calls = [], [], []

    def log_message(self, *a):
        pass

    def _json(self, result):
        body = json.dumps({"ok": True, "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # file download
        body = b"OggS-fake-voice"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        method = self.path.rsplit("/", 1)[-1]
        params = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        FakeTelegram.calls.append((method, params))
        if method == "getUpdates":
            out = [u for u in FakeTelegram.updates if u["update_id"] >= params.get("offset", 0)]
            return self._json(out)
        if method == "sendMessage":
            FakeTelegram.sent.append(params)
            return self._json({"message_id": len(FakeTelegram.sent), "chat": {"id": params["chat_id"]},
                               "text": params["text"]})
        if method == "getFile":
            return self._json({"file_path": "voice/file_1.oga"})
        return self._json(True)


def msg(uid, text=None, chat_type="private", **extra):
    m = {"message_id": 1, "from": {"id": uid}, "chat": {"id": uid, "type": chat_type}, **extra}
    if text is not None:
        m["text"] = text
    return m


class BotTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.home, self.secrets = Path(self.dir.name) / "jarvis", Path(self.dir.name) / "secrets"
        os.environ["JARVIS_HOME"], os.environ["JARVIS_SECRETS"] = str(self.home), str(self.secrets)
        for mod in ("common", "memory", "telegram_bot", "ask"):
            sys.modules.pop(mod, None)
        import telegram_bot
        import ask
        self.tb, self.ask = telegram_bot, ask
        FakeTelegram.updates, FakeTelegram.sent, FakeTelegram.calls = [], [], []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeTelegram)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        api = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.bot = telegram_bot.Bot(telegram_bot.Telegram("123:abc", api), home=self.home)
        self.n = 0

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.dir.cleanup()

    def deliver(self, **update):
        self.n += 1
        FakeTelegram.updates.append({"update_id": self.n, **update})
        self.bot.poll(timeout=0)

    def last_text(self):
        return FakeTelegram.sent[-1]["text"] if FakeTelegram.sent else None

    def pair(self):
        code = (self.secrets / "telegram_pair_code").read_text().strip()
        self.deliver(message=msg(OWNER, f"/pair {code}"))

    def test_pairing_and_strangers(self):
        self.deliver(message=msg(STRANGER, "hello"))
        self.deliver(message=msg(STRANGER, "/pair WRONGCODE"))
        self.assertEqual(FakeTelegram.sent, [])                   # strangers get nothing
        self.pair()
        self.assertIn("Paired", self.last_text())
        self.assertEqual((self.secrets / "telegram_owner").read_text().strip(), str(OWNER))
        self.assertFalse((self.secrets / "telegram_pair_code").exists())
        before = len(FakeTelegram.sent)
        self.deliver(message=msg(STRANGER, "what did I say yesterday?"))
        self.deliver(message=msg(OWNER, "/help", chat_type="group"))   # not in a group either
        self.assertEqual(len(FakeTelegram.sent), before)

    def test_remember_search_and_ask(self):
        self.pair()
        self.deliver(message=msg(OWNER, "/remember Passport renewal is due in March"))
        self.assertEqual(self.last_text(), "Saved.")
        self.deliver(message=msg(OWNER, "/search passport"))
        self.assertIn("Passport renewal", self.last_text())
        self.ask.complete = lambda prompt, cfg=None: '{"answer": "In March.", "cited": []}'
        self.deliver(message=msg(OWNER, "When is my passport renewal due?"))
        for _ in range(50):                                        # answered on a thread
            if self.last_text() and self.last_text().startswith("In March"):
                break
            time.sleep(0.1)
        self.assertTrue(self.last_text().startswith("In March"))

    def test_voice_memo_is_saved_then_read_back(self):
        self.pair()
        self.deliver(message=msg(OWNER, voice={"file_id": "F1", "duration": 3}))
        memos = list((self.home / "memos").glob("*_telegram.ogg"))
        self.assertEqual(len(memos), 1)
        self.assertEqual(memos[0].read_bytes(), b"OggS-fake-voice")
        (self.home / "memos" / "done").mkdir()
        (self.home / "memos" / "done" / f"{memos[0].stem}.json").write_text(json.dumps({"text": "buy milk"}))
        self.bot.check_memos()
        self.assertEqual(self.last_text(), "Saved your voice note: buy milk")

    def test_forget_asks_first_and_only_owner_can_confirm(self):
        self.pair()
        self.deliver(message=msg(OWNER, "/remember something private"))
        self.deliver(message=msg(OWNER, "/forget 10"))
        self.assertIn("Delete everything from the last 10 minutes", self.last_text())
        cb = {"id": "q1", "data": "fg:10", "message": {"chat": {"id": OWNER}, "message_id": 5, "text": "?"}}
        self.deliver(callback_query={**cb, "from": {"id": STRANGER}})
        self.deliver(message=msg(OWNER, "/search private"))
        self.assertIn("something private", self.last_text())      # a stranger's tap did nothing
        self.deliver(callback_query={**cb, "from": {"id": OWNER}})
        self.deliver(message=msg(OWNER, "/search private"))
        self.assertEqual(self.last_text(), "Nothing matches.")

    def run_hook(self, event):
        env = {**os.environ, "JARVIS_HOME": str(self.home), "JARVIS_APPROVAL_WAIT": "8"}
        return subprocess.Popen([sys.executable, str(HERE / "approve_hook.py")], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True, env=env)

    def test_approval_round_trip(self):
        self.pair()
        (self.home / "approvals" / ".bot_alive").touch()
        event = {"hook_event_name": "PermissionRequest", "cwd": "/home/u/jaf", "tool_name": "Bash",
                 "tool_input": {"command": "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123456789' "
                                           "https://ntfy.sh/mySecretTopic123 -d hi", "description": "Send alert"}}
        for choice, expected in (("allow", "allow"), ("deny", "deny")):
            proc = self.run_hook(event)
            proc.stdin.write(json.dumps(event))
            proc.stdin.close()
            for _ in range(50):
                if list((self.home / "approvals").glob("*.json")):
                    break
                time.sleep(0.1)
            self.bot.check_approvals()
            sent = FakeTelegram.sent[-1]
            self.assertIn("The chat in jaf wants to use Bash", sent["text"])
            self.assertNotIn("abcdefghijklmnop", sent["text"])      # secrets never leave the Pi
            self.assertNotIn("mySecretTopic", sent["text"])
            data = sent["reply_markup"]["inline_keyboard"][0][0 if choice == "allow" else 1]["callback_data"]
            self.deliver(callback_query={"id": "q", "data": data, "from": {"id": OWNER},
                                         "message": {"chat": {"id": OWNER}, "message_id": 9, "text": sent["text"]}})
            out = json.loads(proc.stdout.read())
            proc.wait(timeout=10)
            self.assertEqual(out["hookSpecificOutput"]["decision"]["behavior"], expected)
            self.assertEqual(list((self.home / "approvals").glob("*.json")), [])

    def test_hook_steps_aside_when_bot_is_down_or_silent(self):
        event = {"hook_event_name": "PermissionRequest", "tool_name": "Bash", "tool_input": {"command": "ls"}}
        proc = self.run_hook(event)                                 # no heartbeat: bot not running
        out, _ = proc.communicate(json.dumps(event), timeout=10)
        self.assertEqual(out.strip(), "")
        (self.home / "approvals").mkdir(parents=True, exist_ok=True)
        (self.home / "approvals" / ".bot_alive").touch()
        start = time.time()
        proc = self.run_hook(event)                                 # bot up, nobody answers
        out, _ = proc.communicate(json.dumps(event), timeout=20)
        self.assertEqual(out.strip(), "")                           # no decision: the normal prompt decides
        self.assertGreaterEqual(time.time() - start, 7)


if __name__ == "__main__":
    unittest.main(verbosity=1)
