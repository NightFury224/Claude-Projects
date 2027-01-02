#!/usr/bin/env python3
"""Resource monitor: Pi sampling from a fake /proc and /sys, device reports, alerts, the report and the routes.

  NO_PROXY=127.0.0.1 python3 test_resources.py
"""
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ.setdefault("JARVIS_HOME", tempfile.mkdtemp())

import resources  # noqa: E402


def fake_proc(root, busy, total, rx, tx, svc_cpu_ticks):
    (root / "net").mkdir(parents=True, exist_ok=True)
    idle = total - busy
    (root / "stat").write_text(f"cpu  {busy} 0 0 {idle} 0 0 0 0 0 0\ncpu0 1 1 1 1\n")
    (root / "loadavg").write_text("0.52 0.40 0.30 1/200 999\n")
    (root / "meminfo").write_text("MemTotal:        8000000 kB\nMemFree:          500000 kB\nMemAvailable:    4000000 kB\n"
                                  "SwapTotal:       2000000 kB\nSwapFree:        1500000 kB\n")
    (root / "net" / "dev").write_text(
        "Inter-|   Receive\n face |bytes packets\n"
        f"    lo: 999 1 0 0 0 0 0 0 999 1 0 0 0 0 0 0\n"
        f"tailscale0: {rx} 10 0 0 0 0 0 0 {tx} 10 0 0 0 0 0 0\n"
        f"  wlan0: {rx * 2} 10 0 0 0 0 0 0 {tx * 2} 10 0 0 0 0 0 0\n")
    pid = root / "4242"
    pid.mkdir(exist_ok=True)
    fields = ["S"] + ["0"] * 10 + [str(svc_cpu_ticks), "0"] + ["0"] * 10
    (pid / "stat").write_text("4242 (python) " + " ".join(fields) + "\n")
    (pid / "status").write_text("Name: python\nVmRSS:\t  512000 kB\nVmSwap:\t   10240 kB\n")
    (pid / "io").write_text("read_bytes: 1000000\nwrite_bytes: 2000000\n")


class PiSampleTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = Path(self.dir.name)
        self.db = resources.db(d / "resources.db")
        self.proc, self.sys, self.home = d / "proc", d / "sys", d / "jarvis"
        (self.sys / "class" / "thermal" / "thermal_zone0").mkdir(parents=True)
        (self.sys / "class" / "thermal" / "thermal_zone0" / "temp").write_text("61234\n")
        (self.home / "audio" / "2027-01-02").mkdir(parents=True)
        (self.home / "audio" / "2027-01-02" / "a.aac").write_bytes(b"x" * 2_000_000)
        (self.home / "inbox").mkdir()
        (self.home / "inbox" / "1.aac").write_bytes(b"x")
        (self.home / "memory.db").write_bytes(b"x" * 3_000_000)
        self.vc = lambda *a: {"get_throttled": "throttled=0x50005", "pmic_read_adc": "EXT5V_V volt(24)=4.81234567V",
                              "measure_clock": "frequency(0)=500000000"}[a[0]]
        self.show = lambda unit, prop: ("4242" if unit == "jarvis-transcriber" else "0") if prop == "MainPID" else ""

    def tearDown(self):
        self.db.close()
        self.dir.cleanup()

    def sample(self, at, busy, total, rx, tx, ticks):
        fake_proc(self.proc, busy, total, rx, tx, ticks)
        return resources.sample_pi(self.db, self.home, self.proc, self.sys, self.vc, self.show, at=at)

    def test_two_rounds_give_levels_and_amounts(self):
        first = self.sample(1_000_000, 1000, 10000, 5_000_000, 1_000_000, 100)
        self.assertNotIn("cpu_pct", first)                       # needs a previous round
        self.assertAlmostEqual(first["temp_c"], 61.2, places=1)
        self.assertAlmostEqual(first["ram_used_mb"], (8000000 - 4000000) / 1024, places=0)
        self.assertAlmostEqual(first["swap_used_mb"], 500000 / 1024, places=0)
        self.assertEqual((first["under_voltage_now"], first["throttled_now"], first["under_voltage_since_boot"]), (1, 1, 1))
        self.assertAlmostEqual(first["input_v"], 4.81, places=2)
        self.assertEqual(first["gpu_v3d_mhz"], 500)
        self.assertAlmostEqual(first["size_audio_mb"], 2.0, places=1)
        self.assertAlmostEqual(first["size_databases_mb"], 3.0, places=1)
        self.assertEqual(first["inbox_waiting"], 1)
        self.assertAlmostEqual(first["svc_transcriber_ram_mb"], 500, places=0)
        second = self.sample(1_300_000, 1600, 11000, 7_000_000, 1_500_000, 100 + 300 * os.sysconf("SC_CLK_TCK") // 100)
        self.assertAlmostEqual(second["cpu_pct"], 60.0, places=1)
        self.assertAlmostEqual(second["d_net_tailscale_rx_mb"], 2.0, places=3)
        self.assertAlmostEqual(second["d_net_tailscale_tx_mb"], 0.5, places=3)
        self.assertAlmostEqual(second["d_net_all_rx_mb"], 6.0, places=3)          # tailscale0 + wlan0, not lo
        self.assertAlmostEqual(second["d_svc_transcriber_cpu_s"], 3.0, places=1)
        self.assertNotIn("svc_server_ram_mb", second)                             # not running
        third = self.sample(1_600_000, 1700, 11100, 100, 100, 100)                  # a reboot: counters reset
        self.assertNotIn("d_net_tailscale_rx_mb", third)
        self.assertNotIn("d_svc_transcriber_cpu_s", third)

    def test_cgroup_accounting_is_preferred(self):
        cg = Path(self.dir.name) / "cgroup" / "user.slice" / "app.slice" / "jarvis-transcriber.service"
        cg.mkdir(parents=True)
        (cg / "cpu.stat").write_text("usage_usec 12500000\nuser_usec 10000000\n")
        (cg / "memory.current").write_text("900000000\n")
        (cg / "memory.swap.current").write_text("0\n")
        (cg / "io.stat").write_text("179:0 rbytes=3000000 wbytes=4000000 rios=1 wios=1\n")
        show = lambda unit, prop: {"MainPID": "4242", "ControlGroup": "/user.slice/app.slice/jarvis-transcriber.service"}[prop]
        s = resources.service("jarvis-transcriber", self.proc, Path(self.dir.name) / "cgroup", show)
        self.assertEqual(s, {"cpu_s": 12.5, "ram_mb": 900.0, "swap_mb": 0.0, "read_mb": 3.0, "write_mb": 4.0})

    def test_alerts_once_in_six_hours(self):
        v = {"under_voltage_now": 1, "input_v": 4.7, "temp_c": 82, "disk_free_gb": 1.5, "ram_avail_mb": 200,
             "swap_used_mb": 1900, "swap_total_mb": 2000, "inbox_waiting": 30}
        texts = resources.alerts(self.db, v, {"battery_pct": 9, "charging": 0}, at=10_000_000)
        self.assertEqual(len(texts), 6)
        self.assertIn("27 W", texts[0])
        self.assertEqual(resources.alerts(self.db, v, None, at=10_000_000 + 3600_000), [])
        self.assertEqual(len(resources.alerts(self.db, v, None, at=10_000_000 + 7 * 3600_000)), 5)
        self.assertEqual(resources.alerts(self.db, {"temp_c": 60, "disk_free_gb": 10}, None, at=10_000_000), [])


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "resources.db"

    def tearDown(self):
        self.dir.cleanup()

    def test_devices_jobs_models_and_the_text(self):
        now = resources.now_ms()
        conn = resources.db(self.path)
        resources.store(conn, "pi", {"cpu_pct": 20, "ram_used_mb": 3000, "ram_total_mb": 8000, "temp_c": 55,
                                     "disk_free_gb": 6.5, "svc_transcriber_ram_mb": 2700, "d_svc_transcriber_cpu_s": 600,
                                     "d_net_tailscale_rx_mb": 12, "d_net_tailscale_tx_mb": 1, "size_audio_mb": 800,
                                     "size_models_mb": 2500}, now - 600_000)
        resources.store(conn, "pi", {"cpu_pct": 80, "ram_used_mb": 3500, "temp_c": 70, "d_svc_transcriber_cpu_s": 300,
                                     "d_net_tailscale_rx_mb": 8, "d_net_tailscale_tx_mb": 1}, now - 300_000)
        conn.close()
        n = resources.ingest_device({"device": "phone", "samples": [
            {"ts": now - 3 * 3600_000, "battery_pct": 80, "charging": 0, "d_cpu_s": 60, "d_wifi_mb": 10, "pss_mb": 90},
            {"ts": now - 2 * 3600_000, "battery_pct": 76, "charging": 0, "d_cpu_s": 60, "d_wifi_mb": 10, "d_mobile_mb": 1},
            {"ts": now - 1 * 3600_000, "battery_pct": 72, "charging": 0, "d_cpu_s": 60, "d_rec_s": 3600, "storage_mb": 40},
            {"ts": now, "battery_pct": 90, "charging": 1, "evil key!": 5, "name": "x"}]}, self.path)
        self.assertEqual(n, 4)
        resources.ingest_device({"device": "pendant", "samples": [{"battery_mv": 3900, "free_heap_kb": 180}]}, self.path)
        with self.assertRaises(ValueError):
            resources.ingest_device({"device": "toaster", "samples": []}, self.path)
        resources.record_run("jarvis-notes", 40, 3.0, 57.0, 380, path=self.path)
        resources.record_call("claude", 12.5, 20_000, 900, True, 50.0, path=self.path)
        resources.record_call("claude", 180, 20_000, 0, False, path=self.path)
        resources.record_traffic({"/upload": [5_000_000, 100, 3]}, path=self.path)
        rep = resources.report(24, self.path)
        pi = rep["devices"]["pi"]
        self.assertEqual(pi["cpu_pct"], {"latest": 80, "peak": 80, "low": 20, "avg": 50})
        self.assertEqual(pi["d_svc_transcriber_cpu_s"], 900)
        phone = rep["devices"]["phone"]
        self.assertAlmostEqual(phone["battery_drain_pct_per_h"], 4.0)             # 8% over 2 h unplugged
        self.assertEqual(phone["d_cpu_s"], 180)
        self.assertNotIn("evil key!", phone)
        self.assertEqual(rep["jobs"][0]["unit"], "jarvis-notes")
        self.assertEqual(rep["models"][0]["calls"], 2)
        self.assertEqual(rep["models"][0]["failed"], 1)
        self.assertAlmostEqual(rep["traffic"][0]["in_mb"], 5.0)
        text = "\n".join(resources.lines(rep))
        for want in ("CPU 50% average, 80% peak", "transcriber 15.0 CPU-min, 2700 MB peak", "20 MB in", "models 2.5 GB",
                     "GPU: not used", "jarvis-notes x1 1.0 CPU-min", "claude 2", "1 failed",
                     "Phone: battery 90%, fell 4.0%/h unplugged", "Jarvis CPU 3.0 min", "recorded 1.0 h",
                     "Pendant: battery 3.90 V"):
            self.assertIn(want, text)

    def test_tests_never_write_the_real_file(self):
        self.assertTrue(resources._testing(None))
        resources.record_call("claude", 1, 1, 1, True)        # silently skipped under unittest
        self.assertFalse((Path(os.environ["JARVIS_HOME"]) / "resources.db").exists())


class RoutesTest(unittest.TestCase):
    def test_device_reports_and_the_report_route(self):
        import receiver
        d = Path(tempfile.mkdtemp())
        resources.DB = d / "resources.db"
        srv = receiver.make_server("127.0.0.1", 0, "t" * 32, d / "inbox", 0, home=d)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            def call(path, body=None):
                req = urllib.request.Request(base + path, data=json.dumps(body).encode() if body is not None else None,
                                             headers={"Authorization": "Bearer " + "t" * 32, "Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    return json.load(r)
            self.assertEqual(call("/device", {"device": "laptop", "samples": [{"cpu_pct": 3, "ram_mb": 120}]})["stored"], 1)
            out = call("/resources?hours=6")
            self.assertIn("laptop", out["report"]["devices"])
            self.assertTrue(any(l.startswith("Laptop:") for l in out["lines"]))
        finally:
            srv.shutdown()
            resources.DB = resources.HOME / "resources.db"


if __name__ == "__main__":
    unittest.main()
