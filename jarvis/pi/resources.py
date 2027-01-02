#!/usr/bin/env python3
"""What Jarvis costs each device: CPU, memory, storage, data, battery, temperature and power.

Every 5 minutes (jarvis-resources.timer) the Pi samples itself: the whole Pi (CPU, RAM, swap, SD card, temperature,
throttling and under-voltage, input voltage, network over Tailscale) and each long-running Jarvis service (CPU,
memory, swap, disk reads and writes). One-shot jobs (notes, briefs, hands, reflection, research) record their own CPU
and peak memory when they finish (common.py, JARVIS_USAGE), model calls their time and size (llm.py), and the server
the data each route moved (receiver.py). The phone, laptop and wearables send their own samples to POST /device.

Samples live in ~/jarvis/resources.db for 30 days. Keys starting "d_" are amounts since the previous sample (summed
in reports); the rest are levels (latest, peak). GPU: Jarvis runs no GPU work on the Pi (no GPU compute is used by
any of its models); the VideoCore clock is recorded only to show that.

  resources.py sample        one round (the timer runs this)
  resources.py report [H]    the last H hours (default 24), as text
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from common import HOME, config, now_ms

DB = HOME / "resources.db"
KEEP_DAYS = 30
LONG_RUNNING = ("jarvis-server", "jarvis-transcriber", "jarvis-telegram", "jarvis-desk")
FOLDERS = ("audio", "inbox", "pending", "silent", "memos", "photos", "library", "models", "venv")
ALERT_EVERY_MS = 6 * 3600_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS samples(ts INTEGER, device TEXT, key TEXT, value REAL);
CREATE INDEX IF NOT EXISTS samples_dk ON samples(device, key, ts);
CREATE TABLE IF NOT EXISTS runs(ts INTEGER, unit TEXT, wall_s REAL, cpu_s REAL, child_cpu_s REAL, max_rss_mb REAL,
  read_mb REAL, write_mb REAL);
CREATE TABLE IF NOT EXISTS calls(ts INTEGER, provider TEXT, seconds REAL, chars_in INTEGER, chars_out INTEGER,
  ok INTEGER, cpu_s REAL);
CREATE TABLE IF NOT EXISTS traffic(ts INTEGER, path TEXT, bytes_in INTEGER, bytes_out INTEGER, requests INTEGER);
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS alerts(kind TEXT PRIMARY KEY, ts INTEGER, text TEXT);
"""


def db(path=None):
    conn = sqlite3.connect(str(path or DB), timeout=15)
    conn.executescript(SCHEMA)
    return conn


def _get_state(conn, key, default=None):
    row = conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _set_state(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, json.dumps(value)))


def _read(path, default=""):
    try:
        return Path(path).read_text()
    except OSError:
        return default


def _run(args, timeout=10):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


