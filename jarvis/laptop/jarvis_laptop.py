"""Jarvis laptop companion (Windows tray app).

1. Laptop hands: tasks you approved on Telegram (/laptop FOLDER: TASK, then Allow) run with Claude Code on
   this laptop, in a folder you listed in the settings, with file tools only (Read, Edit, Write, Glob, Grep;
   no shell), and what it did goes back to your Telegram.
2. Screen memory (off until you turn it on in the tray menu): every 30 s the text of the window you're using
   is read with Windows' own OCR and goes onto your Jarvis timeline. Password managers, banking and UPI
   apps, private browser windows and anything you add to "exclude" are never read; nothing is read while
   you're away from the keyboard.

Settings: %APPDATA%\\JarvisLaptop\\config.json (tray menu -> Settings). It talks only to your Pi, over Tailscale.
"""
import ctypes
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

APP = Path(os.environ.get("APPDATA", Path.home())) / "JarvisLaptop"
CONFIG = APP / "config.json"
DEFAULTS = {
    "pi": "http://pi5.tail6fb6c6.ts.net:8770",
    "token": "",
    "folders": {"example": "C:\\Users\\you\\Documents\\project"},
    "screen_memory": False,
    "exclude": [],
    "claude_token": "",
}
NEVER_READ = re.compile(
    r"keepass|bitwarden|1password|lastpass|dashlane|enpass|password|passwort|credential|"
    r"\bbank|netbanking|net banking|hdfc|icici|\bsbi\b|axis bank|kotak|yes bank|paytm|phonepe|google pay|\bgpay\b|bhim|"
    r"\bupi\b|zerodha|groww|upstox|demat|incognito|inprivate|private browsing|otp", re.I)
TOOLS = "Read,Edit,Write,Glob,Grep"
ALLOW = "Read(*),Edit(*),Write(*),Glob(*),Grep(*)"
IDLE_S = 300


def log(*parts):
    APP.mkdir(parents=True, exist_ok=True)
    with open(APP / "jarvis-laptop.log", "a", encoding="utf-8") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(p) for p in parts) + "\n")


def load_config():
    APP.mkdir(parents=True, exist_ok=True)
    if not CONFIG.exists():
        CONFIG.write_text(json.dumps(DEFAULTS, indent=2))
    cfg = {**DEFAULTS, **json.loads(CONFIG.read_text(encoding="utf-8"))}
    return cfg


def save_config(cfg):
    CONFIG.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


NET = {"bytes": 0}     # data this companion sent and received (for the resource monitor)


def pi(cfg, path, body=None, timeout=30):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(cfg["pi"].rstrip("/") + path, data=data,
                                 headers={"Authorization": f"Bearer {cfg['token']}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    NET["bytes"] += len(raw) + len(data or b"") + 400        # 400: headers, roughly
    return json.loads(raw)


# ------------------------------------------------------------------ laptop hands
def find_claude():
    import shutil
    found = shutil.which("claude")
    if found:
        return found
    home = Path.home()
    for c in (home / ".local" / "bin" / "claude.exe", Path(os.environ.get("APPDATA", home)) / "npm" / "claude.cmd"):
        if c.exists():
            return str(c)
    return None


def run_task(cfg, task, runner=subprocess.run):
    """One approved task, in its allowed folder. Returns (ok, result text)."""
    folder = (cfg.get("folders") or {}).get(task.get("folder", ""))
    if not folder or not Path(folder).is_dir():
        return False, f"'{task.get('folder')}' isn't a folder you allowed (tray menu -> Settings -> folders)."
    program = find_claude()
    if not program:
        return False, "Claude Code isn't installed on the laptop."
    prompt = (f"In this folder, do this task: {task.get('task', '')}\n\nMake the smallest change that does it. You have "
              f"no shell. End with 3 lines: what you changed, how to check it, anything left undone.")
    env = {**os.environ, **({"CLAUDE_CODE_OAUTH_TOKEN": cfg["claude_token"]} if cfg.get("claude_token") else {})}
    try:
        p = runner([program, "-p", "--tools", TOOLS, "--allowedTools", ALLOW, "--max-turns", "60", "--output-format", "text",
                    "--no-session-persistence"], input=prompt, capture_output=True, text=True, encoding="utf-8",
                   errors="replace", cwd=folder, env=env, timeout=2400,
                   creationflags=0x08000000 if sys.platform == "win32" else 0)
    except subprocess.TimeoutExpired:
        return False, "took over 40 minutes"
    out = (p.stdout or "").strip()
    if p.returncode != 0 or not out:
        return False, (p.stderr or out or f"exit {p.returncode}").strip()[:1500]
    stat = ""
    if (Path(folder) / ".git").exists():
        g = runner(["git", "-C", folder, "diff", "--stat"], capture_output=True, text=True,
                   creationflags=0x08000000 if sys.platform == "win32" else 0)
        stat = (g.stdout or "").strip()[-1200:]
    return True, (out[-2500:] + (f"\n\n{stat}" if stat else ""))


def tasks_loop(state):
    while not state["quit"]:
        cfg = load_config()
        if cfg["token"] and not state["paused"]:
            try:
                for t in pi(cfg, "/laptop/tasks").get("tasks", []):
                    log("task", t.get("id"), t.get("folder"))
                    ok, result = run_task(cfg, t)
                    pi(cfg, "/laptop/tasks/ack", {"id": t["id"], "ok": ok, "result": result})
            except Exception as e:  # noqa: BLE001 - the Pi may be off or Tailscale down; try again later
                log("tasks:", e)
        time.sleep(20)


# ------------------------------------------------------------------ screen memory
def excluded(app, title, extra=()):
    text = f"{app} {title}"
    return bool(NEVER_READ.search(text)) or any(x and x.lower() in text.lower() for x in extra)


def idle_seconds():
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
    info = LASTINPUTINFO()
    info.cbSize = ctypes.sizeof(info)
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info))
    return (ctypes.windll.kernel32.GetTickCount() - info.dwTime) / 1000


