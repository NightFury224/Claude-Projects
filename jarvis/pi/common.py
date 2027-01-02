"""Shared settings for the Jarvis services on the Pi.

Everything lives under JARVIS_HOME (~/jarvis):
  inbox/      chunks from the phone, waiting to be transcribed
  memos/      voice notes from Telegram or the app, always kept (you chose to record them)
  enrol/      a recording of your voice, turned into voiceprint.npy
  audio/      raw audio of kept conversations, deleted after keep_audio_days
  failed/     chunks that could not be decoded, kept for a look
  models/     the speaker-embedding model
  memory.db   transcripts, conversations, facts, notes
  config.json optional overrides of DEFAULTS below
Secrets live in ~/.config/jarvis/ (token, telegram_token, telegram_owner), mode 600.
"""
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOME = Path(os.environ.get("JARVIS_HOME", Path.home() / "jarvis"))
SECRETS = Path(os.environ.get("JARVIS_SECRETS", Path.home() / ".config" / "jarvis"))

DEFAULTS = {
    "timezone": "Asia/Kolkata",
    "keep_audio_days": 3,            # raw audio of kept conversations; transcripts are kept
    "conversation_gap_min": 3,       # silence longer than this starts a new conversation
    "keep_all_speech": True,         # keep everything the phone hears while it records (your choice, Jan
                                     # 2027: a senior briefing you is worth keeping even if you only say
                                     # "okay"). False: keep only conversations you speak in.
    "require_voiceprint": False,     # True: transcribe nothing until your voice is enrolled
    "me_threshold": 0.4,             # voice-print similarity that counts as you (CAM++: others <0.25, you ~0.74)
    "me_min_seconds": 2.0,           # with keep_all_speech off: how long you must speak for a conversation to stay
    "only_me_windows": [],           # e.g. [{"days": "Mon-Sat", "from": "09:00", "to": "15:00"}]:
                                     # inside these, only your own lines are stored (class mode)
    "threads": 3,                    # leave one core for everything else on the Pi
    "max_temp_c": 70,                # pause transcription above this
    "speaker_model": "models/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx",
    # One engine per language. Whisper small decides each piece of speech (up to language_piece_s) among
    # these keys, then the piece goes to that engine (bake-off 2, jarvis/BAKEOFF.md):
    "engines": {
        "en": {"model": "small"},    # English: faster-whisper model name or a folder under ~/jarvis
        # Hindi and Marathi: AI4Bharat IndicConformer 600M (MIT), one sherpa-onnx file per language. Fast on
        # the Pi (CTC, cost follows the speech, no 30 s window per turn) and writes Devanagari, English
        # words included. Until the files are installed it falls back to Apex, then to small.
        "hi": {"kind": "indic", "model": "models/indicconformer/indicconformer-hi.int8.onnx"},
        "mr": {"kind": "indic", "model": "models/indicconformer/indicconformer-mr.int8.onnx"},
        # The earlier Hindi/Hinglish choice, better on Hindi-English switching but ~3-6x slower:
        # "hi": {"model": "models/apex-ct2-int8", "language": "en", "per_turn": True},
    },
    "language_piece_s": 28,
    "language_bias": {"mr": 5.0},      # Whisper leans to Hindi when unsure; FLEURS Hindi never comes near x5
    "language_min_confidence": 0.5,    # below: Whisper isn't sure it's our languages, English lines must be confident
    "min_logprob": -1.3,               # English lines less confident than this are dropped
    "vad_threshold": 0.2,              # speech detector on the recording (Silero's default: 0.5); voice.speech_regions
    "vad_level_threshold": 0.5,        # ... and on the levelled recording; speech either finds is kept (0: off)
    "keep_empty_audio_days": 1,        # audio of chunks with speech but no clear line, kept this long to check why
    "indic_min_words_unsure": 4,       # Hindi/Marathi lines in pieces Whisper couldn't place need this many words
    "line_gap_s": 1.5,                 # an English line is cut where its words are further apart than this
    "keep_silent_days": 0,             # >0: keep chunks judged silent, in ~/jarvis/silent/DAY, to listen to
    "release_models_after_s": 900,     # Hindi/Marathi models unused this long are unloaded (~700 MB each)
    "llm": {"order": ["claude", "gemini"], "claude_model": "sonnet", "timeout_s": 180},
}


