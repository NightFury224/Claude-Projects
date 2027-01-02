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


def loudness(audio):
    """(peak dBFS, rms dBFS): to tell a quiet pocket recording from a silent one."""
    import numpy as np
    if len(audio) == 0:
        return -120.0, -120.0
    peak = float(np.max(np.abs(audio)))
    rms = float(np.sqrt(np.mean(np.square(audio, dtype=np.float64))))
    return 20 * np.log10(max(peak, 1e-6)), 20 * np.log10(max(rms, 1e-6))


def levelled(audio, target_peak=0.5, max_gain=8.0):
    """Quiet audio (the phone in a pocket) brought up to a normal level, for the speech detector only."""
    import numpy as np
    peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
    if peak <= 0 or peak >= target_peak:
        return audio
    return (audio * min(target_peak / peak, max_gain)).astype(np.float32)


def agc(audio, window_s=0.5, target_rms=0.05, max_gain=10.0):
    """Automatic gain, half a second at a time: quiet stretches (the phone in a pocket, someone across the room)
    are brought up to a normal level (up to 20 dB), loud ones are left alone. Unlike one gain for the whole
    chunk, a quiet sentence next to a loud one still gets lifted. Returns new audio; never clips."""
    import numpy as np
    n = int(SR * window_s)
    if len(audio) < n:
        return levelled(audio)
    frames = len(audio) // n
    block = np.abs(audio[:frames * n].reshape(frames, n))
    rms = np.sqrt(np.mean(np.square(block, dtype=np.float64), axis=1))
    gain = np.clip(target_rms / np.maximum(rms, 1e-5), 1.0, max_gain)
    g = np.pad(gain, 1, mode="edge")
    gain = np.minimum(np.minimum(g[:-2], g[1:-1]), g[2:])     # a window never gets more lift than its neighbours
    ceiling = np.maximum(1.0, 0.99 / np.maximum(block.max(axis=1), 1e-9))           # each window's own limit
    centres = (np.arange(frames) + 0.5) * n
    idx = np.minimum(np.arange(len(audio)) // n, frames - 1)
    per_sample = np.minimum(np.interp(np.arange(len(audio)), centres, np.minimum(gain, ceiling)), ceiling[idx])
    return np.clip(audio * per_sample, -0.99, 0.99).astype(np.float32)


def highpass(audio, cutoff=120.0):
    """Rumble and hum below `cutoff` Hz removed (fans, handling noise); speech is above it."""
    import numpy as np
    if len(audio) == 0:
        return audio
    spectrum = np.fft.rfft(audio)
    spectrum[np.fft.rfftfreq(len(audio), 1 / SR) < cutoff] = 0
    return np.fft.irfft(spectrum, len(audio)).astype(np.float32)


def detector_input(audio, level=False, cutoff=0.0):
    """What the speech detector hears: the recording, optionally high-passed or levelled."""
    a = highpass(audio, cutoff) if cutoff else audio
    return agc(a) if level else a


def merge_regions(regions, gap=0.3):
    """Overlapping or nearly touching (start, end) regions joined, in order."""
    out = []
    for s, e in sorted(regions):
        if out and s <= out[-1][1] + gap:
            out[-1] = (out[-1][0], max(e, out[-1][1]))
        else:
            out.append((s, e))
    return out


def speech_regions(audio, min_silence_ms=500, threshold=0.2, level=False, cutoff=0.0, min_speech_ms=250,
                   level_threshold=None):
    """[(start_s, end_s)] where someone is speaking (Silero VAD, as bundled with faster-whisper).

    The transcriber asks for two passes (threshold 0.2 on the recording, level_threshold 0.5 on it levelled)
    and keeps speech either one finds:
    - On the Pi's real pocket recording the recording itself found the most quiet speech (22 s after 180 s at
      0.2, against 14 s at 0.5 and 13 s levelled): levelling lifts the noise between words too.
    - On synthetic heavily muffled speech the levelled pass found more (93% against 87%).
    - Neither marks noise as speech: 60 s each of hiss, pink noise, rumble, fan hum, fabric rustle, clicks and
      room tone gave at most 0.8 s, except loud -35 dBFS hiss on the 0.2 pass (2-8 s); no line from any of
      them survived transcription. A 120 Hz high-pass (cutoff) cost heavily muffled speech up to 20 points.
    Blips under min_speech_ms are ignored."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    def one(a, th):
        return [(s["start"] / SR, s["end"] / SR) for s in get_speech_timestamps(
            a, VadOptions(min_silence_duration_ms=min_silence_ms, threshold=th, min_speech_duration_ms=min_speech_ms))]

    found = one(detector_input(audio, level, cutoff), threshold)
    if level_threshold:
        found += one(detector_input(audio, True, cutoff), level_threshold)
        return merge_regions(found)
    return found


def speech_peak(audio):
    """The highest speech probability Silero gives anywhere in the audio (for the log: near 0 means silence,
    0.3-0.5 means speech the detector wasn't sure of)."""
    import numpy as np
    from faster_whisper.vad import get_vad_model
    a = detector_input(audio)
    a = np.pad(a, (0, 512 - len(a) % 512))
    probs = get_vad_model()(a)
    return float(np.max(probs)) if len(probs) else 0.0


def windows(regions, size=WINDOW_S, min_size=MIN_WINDOW_S):
    """Split speech regions into comparison windows."""
    out = []
    for r in regions:
        start, end = r[0], r[1]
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
        wins = windows(speech_regions(audio, threshold=0.5), size=3.0, min_size=1.5)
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


MARGIN = 0.08   # a window this close under the threshold, next to one clearly you, is you too


FILL_S = 2.5    # an "other" stretch this short with you on both sides is you (one low window mid-sentence)


def marks(scored, threshold, margin=MARGIN, fill_s=FILL_S):
    """[(start, end, "me"|"other")] for scored windows, with hysteresis: a near miss (within `margin` under the
    threshold) touching a window that is clearly you counts as you. On the Pi one window at 0.38 next to 0.52
    turned the owner's own quiet sentence into "other"; others' windows there scored below 0.34."""
    out = [[s, e, "me" if sc >= threshold else "other", sc] for s, e, sc in scored]
    changed = True
    while changed:
        changed = False
        for i, w in enumerate(out):
            if w[2] == "other" and w[3] >= threshold - margin:
                near = [out[j] for j in (i - 1, i + 1) if 0 <= j < len(out)]
                if any(n[2] == "me" and (abs(n[0] - w[1]) <= 0.3 or abs(w[0] - n[1]) <= 0.3) for n in near):
                    w[2], changed = "me", True
    # A short "other" stretch inside your own speech (both sides you, touching) is you: muffled speech makes
    # single windows of yours score low (0.08 mid-sentence on the Pi, which cut a sentence in three). Only
    # this way round: a short reply of yours inside someone else's talk stays yours.
    i = 0
    while i < len(out):
        if out[i][2] != "other":
            i += 1
            continue
        j = i
        while j + 1 < len(out) and out[j + 1][2] == "other" and out[j + 1][0] - out[j][1] <= 0.3:
            j += 1
        before, after = (out[i - 1] if i > 0 else None), (out[j + 1] if j + 1 < len(out) else None)
        if (before and after and before[2] == after[2] == "me" and out[j][1] - out[i][0] <= fill_s
                and out[i][0] - before[1] <= 0.3 and after[0] - out[j][1] <= 0.3):
            for k in range(i, j + 1):
                out[k][2] = "me"
        i = j + 1
    return [(s, e, label) for s, e, label, _ in out]


def split_by_speaker(regions, scored, threshold):
    """Speech regions cut where the voice changes between you and someone else, as (start, end, "me"|"other"),
    so a line never spans both (engines that write one line per turn would otherwise mix you into others)."""
    out = []
    marked = marks(scored, threshold)
    for start, end in regions:
        inside = [(s, e, label) for s, e, label in marked if s >= start - 1e-6 and e <= end + 1e-6]
        if not inside:
            out.append((start, end, out[-1][2] if out else "other"))
            continue
        cur_s, cur_label = start, inside[0][2]
        for s, e, label in inside[1:]:
            if label != cur_label:
                out.append((cur_s, s, cur_label))
                cur_s, cur_label = s, label
        out.append((cur_s, end, cur_label))
    return out


def speaker_for(seg_start, seg_end, scored, threshold, reach=1.5):
    """'me' if most of a transcript line's speech is in windows that match you, else 'other'. A line touching no
    window (a short word between windows) takes the nearest window's label within `reach` seconds."""
    me = other = 0.0
    marked = marks(scored, threshold)
    if marked and not any(min(seg_end, e) > max(seg_start, s) for s, e, _ in marked):
        gap, label = min((max(s - seg_end, seg_start - e), label) for s, e, label in marked)
        return label if gap <= reach else "?"
    for s, e, label in marked:
        overlap = min(seg_end, e) - max(seg_start, s)
        if overlap > 0:
            if label == "me":
                me += overlap
            else:
                other += overlap
    if me == other == 0:
        return "?"
    return "me" if me >= other else "other"
