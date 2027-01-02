#!/usr/bin/env python3
"""Which speech-detector setting finds your quiet (pocket) speech? Run on a kept chunk where you know when
you spoke, and pick vad_threshold from what it shows.

  ~/jarvis/venv/bin/python vad_check.py ~/jarvis/audio/DAY/CHUNK.aac [FROM-TO ...]
    FROM-TO: seconds into the chunk where speech was (e.g. 205-225); with them it reports how much of each
    span each setting found; without them it lists what each setting found.
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for p in (HERE.parent / "pi", Path.home() / "jarvis"):
    if (p / "voice.py").exists():
        sys.path.insert(0, str(p))
        break
from faster_whisper.vad import VadOptions, get_speech_timestamps  # noqa: E402
from voice import SR, agc, decode, levelled, loudness  # noqa: E402

SETTINGS = [("raw audio, 0.5", None, 0.5), ("whole-chunk level, 0.5", levelled, 0.5), ("per-window level, 0.5", agc, 0.5),
            ("per-window level, 0.4", agc, 0.4), ("per-window level, 0.35", agc, 0.35), ("per-window level, 0.3", agc, 0.3)]


def regions(audio, fn, threshold):
    a = fn(audio) if fn else audio
    return [(s["start"] / SR, s["end"] / SR) for s in
            get_speech_timestamps(a, VadOptions(min_silence_duration_ms=500, threshold=threshold))]


def main(argv):
    audio = decode(argv[0])
    peak, rms = loudness(audio)
    print(f"{Path(argv[0]).name}: {len(audio) / SR:.0f} s, peak {peak:.0f} dBFS, rms {rms:.0f} dBFS")
    spans = [tuple(float(x) for x in a.split("-")) for a in argv[1:]]
    for name, fn, th in SETTINGS:
        regs = regions(audio, fn, th)
        total = sum(e - s for s, e in regs)
        if spans:
            cover = [sum(max(0, min(e, b) - max(s, a)) for s, e in regs) / (b - a) for a, b in spans]
            print(f"  {name:24} {total:5.0f} s speech; spans found: " + "  ".join(f"{c:.0%}" for c in cover))
        else:
            print(f"  {name:24} {total:5.0f} s speech: " + ", ".join(f"{s:.1f}-{e:.1f}" for s, e in regs))


if __name__ == "__main__":
    main(sys.argv[1:]) if len(sys.argv) > 1 else print(__doc__)