def foreground():
    """(app name, window title, (left, top, right, bottom)) of the window in use."""
    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    n = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(n + 1)
    user32.GetWindowTextW(hwnd, buf, n + 1)
    pid = ctypes.c_ulong()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    app = ""
    h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid.value)   # PROCESS_QUERY_LIMITED_INFORMATION
    if h:
        size = ctypes.c_ulong(520)
        path = ctypes.create_unicode_buffer(520)
        if ctypes.windll.kernel32.QueryFullProcessImageNameW(h, 0, path, ctypes.byref(size)):
            app = Path(path.value).stem
        ctypes.windll.kernel32.CloseHandle(h)

    class RECT(ctypes.Structure):
        _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]
    rect = RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return app, buf.value, (rect.l, rect.t, rect.r, rect.b)


def ocr(box):
    import asyncio

    import mss
    from PIL import Image

    with mss.mss() as s:
        l, t, r, b = box
        shot = s.grab({"left": l, "top": t, "width": max(1, r - l), "height": max(1, b - t)})
        image = Image.frombytes("RGB", shot.size, shot.rgb)

    async def run():
        from winrt.windows.graphics.imaging import BitmapAlphaMode, BitmapPixelFormat, SoftwareBitmap
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.storage.streams import DataWriter
        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            return ""
        rr, gg, bb = image.split()
        bgra = Image.merge("RGBA", (bb, gg, rr, Image.new("L", image.size, 255)))
        w = DataWriter()
        w.write_bytes(bgra.tobytes())
        bmp = SoftwareBitmap.create_copy_from_buffer(w.detach_buffer(), BitmapPixelFormat.BGRA8, image.width,
                                                     image.height, BitmapAlphaMode.PREMULTIPLIED)
        result = await engine.recognize_async(bmp)
        return "\n".join(line.text for line in result.lines)
    return asyncio.run(run())


def screen_loop(state):
    buffer, last = [], {}
    while not state["quit"]:
        cfg = load_config()
        try:
            if cfg.get("screen_memory") and not state["paused"] and idle_seconds() < IDLE_S:
                app, title, box = foreground()
                key = f"{app}|{title}"
                if title and not excluded(app, title, cfg.get("exclude") or []) and time.time() - last.get(key, 0) > 300:
                    last[key] = time.time()
                    text = ocr(box)[:2000]
                    buffer.append({"ts_ms": int(time.time() * 1000), "app": app[:80], "window": title[:200], "text": text})
            if buffer and cfg["token"] and (len(buffer) >= 4 or time.time() - state.get("sent", 0) > 120):
                pi(cfg, "/laptop", {"events": buffer})
                buffer, state["sent"] = [], time.time()
        except Exception as e:  # noqa: BLE001 - keep what we have and try again
            log("screen:", e)
            buffer = buffer[-500:]
        time.sleep(30)


