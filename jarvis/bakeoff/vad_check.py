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
from voice import SR, decode, loudness, speech_regions  # noqa: E402

# (name, keyword arguments for voice.speech_regions); the transcriber's default is the first
SETTINGS = [("default: 0.2 + levelled 0.5", dict(threshold=0.2, level_threshold=0.5)),
            ("recording 0.5 (Silero default)", dict(threshold=0.5)), ("recording 0.35", dict(threshold=0.35)),
            ("recording 0.2", dict(threshold=0.2)), ("recording 0.15", dict(threshold=0.15)),
            ("levelled 0.5", dict(threshold=0.5, level=True)), ("levelled 0.2", dict(threshold=0.2, level=True)),
            ("0.15 + levelled 0.5", dict(threshold=0.15, level_threshold=0.5))]


def main(argv):
    audio = decode(argv[0])
    peak, rms = loudness(audio)
    print(f"{Path(argv[0]).name}: {len(audio) / SR:.0f} s, peak {peak:.0f} dBFS, rms {rms:.0f} dBFS")
    spans = [tuple(float(x) for x in a.split("-")) for a in argv[1:]]
    for name, kw in SETTINGS:
        regs = speech_regions(audio, **kw)
        total = sum(e - s for s, e in regs)
        if spans:
            cover = [sum(max(0, min(e, b) - max(s, a)) for s, e in regs) / (b - a) for a, b in spans]
            print(f"  {name:32} {total:5.0f} s speech; spans found: " + "  ".join(f"{c:.0%}" for c in cover))
        else:
            print(f"  {name:32} {total:5.0f} s speech: " + ", ".join(f"{s:.1f}-{e:.1f}" for s, e in regs))


if __name__ == "__main__":
    main(sys.argv[1:]) if len(sys.argv) > 1 else print(__doc__)
