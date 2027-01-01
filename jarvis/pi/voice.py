"""Audio helpers: decoding, speech detection and the "me or someone else" voice print.

The voice print is the average speaker embedding of a recording of you (about 30 s of speech).
Each 2-second window of speech is compared with it; windows at or above the threshold are you.
"""
import subprocess
from pathlib import Path

import numpy as np

SR = 16000
WINDOW_S = 2.0      # length of one voice-print comparison
MIN_WINDOW_S = 0.8  # shorter scraps of speech are too short to judge


def decode(path):
    """Any audio file -> 16 kHz mono float32 via ffmpeg."""
    raw = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path), "-ac", "1",
                          "-ar", str(SR), "-f", "f32le", "pipe:1"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32).copy()


def speech_regions(audio, min_silence_ms=500):
    """[(start_s, end_s)] where someone is speaking (Silero VAD, as bundled with faster-whisper)."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    stamps = get_speech_timestamps(audio, VadOptions(min_silence_duration_ms=min_silence_ms))
    return [(s["start"] / SR, s["end"] / SR) for s in stamps]


def windows(regions, size=WINDOW_S, min_size=MIN_WINDOW_S):
    """Split speech regions into comparison windows."""
    out = []
    for start, end in regions:
        t = start
        while end - t >= min_size:
            out.append((t, min(t + size, end)))
            t += size
    return out


class VoicePrint:
    def __init__(self, model_path, threads=2):
        import sherpa_onnx
        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(model_path), num_threads=threads)
        if not cfg.validate():
            raise SystemExit(f"Speaker model not usable: {model_path}")
        self.extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        self.me = None

    def embed(self, samples):
        stream = self.extractor.create_stream()
        stream.accept_waveform(SR, samples)
        stream.input_finished()
        v = np.array(self.extractor.compute(stream), dtype=np.float32)
        return v / (np.linalg.norm(v) + 1e-9)

    def enrol(self, audio):
        """Build the voice print from a recording of you. Needs at least 10 s of speech."""
        wins = windows(speech_regions(audio), size=3.0, min_size=1.5)
        if sum(e - s for s, e in wins) < 10:
            raise ValueError("Need at least 10 seconds of speech to learn your voice; record a bit longer.")
        vs = np.stack([self.embed(audio[int(s * SR):int(e * SR)]) for s, e in wins])
        mean = vs.mean(axis=0)
        return mean / (np.linalg.norm(mean) + 1e-9)

    def load(self, path):
        path = Path(path)
        self.me = np.load(path) if path.exists() else None
        return self.me is not None

    def score(self, samples):
        return float(np.dot(self.embed(samples), self.me))

    def label_windows(self, audio, regions):
        """[(start_s, end_s, score)] for each speech window."""
        return [(s, e, self.score(audio[int(s * SR):int(e * SR)])) for s, e in windows(regions)]


def speaker_for(seg_start, seg_end, scored, threshold):
    """'me' if most of a transcript line's speech is in windows that match you, else 'other'."""
    me = other = 0.0
    for s, e, score in scored:
        overlap = min(seg_end, e) - max(seg_start, s)
        if overlap > 0:
            if score >= threshold:
                me += overlap
            else:
                other += overlap
    if me == other == 0:
        return "?"
    return "me" if me >= other else "other"