# ------------------------------------------------------------------ resource monitor
def gpu_percent(pid, runner=subprocess.run):
    """This process's share of the GPU (all engines), from Windows' own counters; None where unavailable."""
    if sys.platform != "win32":
        return None
    cmd = (f"(Get-Counter '\\GPU Engine(pid_{pid}_*)\\Utilization Percentage' -ErrorAction SilentlyContinue)"
           ".CounterSamples | Measure-Object -Property CookedValue -Sum | ForEach-Object { $_.Sum }")
    try:
        out = runner(["powershell", "-NoProfile", "-Command", cmd], capture_output=True, text=True, timeout=30,
                     creationflags=0x08000000).stdout.strip()
        return float(out) if out else 0.0
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def sample(stats, psutil, now=None, gpu=None):
    """One resource sample of the companion (and its running children, e.g. a code task) and the laptop's battery.
    "d_" keys are amounts since the last sample. stats carries the previous counters between calls."""
    now = now or time.time()
    me = psutil.Process()
    procs = [me] + me.children(recursive=True)
    cpu = ram = 0.0
    for p in procs:
        try:
            t = p.cpu_times()
            cpu += t.user + t.system
            ram += p.memory_info().rss
        except Exception:  # noqa: BLE001 - a child that just ended
            pass
    s = {"ts": int(now * 1000), "ram_mb": ram / 1e6, "cpu_pct_laptop": psutil.cpu_percent(interval=None),
         "ram_used_pct_laptop": psutil.virtual_memory().percent, "children": len(procs) - 1}
    if "cpu" in stats and cpu >= stats["cpu"] and now > stats["at"]:
        s["d_cpu_s"] = cpu - stats["cpu"]
        s["cpu_pct"] = 100 * (cpu - stats["cpu"]) / (now - stats["at"]) / (psutil.cpu_count() or 1)
    if "net" in stats:
        s["d_net_mb"] = (NET["bytes"] - stats["net"]) / 1e6
    battery = psutil.sensors_battery() if hasattr(psutil, "sensors_battery") else None
    if battery is not None:
        s["battery_pct"], s["charging"] = float(battery.percent), int(bool(battery.power_plugged))
    if gpu is not None:
        s["gpu_pct"] = gpu
    s["storage_mb"] = sum(f.stat().st_size for f in APP.rglob("*") if f.is_file()) / 1e6 if APP.exists() else 0.0
    stats.update(cpu=cpu, at=now, net=NET["bytes"])
    return s


def stats_loop(state):
    """Every 5 minutes: what the companion costs this laptop, sent to the Pi's resource monitor (POST /device)."""
    try:
        import psutil
    except ImportError:
        log("stats: psutil missing; no resource reports")
        return
    stats, queue, n = {}, [], 0
    while not state["quit"]:
        cfg = load_config()
        try:
            gpu = gpu_percent(os.getpid()) if n % 3 == 0 else None     # the counter query itself costs a second
            queue.append(sample(stats, psutil, gpu=gpu))
            queue = queue[-100:]
            if cfg["token"]:
                pi(cfg, "/device", {"device": "laptop", "samples": queue})
                queue = []
        except Exception as e:  # noqa: BLE001 - the Pi may be off; the samples wait
            log("stats:", e)
        n += 1
        for _ in range(30):
            if state["quit"]:
                return
            time.sleep(10)


# ------------------------------------------------------------------ tray
def main():
    import pystray
    from PIL import Image, ImageDraw

    state = {"quit": False, "paused": False}
    img = Image.new("RGB", (64, 64), (30, 30, 46))
    ImageDraw.Draw(img).ellipse((14, 14, 50, 50), fill=(120, 160, 255))

    def toggle_screen(icon, item):
        cfg = load_config()
        cfg["screen_memory"] = not cfg.get("screen_memory")
        save_config(cfg)

    def toggle_pause(icon, item):
        state["paused"] = not state["paused"]

    def settings(icon, item):
        os.startfile(str(CONFIG))  # noqa: S606 - opens the settings file in Notepad

    def quit_app(icon, item):
        state["quit"] = True
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Screen memory", toggle_screen, checked=lambda item: bool(load_config().get("screen_memory"))),
        pystray.MenuItem("Pause everything", toggle_pause, checked=lambda item: state["paused"]),
        pystray.MenuItem("Settings", settings),
        pystray.MenuItem("Quit", quit_app))
    for loop in (tasks_loop, screen_loop, stats_loop):
        threading.Thread(target=loop, args=(state,), daemon=True).start()
    load_config()
    pystray.Icon("Jarvis", img, "Jarvis laptop", menu).run()


if __name__ == "__main__":
    try:
        main()
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
        raise