def config():
    cfg = json.loads(json.dumps(DEFAULTS))
    path = HOME / "config.json"
    if path.exists():
        override = json.loads(path.read_text())
        for key, value in override.items():
            if isinstance(value, dict) and isinstance(cfg.get(key), dict):
                cfg[key].update(value)
            else:
                cfg[key] = value
    return cfg


def tz(cfg=None):
    name = (cfg or config())["timezone"]
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # no tz database: India has no daylight saving, so a fixed offset is exact
        return timezone(timedelta(hours=5, minutes=30))


def now_ms():
    return int(datetime.now(timezone.utc).timestamp() * 1000)


def local(ms, cfg=None):
    return datetime.fromtimestamp(ms / 1000, tz(cfg))


def stamp(ms, cfg=None):
    """'Thu 1 Jan, 14:05' in local time."""
    d = local(ms, cfg)
    return f"{d:%a} {d.day} {d:%b}, {d:%H:%M}"


def read_secret(name):
    path = SECRETS / name
    return path.read_text().strip() if path.exists() else ""


def write_secret(name, value):
    SECRETS.mkdir(parents=True, exist_ok=True)
    path = SECRETS / name
    path.write_text(value.strip() + "\n")
    path.chmod(0o600)


def load_token(path=None):
    """The shared secret the phone and other devices send. Created on first use, readable only by you."""
    path = Path(path) if path else SECRETS / "token"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_urlsafe(32) + "\n")
        path.chmod(0o600)
    token = path.read_text().strip()
    if len(token) < 20:
        raise SystemExit(f"{path} holds too short a token; delete it to make a new one.")
    return token


def in_windows(ms, windows, cfg=None):
    """True if the local time of ms falls inside any {"days": "Mon-Fri", "from": "09:00", "to": "15:00"}."""
    if not windows:
        return False
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    d = local(ms, cfg)
    minute = d.hour * 60 + d.minute
    for w in windows:
        days = set()
        for part in w.get("days", "Mon-Sun").split(","):
            a, _, b = part.strip().partition("-")
            i, j = names.index(a[:3].title()), names.index((b or a)[:3].title())
            days.update(range(i, j + 1) if i <= j else list(range(i, 7)) + list(range(0, j + 1)))
        h1, m1 = map(int, w["from"].split(":"))
        h2, m2 = map(int, w["to"].split(":"))
        lo, hi = h1 * 60 + m1, h2 * 60 + m2
        inside = lo <= minute < hi if lo <= hi else (minute >= lo or minute < hi)
        if d.weekday() in days and inside:
            return True
    return False


def _record_usage_at_exit():
    """A one-shot job (its unit sets JARVIS_USAGE) records its own CPU, its children's (the claude CLI) and its
    peak memory in resources.db as it ends."""
    import resource
    import time as _time
    started = _time.time()

    def record():
        try:
            me, kids = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
            import resources
            resources.record_run(os.environ["JARVIS_USAGE"], _time.time() - started, me.ru_utime + me.ru_stime,
                                 kids.ru_utime + kids.ru_stime, max(me.ru_maxrss, kids.ru_maxrss) / 1024,
                                 me.ru_inblock * 512 / 1e6, me.ru_oublock * 512 / 1e6)
        except Exception:  # noqa: BLE001 - never fail a job over its own bookkeeping
            pass
    import atexit
    atexit.register(record)


if os.environ.get("JARVIS_USAGE"):
    _record_usage_at_exit()