# ---------------------------------------------------------------------- the Pi itself
def cpu_ticks(proc=Path("/proc")):
    """(busy, total) CPU ticks since boot, all cores."""
    parts = _read(proc / "stat").split("\n", 1)[0].split()
    if len(parts) < 5 or parts[0] != "cpu":
        return None
    vals = [int(x) for x in parts[1:]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return sum(vals) - idle, sum(vals)


def meminfo(proc=Path("/proc")):
    info = {}
    for line in _read(proc / "meminfo").splitlines():
        name, _, rest = line.partition(":")
        if rest.strip():
            info[name] = int(rest.split()[0]) / 1024          # kB -> MB
    if "MemTotal" not in info:
        return {}
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    return {"ram_total_mb": info["MemTotal"], "ram_used_mb": info["MemTotal"] - avail, "ram_avail_mb": avail,
            "swap_used_mb": info.get("SwapTotal", 0) - info.get("SwapFree", 0), "swap_total_mb": info.get("SwapTotal", 0)}


def throttle_flags(text):
    """vcgencmd get_throttled -> which power/heat limits are on now or happened since boot."""
    m = re.search(r"0x([0-9a-fA-F]+)", text or "")
    if not m:
        return {}
    v = int(m.group(1), 16)
    return {"under_voltage_now": int(bool(v & 0x1)), "freq_capped_now": int(bool(v & 0x2)),
            "throttled_now": int(bool(v & 0x4)), "soft_temp_limit_now": int(bool(v & 0x8)),
            "under_voltage_since_boot": int(bool(v & 0x10000)), "throttled_since_boot": int(bool(v & 0x40000))}


def net_bytes(proc=Path("/proc")):
    """{interface: (rx, tx)} bytes since boot."""
    out = {}
    for line in _read(proc / "net" / "dev").splitlines()[2:]:
        name, _, rest = line.partition(":")
        f = rest.split()
        if len(f) >= 9:
            out[name.strip()] = (int(f[0]), int(f[8]))
    return out


def folder_mb(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total / 1e6


def service(unit, proc=Path("/proc"), cgroup_root=Path("/sys/fs/cgroup"), show=None):
    """CPU seconds (cumulative), memory, swap and disk I/O of a running user service, from its cgroup (all its
    processes, the claude CLI it starts included) or else its main process."""
    show = show or (lambda u, prop: _run(["systemctl", "--user", "show", "-p", prop, "--value", f"{u}.service"]))
    pid = int(show(unit, "MainPID") or 0)
    if pid <= 0:
        return None
    cg = show(unit, "ControlGroup")
    base = cgroup_root / cg.lstrip("/") if cg else None
    out = {}
    if base and (base / "cpu.stat").exists():
        stat = dict(line.split() for line in _read(base / "cpu.stat").splitlines() if len(line.split()) == 2)
        out["cpu_s"] = int(stat.get("usage_usec", 0)) / 1e6
        cur = _read(base / "memory.current").strip()
        if cur.isdigit():
            out["ram_mb"] = int(cur) / 1e6
        swap = _read(base / "memory.swap.current").strip()
        if swap.isdigit():
            out["swap_mb"] = int(swap) / 1e6
        rb = wb = 0
        for line in _read(base / "io.stat").splitlines():
            kv = dict(x.split("=", 1) for x in line.split()[1:] if "=" in x)
            rb += int(kv.get("rbytes", 0))
            wb += int(kv.get("wbytes", 0))
        out["read_mb"], out["write_mb"] = rb / 1e6, wb / 1e6
    if "cpu_s" not in out:   # no cgroup accounting: the main process alone
        fields = _read(proc / str(pid) / "stat").rsplit(")", 1)[-1].split()
        if len(fields) > 13:
            out["cpu_s"] = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
        status = _read(proc / str(pid) / "status")
        for key, name in (("VmRSS", "ram_mb"), ("VmSwap", "swap_mb")):
            m = re.search(rf"^{key}:\s+(\d+)", status, re.M)
            if m:
                out[name] = int(m.group(1)) / 1024
        io = dict(line.split(": ") for line in _read(proc / str(pid) / "io").splitlines() if ": " in line)
        if io:
            out["read_mb"], out["write_mb"] = int(io.get("read_bytes", 0)) / 1e6, int(io.get("write_bytes", 0)) / 1e6
    return out


def sample_pi(conn, home=HOME, proc=Path("/proc"), sys_root=Path("/sys"), vcgencmd=None, show=None, at=None):
    """One round of Pi measurements, stored. Returns {key: value}."""
    at = at or now_ms()
    vc = vcgencmd or (lambda *args: _run(["vcgencmd", *args]))
    last_at = _get_state(conn, "pi_at")
    elapsed = (at - last_at) / 1000 if last_at and at > last_at else None
    v = {}
    ticks = cpu_ticks(proc)
    prev = _get_state(conn, "pi_ticks")
    if ticks and prev and ticks[1] > prev[1]:
        v["cpu_pct"] = 100 * (ticks[0] - prev[0]) / (ticks[1] - prev[1])
    if ticks:
        _set_state(conn, "pi_ticks", ticks)
    load = _read(proc / "loadavg").split()
    if load:
        v["load1"] = float(load[0])
    v.update(meminfo(proc))
    t = _read(sys_root / "class" / "thermal" / "thermal_zone0" / "temp").strip()
    if t.lstrip("-").isdigit():
        v["temp_c"] = int(t) / 1000
    f = _read(sys_root / "devices" / "system" / "cpu" / "cpu0" / "cpufreq" / "scaling_cur_freq").strip()
    if f.isdigit():
        v["cpu_mhz"] = int(f) / 1000
    v.update(throttle_flags(vc("get_throttled")))
    m = re.search(r"EXT5V_V volt\(\d+\)=([\d.]+)V", vc("pmic_read_adc", "EXT5V_V"))
    if m:
        v["input_v"] = float(m.group(1))
    m = re.search(r"=(\d+)", vc("measure_clock", "v3d"))
    if m:
        v["gpu_v3d_mhz"] = int(m.group(1)) / 1e6
    try:
        du = shutil.disk_usage(home)
        v["disk_free_gb"], v["disk_used_pct"] = du.free / 1e9, 100 * du.used / du.total
    except OSError:
        pass
    for name in FOLDERS:
        if (Path(home) / name).exists():
            v[f"size_{name}_mb"] = folder_mb(Path(home) / name)
    dbs = sum((Path(home) / f).stat().st_size for f in os.listdir(home) if f.endswith((".db", ".db-wal"))) \
        if Path(home).exists() else 0
    v["size_databases_mb"] = dbs / 1e6
    v["inbox_waiting"] = len(list((Path(home) / "inbox").glob("*.aac"))) if (Path(home) / "inbox").exists() else 0
    nets = net_bytes(proc)
    prev_net = _get_state(conn, "pi_net") or {}
    for name, key in (("tailscale0", "tailscale"), ("*", "all")):
        if name != "*" and name not in nets:
            continue
        rx = sum(r for n, (r, _) in nets.items() if n != "lo") if name == "*" else nets.get(name, (0, 0))[0]
        tx = sum(t for n, (_, t) in nets.items() if n != "lo") if name == "*" else nets.get(name, (0, 0))[1]
        if key in prev_net and rx >= prev_net[key][0] and tx >= prev_net[key][1]:   # a reboot resets the counters
            v[f"d_net_{key}_rx_mb"] = (rx - prev_net[key][0]) / 1e6
            v[f"d_net_{key}_tx_mb"] = (tx - prev_net[key][1]) / 1e6
        prev_net[key] = (rx, tx)
    _set_state(conn, "pi_net", prev_net)
    prev_svc = _get_state(conn, "pi_services") or {}
    for unit in LONG_RUNNING:
        s = service(unit, proc, show=show)
        if not s:
            continue
        short = unit.replace("jarvis-", "")
        for k in ("ram_mb", "swap_mb"):
            if k in s:
                v[f"svc_{short}_{k}"] = s[k]
        if "cpu_s" in s:
            before = prev_svc.get(short, {}).get("cpu_s")
            if before is not None and s["cpu_s"] >= before:
                v[f"d_svc_{short}_cpu_s"] = s["cpu_s"] - before
                if elapsed:
                    v[f"svc_{short}_cpu_pct"] = 100 * (s["cpu_s"] - before) / elapsed / (os.cpu_count() or 4)
            for k in ("read_mb", "write_mb"):
                b = prev_svc.get(short, {}).get(k)
                if k in s and b is not None and s[k] >= b:
                    v[f"d_svc_{short}_{k}"] = s[k] - b
        prev_svc[short] = s
    _set_state(conn, "pi_services", prev_svc)
    _set_state(conn, "pi_at", at)
    store(conn, "pi", v, at)
    return v


def store(conn, device, values, at=None):
    at = at or now_ms()
    with conn:
        conn.executemany("INSERT INTO samples VALUES (?, ?, ?, ?)",
                         [(at, device, k, float(x)) for k, x in values.items() if isinstance(x, (int, float))])


# ---------------------------------------------------------------------- recorded by other parts of Jarvis
def _testing(path):
    """Test runs (on the Pi too) never write into the real resources.db."""
    return path is None and "unittest" in sys.modules


def record_run(unit, wall_s, cpu_s, child_cpu_s, max_rss_mb, read_mb=0.0, write_mb=0.0, path=None):
    if _testing(path):
        return
    conn = db(path)
    with conn:
        conn.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?)",
                     (now_ms(), unit, wall_s, cpu_s, child_cpu_s, max_rss_mb, read_mb, write_mb))
    conn.close()


