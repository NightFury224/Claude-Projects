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


class ResourcesTest(unittest.TestCase):
    def test_sample_reports_own_use_battery_and_amounts(self):
        T = lambda u, s: SimpleNamespace(user=u, system=s)
        class Proc:
            def __init__(self, cpu, rss, kids=()):
                self.cpu, self.rss, self.kids = cpu, rss, kids
            def children(self, recursive=True):
                return list(self.kids)
            def cpu_times(self):
                return T(self.cpu, 1.0)
            def memory_info(self):
                return SimpleNamespace(rss=self.rss)
        procs = [Proc(10.0, 100e6, [Proc(4.0, 50e6)])]
        fake = SimpleNamespace(Process=lambda: procs[0], cpu_percent=lambda interval=None: 12.0, cpu_count=lambda: 4,
                               virtual_memory=lambda: SimpleNamespace(percent=55.0),
                               sensors_battery=lambda: SimpleNamespace(percent=81, power_plugged=False))
        stats = {}
        first = L.sample(stats, fake, now=1000.0, gpu=3.5)
        self.assertEqual((first["ram_mb"], first["children"], first["battery_pct"], first["charging"], first["gpu_pct"]),
                         (150.0, 1, 81.0, 0, 3.5))
        self.assertNotIn("d_cpu_s", first)
        procs[0] = Proc(40.0, 120e6)          # the child ended; 25 s more CPU over 300 s on 4 cores
        L.NET["bytes"] += 2_000_000
        second = L.sample(stats, fake, now=1300.0)
        self.assertAlmostEqual(second["d_cpu_s"], 41.0 - 16.0)
        self.assertAlmostEqual(second["cpu_pct"], 100 * 25 / 300 / 4)
        self.assertAlmostEqual(second["d_net_mb"], 2.0)
        self.assertNotIn("gpu_pct", second)
        if L.sys.platform != "win32":
            self.assertIsNone(L.gpu_percent(1))


if __name__ == "__main__":
    unittest.main(verbosity=1)
