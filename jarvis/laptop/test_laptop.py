"""Tests for the laptop companion's parts that don't need Windows. Run: python3 test_laptop.py"""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ["APPDATA"] = tempfile.mkdtemp()
import jarvis_laptop as L  # noqa: E402


class LaptopTest(unittest.TestCase):
    def test_never_reads_money_or_passwords(self):
        for app, title in (("KeePassXC", "Database"), ("chrome", "HDFC Bank NetBanking"), ("msedge", "InPrivate - Edge"),
                           ("PhonePe", "Home"), ("firefox", "Zerodha Kite"), ("chrome", "Enter OTP")):
            self.assertTrue(L.excluded(app, title), (app, title))
        self.assertFalse(L.excluded("Code", "main.tex - thesis - Visual Studio Code"))
        self.assertTrue(L.excluded("Code", "salary.xlsx - Excel", ["salary"]))

    def test_tasks_only_in_allowed_folders(self):
        folder = tempfile.mkdtemp()
        cfg = {**L.DEFAULTS, "folders": {"thesis": folder}}
        self.assertFalse(L.run_task(cfg, {"folder": "docs", "task": "x"})[0])
        L.find_claude = lambda: "claude"
        seen = []

        def runner(args, **kw):
            seen.append((args, kw))
            return SimpleNamespace(returncode=0, stdout="Renumbered the figures.", stderr="")
        ok, result = L.run_task(cfg, {"folder": "thesis", "task": "renumber figures"}, runner)
        self.assertTrue(ok)
        self.assertEqual(result, "Renumbered the figures.")
        args, kw = seen[0]
        self.assertEqual(args[args.index("--allowedTools") + 1], "Read(*),Edit(*),Write(*),Glob(*),Grep(*)")   # no shell
        self.assertEqual(kw["cwd"], folder)
        self.assertIn("renumber figures", kw["input"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