def record_call(provider, seconds, chars_in, chars_out, ok, cpu_s=0.0, path=None):
    if _testing(path):
        return
    conn = db(path)
    with conn:
        conn.execute("INSERT INTO calls VALUES (?,?,?,?,?,?,?)",
                     (now_ms(), provider, seconds, chars_in, chars_out, int(bool(ok)), cpu_s))
    conn.close()


def record_traffic(counts, path=None):
    """counts: {route: [bytes_in, bytes_out, requests]} since the last flush."""
    if not counts or _testing(path):
        return
    conn = db(path)
    with conn:
        conn.executemany("INSERT INTO traffic VALUES (?,?,?,?,?)",
                         [(now_ms(), p, c[0], c[1], c[2]) for p, c in counts.items()])
    conn.close()


DEVICES = ("phone", "laptop", "pendant", "glasses")


def ingest_device(payload, path=None):
    """POST /device: {"device": "phone", "samples": [{"ts": ms, key: number, ...}, ...]}. Returns how many."""
    device = str(payload.get("device", "")).lower()
    if device not in DEVICES:
        raise ValueError(f"device must be one of {', '.join(DEVICES)}")
    conn = db(path)
    n = 0
    for s in (payload.get("samples") or [])[:500]:
        at = int(s.get("ts") or now_ms())
        values = {k: x for k, x in s.items() if k != "ts" and isinstance(x, (int, float)) and re.fullmatch(r"[a-z0-9_]{1,40}", k)}
        store(conn, device, values, at)
        n += 1
    conn.close()
    return n


# ---------------------------------------------------------------------- reports
def _series(conn, device, key, since):
    return conn.execute("SELECT ts, value FROM samples WHERE device=? AND key=? AND ts>=? ORDER BY ts",
                        (device, key, since)).fetchall()


def _keys(conn, device, since):
    return [r[0] for r in conn.execute("SELECT DISTINCT key FROM samples WHERE device=? AND ts>=?", (device, since))]


def summarise(conn, device, since):
    """{key: {"latest", "peak", "low", "avg"}} for levels, {key: total} for "d_" amounts."""
    out = {}
    for key in _keys(conn, device, since):
        vals = [v for _, v in _series(conn, device, key, since)]
        if not vals:
            continue
        if key.startswith("d_"):
            out[key] = sum(vals)
        else:
            out[key] = {"latest": vals[-1], "peak": max(vals), "low": min(vals), "avg": sum(vals) / len(vals)}
    return out


def battery_drain(conn, device, since):
    """% per hour the battery fell while unplugged (the whole device, all apps), or None."""
    level = _series(conn, device, "battery_pct", since)
    charging = dict(_series(conn, device, "charging", since))
    fell, hours = 0.0, 0.0
    for (t0, a), (t1, b) in zip(level, level[1:]):
        if charging.get(t0, 0) or charging.get(t1, 0) or t1 - t0 > 3 * 3600_000:
            continue
        fell += max(0.0, a - b)
        hours += (t1 - t0) / 3600_000
    return fell / hours if hours >= 0.5 else None


def report(hours=24, path=None):
    conn = db(path)
    since = now_ms() - int(hours * 3600_000)
    rep = {"hours": hours, "devices": {d: summarise(conn, d, since) for d in ("pi",) + DEVICES}}
    rep["devices"] = {d: s for d, s in rep["devices"].items() if s}
    for d in ("phone", "laptop"):
        if d in rep["devices"]:
            rep["devices"][d]["battery_drain_pct_per_h"] = battery_drain(conn, d, since)
    rep["jobs"] = [dict(zip(("unit", "runs", "cpu_s", "child_cpu_s", "peak_mb", "wall_s"), r)) for r in conn.execute(
        "SELECT unit, COUNT(*), SUM(cpu_s), SUM(child_cpu_s), MAX(max_rss_mb), SUM(wall_s) FROM runs WHERE ts>=? "
        "GROUP BY unit ORDER BY SUM(cpu_s) + SUM(child_cpu_s) DESC", (since,))]
    rep["models"] = [dict(zip(("provider", "calls", "seconds", "chars_in", "chars_out", "failed"), r)) for r in conn.execute(
        "SELECT provider, COUNT(*), SUM(seconds), SUM(chars_in), SUM(chars_out), SUM(1 - ok) FROM calls WHERE ts>=? "
        "GROUP BY provider", (since,))]
    rep["traffic"] = [dict(zip(("path", "in_mb", "out_mb", "requests"), r)) for r in conn.execute(
        "SELECT path, SUM(bytes_in) / 1e6, SUM(bytes_out) / 1e6, SUM(requests) FROM traffic WHERE ts>=? GROUP BY path "
        "ORDER BY SUM(bytes_in) + SUM(bytes_out) DESC", (since,))]
    conn.close()
    return rep


def _f(x, unit="", digits=0):
    return "?" if x is None else f"{x:.{digits}f}{unit}"


def lines(rep):
    """A short plain-text account, for Telegram and the evening brief."""
    out = [f"Resources, last {rep['hours']:g} h:"]
    pi = rep["devices"].get("pi", {})
    g = lambda k, f="latest": (pi.get(k) or {}).get(f) if isinstance(pi.get(k), dict) else None   # noqa: E731
    if pi:
        out.append(f"Pi: CPU {_f(g('cpu_pct', 'avg'), '%')} average, {_f(g('cpu_pct', 'peak'), '%')} peak; RAM "
                   f"{_f(g('ram_used_mb', 'peak'), ' MB')} peak of {_f(g('ram_total_mb'), ' MB')}, swap "
                   f"{_f(g('swap_used_mb', 'peak'), ' MB')} peak; {_f(g('temp_c', 'peak'), ' °C', 0)} hottest; SD card "
                   f"{_f(g('disk_free_gb'), ' GB', 1)} free.")
        power = []
        if g("under_voltage_now", "peak"):
            power.append("under-voltage seen (the power supply dipped)")
        if g("throttled_now", "peak"):
            power.append("CPU throttled")
        if g("input_v", "low") is not None:
            power.append(f"input {g('input_v', 'low'):.2f} V lowest")
        if power:
            out.append("Power: " + ", ".join(power) + ".")
        svcs = sorted({k.split("_")[1] for k in pi if k.startswith("svc_")})
        parts = []
        for s in svcs:
            cpu = pi.get(f"d_svc_{s}_cpu_s")
            ram = (pi.get(f"svc_{s}_ram_mb") or {}).get("peak")
            parts.append(f"{s} {_f(cpu / 60 if cpu is not None else None, ' CPU-min', 1)}, {_f(ram, ' MB')} peak")
        if parts:
            out.append("Services: " + "; ".join(parts) + ".")
        rx, tx = pi.get("d_net_tailscale_rx_mb"), pi.get("d_net_tailscale_tx_mb")
        if rx is not None:
            out.append(f"Data over Tailscale: {rx:.0f} MB in, {tx:.0f} MB out.")
        sizes = {k[5:-3]: (pi[k] or {}).get("latest") for k in pi if k.startswith("size_")}
        if sizes:
            out.append("Jarvis on the SD card: " + ", ".join(f"{k} {v / 1000:.1f} GB" if v >= 1000 else f"{k} {v:.0f} MB"
                                                             for k, v in sorted(sizes.items(), key=lambda kv: -kv[1]) if v))
        out.append("GPU: not used by Jarvis.")
    if rep["jobs"]:
        out.append("Jobs: " + "; ".join(f"{j['unit']} x{j['runs']} {((j['cpu_s'] or 0) + (j['child_cpu_s'] or 0)) / 60:.1f} "
                                       f"CPU-min, {j['peak_mb'] or 0:.0f} MB peak" for j in rep["jobs"][:6]) + ".")
    if rep["models"]:
        out.append("Model calls: " + "; ".join(f"{m['provider']} {m['calls']} ({m['seconds'] or 0:.0f} s, "
                                              f"{(m['chars_in'] or 0) / 1000:.0f}k chars in"
                                              + (f", {m['failed']} failed" if m["failed"] else "") + ")"
                                              for m in rep["models"]) + ".")
    for d in ("phone", "laptop"):
        s = rep["devices"].get(d)
        if not s:
            continue
        lv = lambda k, f="latest": (s.get(k) or {}).get(f) if isinstance(s.get(k), dict) else None   # noqa: E731
        bits = []
        if lv("battery_pct") is not None:
            bits.append(f"battery {lv('battery_pct'):.0f}%")
        if s.get("battery_drain_pct_per_h") is not None:
            bits.append(f"fell {s['battery_drain_pct_per_h']:.1f}%/h unplugged (all apps)")
        if s.get("d_cpu_s") is not None:
            bits.append(f"Jarvis CPU {s['d_cpu_s'] / 60:.1f} min")
        if lv("pss_mb", "peak") is not None:
            bits.append(f"memory {lv('pss_mb', 'peak'):.0f} MB peak")
        if lv("ram_mb", "peak") is not None:
            bits.append(f"memory {lv('ram_mb', 'peak'):.0f} MB peak")
        data = [f"{s[k]:.0f} MB {name}" for k, name in (("d_wifi_mb", "Wi-Fi"), ("d_mobile_mb", "mobile"),
                                                        ("d_net_mb", "sent and received")) if s.get(k)]
        if data:
            bits.append("data " + ", ".join(data))
        if lv("storage_mb") is not None:
            bits.append(f"storage {lv('storage_mb'):.0f} MB")
        if s.get("d_rec_s"):
            bits.append(f"recorded {s['d_rec_s'] / 3600:.1f} h")
        if lv("gpu_pct", "peak") is not None:
            bits.append(f"GPU {lv('gpu_pct', 'peak'):.0f}% peak")
        out.append(f"{d.title()}: " + ", ".join(bits) + ".")
    for d in ("pendant", "glasses"):
        s = rep["devices"].get(d)
        if s:
            mv = (s.get("battery_mv") or {}).get("latest") if isinstance(s.get("battery_mv"), dict) else None
            heap = (s.get("free_heap_kb") or {}).get("low") if isinstance(s.get("free_heap_kb"), dict) else None
            out.append(f"{d.title()}: battery {f'{mv / 1000:.2f} V' if mv else 'not wired'}, free memory "
                       f"{_f(heap, ' kB')} lowest.")
    return out


# ---------------------------------------------------------------------- alerts
def alerts(conn, v, phone=None, at=None):
    """Problems worth a Telegram message, each at most once in 6 hours. Returns the texts to send."""
    at = at or now_ms()
    found = []
    if v.get("under_voltage_now") or (v.get("under_voltage_since_boot") and not _get_state(conn, "uv_seen")):
        found.append(("power", "The Pi's power supply dipped (under-voltage)"
                      + (f"; input {v['input_v']:.2f} V" if v.get("input_v") else "")
                      + ". Under load it can reset the Pi; the official 27 W supply fixes this."))
        _set_state(conn, "uv_seen", 1)
    if v.get("temp_c", 0) >= 80:
        found.append(("heat", f"The Pi is at {v['temp_c']:.0f} °C; the transcriber pauses above its limit."))
    if v.get("disk_free_gb") is not None and v["disk_free_gb"] < 2:
        found.append(("disk", f"Only {v['disk_free_gb']:.1f} GB free on the Pi's SD card. Kept audio "
                              f"(keep_audio_days) and photos are the big folders."))
    if v.get("ram_avail_mb") is not None and v["ram_avail_mb"] < 300 and v.get("swap_used_mb", 0) > 0.8 * max(1, v.get("swap_total_mb", 1)):
        found.append(("memory", f"The Pi is short of memory: {v['ram_avail_mb']:.0f} MB free, swap nearly full."))
    if v.get("inbox_waiting", 0) > 24:
        found.append(("backlog", f"{v['inbox_waiting']:.0f} recordings wait to be transcribed (about "
                                 f"{v['inbox_waiting'] * 5 / 60:.0f} h behind)."))
    if phone and phone.get("battery_pct") is not None and phone["battery_pct"] < 15 and not phone.get("charging"):
        found.append(("phone_battery", f"Your phone is at {phone['battery_pct']:.0f}% and Jarvis is still recording."))
    out = []
    with conn:
        for kind, text in found:
            row = conn.execute("SELECT ts FROM alerts WHERE kind=?", (kind,)).fetchone()
            if row and at - row[0] < ALERT_EVERY_MS:
                continue
            conn.execute("INSERT OR REPLACE INTO alerts VALUES (?, ?, ?)", (kind, at, text))
            out.append(text)
    return out


def latest(conn, device):
    row = conn.execute("SELECT MAX(ts) FROM samples WHERE device=?", (device,)).fetchone()
    if not row or row[0] is None:
        return {}
    return {k: v for k, v in conn.execute("SELECT key, value FROM samples WHERE device=? AND ts=?", (device, row[0]))}


def prune(conn, at=None):
    cut = (at or now_ms()) - KEEP_DAYS * 86_400_000
    with conn:
        for table in ("samples", "runs", "calls", "traffic"):
            conn.execute(f"DELETE FROM {table} WHERE ts < ?", (cut,))


def sample_and_alert(send=None):
    conn = db()
    v = sample_pi(conn)
    phone = latest(conn, "phone")
    if phone and now_ms() - conn.execute("SELECT MAX(ts) FROM samples WHERE device='phone'").fetchone()[0] > 1800_000:
        phone = None          # an old sample says nothing about now
    for text in alerts(conn, v, phone):
        try:
            (send or _send)(text)
        except Exception:  # noqa: BLE001 - the next round tries again
            pass
    prune(conn)
    conn.close()
    return v


def _send(text):
    import brief
    brief.send(text)


def main(argv):
    if argv and argv[0] == "sample":
        v = sample_and_alert()
        print(f"{len(v)} values")
    elif argv and argv[0] == "report":
        print("\n".join(lines(report(float(argv[1]) if len(argv) > 1 else 24))))
    else:
        print(__doc__)


if __name__ == "__main__":
    config()
    main(sys.argv[1:])
