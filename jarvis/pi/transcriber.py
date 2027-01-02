#!/usr/bin/env python3
"""Jarvis transcriber: turns the phone's audio chunks into searchable, speaker-labelled memory.

For each chunk in ~/jarvis/inbox, oldest first:
  1. Silence check (Silero VAD). A chunk with under a second of speech is deleted at once.
  2. Voice print: each 2-second window of speech is "me" or someone else (once your voice is enrolled).
  3. Language: English goes to the English engine; Hindi and mixed speech to the Hinglish engine.
  4. Transcript lines are stored with their speaker, and grouped into conversations.
  5. Everything is kept (keep_all_speech, the default). With keep_all_speech off, speech with none of
     your voice waits untranscribed in pending/: if you speak within the conversation gap it joins
     your conversation, otherwise it is deleted unheard, and a conversation with under me_min_seconds
     of you is deleted too. Inside class-mode hours (only_me_windows) only your own lines are kept.
  6. Raw audio of kept conversations is deleted after keep_audio_days; transcripts stay.

Also handled: ~/jarvis/enrol/ (a recording of you -> voiceprint.npy) and ~/jarvis/memos/ (voice notes
you chose to record; always kept).

It runs at low priority, with `threads` cores, and pauses while the Pi is hotter than max_temp_c.

Usage:
  transcriber.py                 run forever (the systemd service)
  transcriber.py enrol FILE      learn your voice from a recording (about 30 s of you talking)
  transcriber.py try FILE        transcribe one file and print it, storing nothing
  transcriber.py calibrate [N]   voice-print scores on your last N kept chunks, to tune me_threshold
"""
import json
import os
import re
import shutil
import sys
import time
import zlib
from pathlib import Path

import numpy as np

from common import HOME, config, in_windows, local, now_ms
from memory import Memory
from voice import (SR, VoicePrint, agc, decode, loudness, speaker_for, speech_peak, speech_regions,
                   split_by_speaker, windows)

AUDIO_EXT = {".aac", ".m4a", ".ogg", ".oga", ".opus", ".mp3", ".wav", ".amr", ".3gp", ".webm"}
# temperature 0 only: Whisper's default retries at higher temperatures are where fluent nonsense comes from on
# noisy ambient audio, and they multiply the time (up to 6 decodes of a piece).
FIXED = dict(beam_size=1, condition_on_previous_text=False, vad_filter=True, temperature=0.0)
# Whisper language codes related to Hindi and Marathi: evidence a piece isn't English.
INDO_ARYAN = {"hi", "mr", "ur", "ne", "sa", "gu", "pa", "bn", "as", "sd", "si", "or"}
STOCK = {"thank you", "thank you so much", "thanks for watching", "thank you for watching", "please subscribe",
         "bye", "bye bye", "you", "okay", "so", "hmm", "subtitles by the amara org community", "music", "applause"}


def log(*parts):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *parts, file=sys.stderr, flush=True)


def turns(audio, regions, limit=12.0, min_len=1.5):
    """Speech regions as transcript turns for engines without timestamps: each region is a turn,
    scraps under min_len join their neighbour, anything over limit seconds is split. 12 s, not 30:
    these decoders stop at ~440 tokens, and dense Hindi in Devanagari reaches that in under 30 s.
    Regions carrying a speaker label (start, end, "me"|"other") only join a neighbour with the same label."""
    out, labels = [], []
    for r in regions:
        s, e, label = r[0], r[1], (r[2] if len(r) > 2 else None)
        if out and labels[-1] == label and (e - s < min_len or s - out[-1][1] < 0.3) and e - out[-1][0] <= limit:
            out[-1] = (out[-1][0], e)
            continue
        while e - s > limit:
            out.append((s, s + limit))
            labels.append(label)
            s += limit
        out.append((s, e))
        labels.append(label)
    return out


class QwenASREngine:
    """Srota and other Qwen3-ASR models (pip install qwen-asr; needs PyTorch)."""

    def __init__(self, model, threads):
        import torch
        from qwen_asr import Qwen3ASRModel
        torch.set_num_threads(threads)
        self.model = Qwen3ASRModel.from_pretrained(model, dtype=torch.float32, device_map="cpu")

    def transcribe(self, audio, regions, **_):
        out = []
        for s, e in turns(audio, regions):
            res = self.model.transcribe(audio=(audio[int(s * SR):int(e * SR)], SR), language=None)
            out.append((s, e, res[0].text.strip()))
        return out


class MixedCodeEngine:
    """Tara-style Whisper models with a <|mixedcode|> token after the language (English words stay in
    Latin script). Driven through CTranslate2 directly, since faster-whisper can't place that token."""

    def __init__(self, path, threads):
        import ctranslate2
        from faster_whisper.feature_extractor import FeatureExtractor
        from tokenizers import Tokenizer
        self.ct2 = ctranslate2
        self.model = ctranslate2.models.Whisper(str(path), device="cpu", compute_type="int8", intra_threads=threads)
        self.tok = Tokenizer.from_file(f"{path}/tokenizer.json")
        self.prompt = [self.tok.token_to_id(t) for t in ("<|startoftranscript|>", "<|hi|>", "<|mixedcode|>",
                                                          "<|transcribe|>", "<|notimestamps|>")]
        self.features = FeatureExtractor(feature_size=self.model.n_mels)

    def transcribe(self, audio, regions, **_):
        out = []
        for s, e in turns(audio, regions):
            piece = audio[int(s * SR):int(e * SR)]
            feats = self.features(np.pad(piece, (0, max(0, 30 * SR - len(piece)))))[:, :3000]
            res = self.model.generate(self.ct2.StorageView.from_array(feats[None].astype(np.float32)),
                                      [self.prompt], beam_size=1, max_length=440)
            out.append((s, e, self.tok.decode(res[0].sequences_ids[0], skip_special_tokens=True).strip()))
        return out


class IndicEngine:
    """AI4Bharat IndicConformer (MIT), one language per model file, run by sherpa-onnx. It decodes with
    CTC, so its cost follows the length of speech (no 30 s window per turn as with Whisper), and it
    writes Devanagari, English words included. Bake-off 2: Marathi 6.8, Hindi 1.8-8.8 errors per 100."""

    def __init__(self, model, tokens, threads):
        import sherpa_onnx
        self.rec = sherpa_onnx.OfflineRecognizer.from_nemo_ctc(model=model, tokens=tokens, num_threads=threads)

    def transcribe(self, audio, regions, **_):
        out = []
        for s, e in turns(audio, regions, limit=20.0):
            stream = self.rec.create_stream()
            stream.accept_waveform(SR, audio[int(s * SR):int(e * SR)].astype(np.float32))
            self.rec.decode_stream(stream)
            out.append((s, e, stream.result.text.strip()))
        return out


def pieces(regions, limit=28.0):
    """Speech regions grouped into pieces of at most `limit` seconds: the language is decided per piece,
    so switching between Marathi, Hindi and English across a conversation is followed."""
    out = []
    for r in regions:
        if out and r[1] - out[-1][0][0] <= limit:
            out[-1].append(r)
        else:
            out.append([r])
    return out


class Engines:
    """Speech-to-text engines, loaded on first use and kept. Whisper `small` decides each piece's language
    among the configured ones (en, hi, mr) and transcribes English; an engine's "kind" is faster-whisper
    (default), indic (IndicConformer), qwen-asr or mixedcode."""

    def __init__(self, cfg, home=HOME):
        self.cfg, self.models, self.home = cfg, {}, Path(home)
        self.used = {}                     # model -> when it was last used (idle ones are let go)

    def release_idle(self, max_idle_s=900):
        """Let go of speech models not used for a while (each IndicConformer holds ~700 MB). The English
        model stays: it also picks every piece's language."""
        import gc
        keep = self.resolve(self.cfg["engines"]["en"]["model"]) or self.cfg["engines"]["en"]["model"]
        gone = [m for m, t in self.used.items() if time.time() - t > max_idle_s and m in self.models and m not in
                (keep, self.cfg["engines"]["en"]["model"])]
        for m in gone:
            del self.models[m]
            del self.used[m]
        if gone:
            gc.collect()
            log(f"released idle speech models: {', '.join(Path(m).name for m in gone)}")
        return gone

    def resolve(self, name):
        """A model folder relative to ~/jarvis, an absolute folder, or a faster-whisper model name."""
        for path in (self.home / name, Path(name).expanduser()):
            if path.exists():
                return str(path)
        return None if "/" in name else name

    def _model(self, name):
        self.used[name] = time.time()
        if name not in self.models:
            from faster_whisper import WhisperModel
            ref = self.resolve(name)
            if ref is None:
                log(f"model folder {name} not found; using Whisper small instead (run install.sh)")
                ref = "small"
            self.models[name] = WhisperModel(ref, device="cpu", compute_type="int8",
                                             cpu_threads=self.cfg["threads"])
        return self.models[name]

    def detect(self, audio, regions):
        """Which of the configured languages a piece is, with Whisper small in two steps:
        1. English, or Hindi/Marathi? English against Hindi and Marathi together (they sound alike to Whisper).
        2. Hindi or Marathi? Marathi's probability times language_bias["mr"] (5) against Hindi's: Whisper leans to
           Hindi when unsure. On FLEURS no Hindi sentence gives Marathi more than 0.1 of Hindi's probability, so
           x5 moves none of them, and it would have fixed both Marathi test sentences Ved's voice sent to Hindi.
        Related languages count too: Whisper's probability for Urdu, Nepali, Gujarati and the other Indo-Aryan
        languages counts against English in step 1, and Urdu (spoken Hindi) as Hindi in step 2. On muffled, quiet
        FLEURS Marathi Whisper's top guess was often Javanese, its label for unclear audio, and 10 of 30 went to
        English; counting the neighbours sent none there, and moved no English.
        Returns (language, its share among our languages); self.last_raw is Whisper's own confidence in it."""
        speech = np.concatenate([audio[int(r[0] * SR):int(r[1] * SR)] for r in regions])[:30 * SR]
        _, _, all_probs = self._model(self.cfg["engines"]["en"]["model"]).detect_language(speech)
        every = dict(all_probs)
        probs = {k: p for k, p in every.items() if k in self.cfg["engines"]}
        self.last_top = ", ".join(f"{k} {p:.2f}" for k, p in sorted(every.items(), key=lambda kv: -kv[1])[:3])
        if not probs:
            return "hi", 0.0
        total = sum(probs.values())
        bias = {"mr": 5.0, **(self.cfg.get("language_bias") or {})}
        indic = {k: p for k, p in probs.items() if k != "en"}
        if "hi" in indic:
            indic["hi"] += every.get("ur", 0.0)
        related = sum(p for k, p in every.items() if k in INDO_ARYAN and k not in indic and k != "ur")
        indic_mass = sum(indic.values()) + related if indic else 0.0
        if "en" in probs and (not indic or probs["en"] >= indic_mass):
            lang = "en"
        else:
            lang = max(indic, key=lambda k: indic[k] * float(bias.get(k, 1.0)))
        self.last_raw = probs["en"] if lang == "en" else indic_mass
        self.last_probs = {k: round(v, 2) for k, v in probs.items()}
        return lang, (probs[lang] if lang == "en" else sum(indic.values())) / max(1e-9, total)

    def _engine(self, key):
        """The configured engine for a language, falling back when its model isn't installed yet:
        IndicConformer -> Apex -> Whisper small."""
        engine = dict(self.cfg["engines"].get(key) or self.cfg["engines"].get("hi") or self.cfg["engines"]["en"])
        if engine.get("kind") == "indic" and self.resolve(engine["model"]) is None:
            apex = "models/apex-ct2-int8"
            engine = {"model": apex, "language": "en", "per_turn": True} if self.resolve(apex) else \
                {"model": self.cfg["engines"]["en"]["model"]}
        return engine

    def transcribe_lines(self, audio, regions):
        """-> [(start_s, end_s, text, language)], the language decided per piece of speech."""
        out = []
        self.routes, self.dropped = [], 0
        for group in pieces(regions, float(self.cfg.get("language_piece_s", 28))):
            lang, _ = self.detect(audio, group)
            self.routes.append(f"{group[0][0]:.0f}s {lang} ({getattr(self, 'last_raw', 0):.2f}; "
                               f"Whisper: {getattr(self, 'last_top', '')})")
            # Whisper unsure what language this is at all (background media, distant talk): for English,
            # keep only lines it is confident about.
            strict = getattr(self, "last_raw", 1.0) < float(self.cfg.get("language_min_confidence", 0.5))
            out += [(s, e, t, lang) for s, e, t in self._run(lang, audio, group, strict)]
        return out

    def transcribe(self, audio, regions):
        """-> (language(s), [(start_s, end_s, text)]); languages by share of speech, e.g. "mr+en"."""
        lines = self.transcribe_lines(audio, regions)
        share = {}
        for s, e, _, lang in lines:
            share[lang] = share.get(lang, 0) + e - s
        return "+".join(sorted(share, key=share.get, reverse=True)) or "-", [(s, e, t) for s, e, t, _ in lines]

    def _run(self, key, audio, regions, strict=False):
        engine = self._engine(key)
        kind = engine.get("kind", "faster-whisper")
        if kind == "indic":
            model = self.resolve(engine["model"])
            self.used[model] = time.time()
            if model not in self.models:
                tokens = self.resolve(engine.get("tokens") or str(Path(engine["model"]).parent / "indicconformer-tokens.txt"))
                self.models[model] = IndicEngine(model, tokens, self.cfg["threads"])
            lines = self.models[model].transcribe(audio, regions)
            # This engine gives no confidence. When Whisper wasn't sure of the language either (strict), a line of
            # only a few words is most likely noise read as words ("जहर कि" on the Pi), so it needs min words.
            min_words = int(self.cfg.get("indic_min_words_unsure", 4)) if strict else 1
            kept = [(s, e, clean_indic(t)) for s, e, t in lines
                    if len(clean_indic(t).split()) >= min_words and not hallucinated(t, None)]
            self.dropped = getattr(self, "dropped", 0) + len(lines) - len(kept)
            return kept
        if key != "en" and kind == "faster-whisper" and self.resolve(engine["model"]) is None:
            engine = {"model": self.cfg["engines"]["en"]["model"]}   # missing model: still transcribe
        opts = {**FIXED, **{k: v for k, v in engine.items() if k not in ("model", "tokens")}}
        if key == "en":
            opts.setdefault("language", "en")
        elif "language" not in opts:
            opts.setdefault("multilingual", True)  # per-segment language: handles switching mid-talk
        if kind != "faster-whisper":
            if engine["model"] not in self.models:
                cls = QwenASREngine if kind == "qwen-asr" else MixedCodeEngine
                path = Path(engine["model"]).expanduser()
                self.models[engine["model"]] = cls(str(path) if path.exists() else engine["model"],
                                                   self.cfg["threads"])
            lines = self.models[engine["model"]].transcribe(audio, regions)
            return [(s, e, t) for s, e, t in lines if t and not hallucinated(t, None)]
        opts.pop("kind", None)
        if opts.pop("per_turn", False):
            # Models without fine timestamps (Apex) give one line per 30 s window; one call per speech
            # turn keeps lines short enough for the voice print to say who spoke each one.
            opts.update(vad_filter=False, without_timestamps=True)
            out = []
            for s, e in turns(audio, regions):
                segments, _ = self._model(engine["model"]).transcribe(audio[int(s * SR):int(e * SR)], **opts)
                text = " ".join(seg.text.strip() for seg in segments).strip()
                if text and not hallucinated(text, None) and text.lower() != "nan":
                    out.append((s, e, text))
            return out
        lo, hi = regions[0][0], regions[-1][1]      # this piece only; times back on the chunk's clock
        opts.setdefault("word_timestamps", True)     # ~5% slower; lets a line be cut where it should be
        segments, _ = self._model(engine["model"]).transcribe(audio[int(lo * SR):int(hi * SR)], **opts)
        out = []
        for seg in segments:
            text = seg.text.strip()
            if text and not hallucinated(text, seg, strict, float(self.cfg.get("min_logprob", -1.3))):
                out += split_line(seg, lo, regions, float(self.cfg.get("line_gap_s", 1.5)))
            elif text:
                self.dropped = getattr(self, "dropped", 0) + 1
        return out


def split_line(seg, offset, regions, gap_s=1.5):
    """One Whisper segment as one or more lines [(start, end, text)] on the chunk's clock: cut where words are
    more than gap_s apart, or where the speaker label of the region under them changes (regions given as
    (start, end, "me"|"other")). On the Pi one line ran 132-151 s over a 7.6 s silence, and the sound before
    the gap outvoted the owner's clear sentence after it."""
    words = [w for w in (getattr(seg, "words", None) or []) if w.word.strip()]
    if not words:
        return [(offset + seg.start, offset + seg.end, seg.text.strip())]
    labelled = [r for r in regions if len(r) > 2]

    def label(t):
        for r in labelled:
            if r[0] - 0.2 <= t <= r[1] + 0.2:
                return r[2]
        return None

    lines, cur, cur_label = [], [words[0]], label(offset + (words[0].start + words[0].end) / 2)
    for w in words[1:]:
        lab = label(offset + (w.start + w.end) / 2)
        if w.start - cur[-1].end > gap_s or (lab and cur_label and lab != cur_label):
            lines.append(cur)
            cur, cur_label = [w], lab or cur_label
        else:
            cur.append(w)
            cur_label = cur_label or lab
    lines.append(cur)
    return [(offset + ws[0].start, offset + ws[-1].end, "".join(w.word for w in ws).strip()) for ws in lines]


def clean_indic(text):
    """IndicConformer sometimes starts a line with a lone vowel sign or mark (a stray "ँ"): drop those."""
    return re.sub(r"^[\u0900-\u0903\u093A-\u094F\u0951-\u0957\u0962\u0963\s]+", "", text or "").strip()


def compression_ratio(text):
    """How repetitive a line is: its length over its zlib-compressed length, counted per character. Not per
    UTF-8 byte: Devanagari takes 3 bytes a letter with the same first byte, so real Hindi/Marathi lines of
    ~50 words scored 2.4-2.7 that way and were dropped as loops (per character: at most 1.6; loops ~5)."""
    index = {c: i for i, c in enumerate(dict.fromkeys(text))}
    if len(index) > 255:
        return 1.0
    data = bytes(index[c] for c in text)
    return len(data) / max(1, len(zlib.compress(data)))


def hallucinated(text, seg, strict=False, floor=-1.3):
    """Whisper's known failure modes on noise: loops, a word repeated, stock phrases from video subtitles,
    and text it wasn't confident of. strict: Whisper wasn't sure of the language either (background media,
    distant talk), so only confident lines stay."""
    if len(text) > 40 and compression_ratio(text) > 2.4:
        return True
    words, run, longest = re.findall(r"[\w']+", text.lower()), 1, 1
    for a, b in zip(words, words[1:]):
        run = run + 1 if a == b else 1
        longest = max(longest, run)
    if longest >= 4:
        return True
    if len(words) >= 4 and max(words.count(w) for w in set(words)) / len(words) >= 0.6:
        return True
    no_speech, logprob = getattr(seg, "no_speech_prob", 0.0), getattr(seg, "avg_logprob", 0.0)
    if seg is not None and logprob < floor:     # -1.3: quiet pocket speech scored -1.18 on the Pi and was real
        return True
    if " ".join(words) in STOCK and (strict or no_speech > 0.2 or logprob < -0.5):
        return True
    if strict and seg is not None and (logprob < -0.7 or no_speech > 0.4):
        return True
    return no_speech > 0.6 and logprob < -1.0


def route_memo(mem, text, when, cfg):
    """A voice note that starts with a keyword also goes where it belongs: "brag ..." to your wins,
    "idea ..." to the idea journal, "lab ..." to the DDP lab journal."""
    import brain
    m = re.match(r"\s*(brag|win|idea|lab)\b[\s,.:-]*(.*)", text, re.I | re.S)
    if not m or not m.group(2).strip():
        return None
    kind, body = m.group(1).lower(), m.group(2).strip()
    brain.ensure(mem)
    day = local(when, cfg).strftime("%Y-%m-%d")
    if kind in ("brag", "win"):
        brain.add_brag(mem, day, body, source="voice note")
    elif kind == "idea":
        brain.add_idea(mem, body, when)
    elif kind == "lab":
        try:
            import life
            life.lab_entry(mem, body, when)
        except ImportError:
            pass
    return kind


def parse_chunk_name(path):
    m = re.fullmatch(r"(\d{10,16})_(\d{1,9})", path.stem)
    return (int(m.group(1)), int(m.group(2))) if m else None


def cpu_temp_c():
    try:
        return int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000
    except (OSError, ValueError):
        return 0.0


class Transcriber:
    def __init__(self, cfg=None, home=HOME):
        self.cfg = cfg or config()
        self.home = Path(home)
        for d in ("inbox", "pending", "memos", "enrol", "audio", "failed", "models"):
            (self.home / d).mkdir(parents=True, exist_ok=True)
        self.keep_all = bool(self.cfg.get("keep_all_speech", True))
        self.mem = Memory(self.home / "memory.db", gap_ms=self.cfg["conversation_gap_min"] * 60_000,
                          me_min_ms=0 if self.keep_all else int(self.cfg["me_min_seconds"] * 1000))
        self.engines = Engines(self.cfg, self.home)
        model = self.home / self.cfg["speaker_model"]
        self.voice = VoicePrint(model, threads=self.cfg["threads"]) if model.exists() else None
        self.voiceprint_path = self.home / "voiceprint.npy"
        if self.voice:
            self.voice.load(self.voiceprint_path)
        self._warned = False

    def lines(self, audio, regions, scored):
        """[(start, end, text, language, speaker)]: how a chunk becomes lines, the same for storing and `try`.
        With your voice print, turns are cut where the voice changes, so your words get lines of their own; the
        engines hear levelled audio (a quiet stretch next to a loud one is lifted half a second at a time)."""
        threshold = self.cfg["me_threshold"]
        parts = split_by_speaker(regions, scored, threshold) if scored else regions
        return [(s, e, t, lang, speaker_for(s, e, scored, threshold) if scored else "?")
                for s, e, t, lang in self.engines.transcribe_lines(agc(audio), parts)]

    def _regions(self, audio):
        """Where speech is, as configured (voice.speech_regions explains the two passes)."""
        lt = self.cfg.get("vad_level_threshold", 0.5)
        return speech_regions(audio, threshold=float(self.cfg.get("vad_threshold", 0.2)),
                              level_threshold=float(lt) if lt else None)

    # ------------------------------------------------------------ enrolment
    def enrol(self, *paths):
        """Learn your voice print from one or more recordings of you (several, in your different languages and
        with the phone where it usually is, make a steadier print than one short one)."""
        if not self.voice:
            raise SystemExit(f"Speaker model missing: {self.home / self.cfg['speaker_model']}")
        gap = np.zeros(SR // 2, np.float32)
        audio = np.concatenate([x for p in paths for x in (decode(p), gap)])
        path = Path(paths[0]) if len(paths) == 1 else Path(f"{len(paths)} recordings")
        vec = self.voice.enrol(audio)
        if self.voiceprint_path.exists():
            self.voiceprint_path.rename(self.home / f"voiceprint.{time.strftime('%Y%m%d-%H%M%S')}.npy")
        np.save(self.voiceprint_path, vec)
        self.voice.me = vec
        seconds = sum(e - s for s, e in speech_regions(audio, threshold=0.5))
        log(f"voice print learned from {seconds:.0f} s of speech in {Path(path).name}")
        try:
            self.relabel(every_line=len(paths) > 1)   # "?" lines get marked; with several files, every kept line
        except Exception as e:  # noqa: BLE001
            log("relabel failed:", e)
        return seconds

    def retranscribe(self, days=()):
        """Kept chunks (audio still on the Pi, keep_audio_days) transcribed again with the current code, their lines
        replaced. Conversations stay, and their notes are written again (adding lines marks them unsummarised).
        days: "YYYY-MM-DD" local dates; empty: every kept chunk. Stop the service first (it would load a second
        copy of the models). Returns (chunks, lines before, lines after)."""
        rows = self.mem.db.execute("SELECT name, start_ms, duration_ms, audio_path FROM chunks "
                                   "WHERE status='kept' AND audio_path IS NOT NULL ORDER BY start_ms").fetchall()
        done = before = after = 0
        for name, start_ms, dur_ms, audio_path in rows:
            if days and local(start_ms, self.cfg).strftime("%Y-%m-%d") not in days:
                continue
            path = Path(audio_path)
            if not path.exists():
                continue
            before += self.mem.drop_chunk_lines(name)
            self._transcribe(path, start_ms, dur_ms)
            after += self.mem.db.execute("SELECT COUNT(*) FROM segments WHERE chunk=?", (name,)).fetchone()[0]
            done += 1
        self.mem.drop_empty_conversations()
        self._delete(self.mem.finalize(now_ms() - 20 * 60_000))
        log(f"transcribed {done} kept chunks again: {before} lines before, {after} now")
        return done, before, after

    def relabel(self, every_line=False):
        """Lines marked "?" (transcribed before your voice print existed) get "me" or "other" from their chunk's
        audio, while it is still kept (keep_audio_days). every_line: all kept lines are marked again, after a
        better voice print or a new me_threshold. Returns how many lines changed."""
        if self.voice is None or self.voice.me is None:
            return 0
        threshold = self.cfg["me_threshold"]
        changed = 0
        which = "" if every_line else "s.speaker = '?' AND "
        rows = self.mem.db.execute("SELECT DISTINCT s.chunk, c.start_ms, c.audio_path FROM segments s JOIN chunks c "
                                   f"ON c.name = s.chunk WHERE {which}c.audio_path IS NOT NULL").fetchall()
        for chunk, start_ms, audio_path in rows:
            if not audio_path or not Path(audio_path).exists():
                continue
            audio = decode(audio_path)
            scored = self.voice.label_windows(audio, self._regions(audio))
            me_s = sum(e - s for s, e, sc in scored if sc >= threshold)
            with self.mem.db:
                for seg in self.mem.db.execute("SELECT id, start_ms, end_ms, speaker FROM segments WHERE chunk=?"
                                               + ("" if every_line else " AND speaker='?'"), (chunk,)).fetchall():
                    who = speaker_for((seg[1] - start_ms) / 1000, (seg[2] - start_ms) / 1000, scored, threshold)
                    if who != "?" and who != seg[3]:
                        self.mem.db.execute("UPDATE segments SET speaker=? WHERE id=?", (who, seg[0]))
                        changed += 1
                self.mem.db.execute("UPDATE chunks SET me_ms=? WHERE name=?", (int(me_s * 1000), chunk))
        if changed:
            log(f"marked {changed} earlier lines as yours or others' now that your voice print exists")
        return changed

    def _enrol_waiting(self):
        for path in sorted(p for p in (self.home / "enrol").iterdir() if p.suffix.lower() in AUDIO_EXT):
            result = {"file": path.name, "at_ms": now_ms()}
            try:
                result.update(ok=True, seconds=round(self.enrol(path)))
            except Exception as e:  # noqa: BLE001 - reported to the app, not fatal
                result.update(ok=False, error=str(e))
                log("enrolment failed:", e)
            (self.home / "enrol" / "result.json").write_text(json.dumps(result))
            path.unlink(missing_ok=True)

    # ------------------------------------------------------------ memos
    def _memos_waiting(self):
        done = self.home / "memos" / "done"
        done.mkdir(exist_ok=True)
        for path in sorted(p for p in (self.home / "memos").iterdir() if p.suffix.lower() in AUDIO_EXT):
            m = re.match(r"(\d{10,16})_([a-z]+)", path.stem)
            when, source = (int(m.group(1)), m.group(2)) if m else (int(path.stat().st_mtime * 1000), "memo")
            try:
                audio = decode(path)
                regions = self._regions(audio)
                text = ""
                lang = "-"
                if regions:
                    lang, segs = self.engines.transcribe(agc(audio), regions)
                    text = " ".join(t for _, _, t in segs)
                if text:
                    self.mem.add_note(text, when, source=f"memo-{source}", lang=lang)
                    route_memo(self.mem, text, when, self.cfg)
                (done / f"{path.stem}.json").write_text(json.dumps(
                    {"text": text, "at_ms": when, "lang": lang, "pieces": getattr(self.engines, "routes", []),
                     "probs": getattr(self.engines, "last_probs", {})}, ensure_ascii=False))
                self._keep_audio(path, when)
                log(f"memo {path.name}: {len(text)} characters")
            except Exception as e:  # noqa: BLE001
                log("memo failed:", path.name, e)
                shutil.move(str(path), self.home / "failed" / path.name)

    # ------------------------------------------------------------ chunks
    def _keep_audio(self, path, when_ms):
        day = self.home / "audio" / local(when_ms, self.cfg).strftime("%Y-%m-%d")
        day.mkdir(parents=True, exist_ok=True)
        dest = day / path.name
        shutil.move(str(path), dest)
        return dest

    def process_chunk(self, path):
        parsed = parse_chunk_name(path)
        if not parsed:
            log("not a chunk name, moved aside:", path.name)
            shutil.move(str(path), self.home / "failed" / path.name)
            return
        start_ms, dur_ms = parsed
        name = path.stem
        try:
            audio = decode(path)
        except Exception as e:  # noqa: BLE001
            log("could not decode, moved aside:", path.name, e)
            shutil.move(str(path), self.home / "failed" / path.name)
            self.mem.record_chunk(name, start_ms, dur_ms, "failed")
            return
        regions = self._regions(audio)
        speech_s = sum(e - s for s, e in regions)
        if speech_s < 1.0:
            # Say why it counted as silent, so missed speech can be told from real silence: how loud the audio
            # was, and the most the speech detector believed anyone was talking.
            peak, rms = loudness(audio)
            try:
                vad_peak = speech_peak(audio)
            except Exception:  # noqa: BLE001
                vad_peak = -1
            log(f"{path.name}: silent ({speech_s:.1f} s speech; peak {peak:.0f} dBFS, rms {rms:.0f} dBFS, "
                f"speech detector max {vad_peak:.2f})")
            self.mem.record_chunk(name, start_ms, dur_ms, "silent")
            keep_days = float(self.cfg.get("keep_silent_days", 0))
            if keep_days > 0:       # debugging missed speech: keep silent chunks for a while to listen to
                day = self.home / "silent" / local(start_ms, self.cfg).strftime("%Y-%m-%d")
                day.mkdir(parents=True, exist_ok=True)
                shutil.move(str(path), day / path.name)
            else:
                path.unlink(missing_ok=True)
            return
        first = start_ms + int(regions[0][0] * 1000)
        last = start_ms + int(regions[-1][1] * 1000)
        have_print = self.voice is not None and self.voice.me is not None
        scored = self.voice.label_windows(audio, regions) if have_print else []
        me_s = sum(e - s for s, e, sc in scored if sc >= self.cfg["me_threshold"])
        gap = self.mem.gap_ms

        # Speech waiting from before: if it ended more than a gap before this chunk's speech starts,
        # no conversation you join can reach it any more. Deleted without ever being transcribed.
        waiting = self.mem.pending()
        if waiting and waiting[-1]["speech_end_ms"] < first - gap:
            self._drop_pending(waiting)
            waiting = []

        joins_you = self.keep_all or (not have_print) or me_s >= 1.0 or self.mem.open_with_me(first - gap)
        if not joins_you:
            # Nobody you know of is talking to you (yet). Park it: if you speak within the gap, the
            # whole run is transcribed then; if not, it is deleted unheard.
            parked = self.home / "pending" / path.name
            parked.parent.mkdir(exist_ok=True)
            shutil.move(str(path), parked)
            self.mem.record_chunk(name, start_ms, dur_ms, "pending", int(speech_s * 1000), 0, None, parked,
                                  first, last)
            log(f"{path.name}: {speech_s:.0f} s speech, none of you: waiting")
            return
        for row in waiting:  # the run of speech that led into this conversation
            self._transcribe(Path(row["audio_path"]), row["start_ms"], row["duration_ms"])
        self._transcribe(path, start_ms, dur_ms, audio, regions, scored)
        self._delete(self.mem.finalize(start_ms + dur_ms))

    def _drop_pending(self, rows):
        for row in rows:
            Path(row["audio_path"]).unlink(missing_ok=True)
            self.mem.record_chunk(row["name"], row["start_ms"], row["duration_ms"], "dropped",
                                  row["speech_ms"], 0, None, None, row["speech_start_ms"], row["speech_end_ms"])
        if rows:
            log(f"deleted {len(rows)} chunk(s) of other people talking, untranscribed")

    def _transcribe(self, path, start_ms, dur_ms, audio=None, regions=None, scored=None):
        name = path.stem
        t0 = time.time()
        if audio is None:
            audio = decode(path)
            regions = self._regions(audio)
        have_print = self.voice is not None and self.voice.me is not None
        if scored is None:
            scored = self.voice.label_windows(audio, regions) if have_print else []
        # Keep-all mode, or no voice print yet (nobody can be told apart): every conversation is kept.
        self.mem.me_min_ms = int(self.cfg["me_min_seconds"] * 1000) if have_print and not self.keep_all else 0
        threshold = self.cfg["me_threshold"]
        speech_s = sum(e - s for s, e in regions)
        me_s = sum(e - s for s, e, sc in scored if sc >= threshold)
        detailed = self.lines(audio, regions, scored)
        share = {}
        for s, e, _, line_lang, _ in detailed:
            share[line_lang] = share.get(line_lang, 0) + e - s
        lang = "+".join(sorted(share, key=share.get, reverse=True)) or "-"
        windows_cfg = self.cfg["only_me_windows"]
        segments = []
        for s, e, text, line_lang, speaker in detailed:
            abs_start = start_ms + int(s * 1000)
            if speaker != "me" and in_windows(abs_start, windows_cfg, self.cfg):
                continue  # class mode: only your own words are stored
            segments.append({"start_ms": abs_start, "end_ms": start_ms + int(e * 1000),
                             "speaker": speaker, "lang": line_lang, "text": text})
        span = (start_ms + int(regions[0][0] * 1000), start_ms + int(regions[-1][1] * 1000)) if regions else (None, None)
        if not segments:
            # Speech was heard but no line was clear enough to keep: keep the audio (for keep_audio_days) so the
            # reason can be checked, instead of deleting it unheard.
            dest = self._keep_audio(path, start_ms) if speech_s >= 5 else None
            if dest is None:
                path.unlink(missing_ok=True)
            self.mem.record_chunk(name, start_ms, dur_ms, "empty", int(speech_s * 1000), int(me_s * 1000), lang,
                                  dest, *span)
        else:
            dest = self._keep_audio(path, start_ms)
            self.mem.record_chunk(name, start_ms, dur_ms, "kept", int(speech_s * 1000), int(me_s * 1000),
                                  lang, dest, *span)
            self.mem.add_segments(name, segments)
        log(f"{path.name}: {speech_s:.0f} s speech, {me_s:.0f} s you, {lang}, {len(segments)} lines, "
            f"{getattr(self.engines, 'dropped', 0)} unclear lines dropped, {time.time() - t0:.0f} s; "
            f"pieces: {', '.join(getattr(self.engines, 'routes', []))}")

    def _delete(self, paths):
        for p in paths:
            Path(p).unlink(missing_ok=True)

    def housekeeping(self):
        """Close conversations nobody is adding to, and delete raw audio past its keep date."""
        horizon = now_ms() - 20 * 60_000
        self._delete(self.mem.finalize(horizon))
        try:  # search by meaning: embed whatever is new (lines, notes, facts, reflections, documents)
            import brain
            import embed
            emb = embed.get(self.cfg, self.home)
            if emb is not None:
                brain.index_missing(brain.ensure(self.mem), emb)
        except Exception as e:  # noqa: BLE001 - words-only search keeps working
            log("indexing by meaning failed:", e)
        try:   # a bookmark pressed before its audio was transcribed
            import brain
            brain.apply_bookmarks(brain.ensure(self.mem))
        except Exception as e:  # noqa: BLE001
            log("bookmarks:", e)
        self._drop_pending([r for r in self.mem.pending() if r["speech_end_ms"] < horizon])
        # Audio of chunks with speech but no clear line is kept only briefly (to check why), not keep_audio_days.
        empty_cut = now_ms() - int(float(self.cfg.get("keep_empty_audio_days", 1)) * 86_400_000)
        rows = self.mem.db.execute("SELECT name, audio_path FROM chunks WHERE status='empty' AND audio_path IS NOT NULL "
                                   "AND start_ms < ?", (empty_cut,)).fetchall()
        with self.mem.db:
            for name, audio_path in rows:
                self.mem.db.execute("UPDATE chunks SET audio_path=NULL WHERE name=?", (name,))
        self._delete([p for _, p in rows])
        cutoff = now_ms() - int(self.cfg["keep_audio_days"] * 86_400_000)
        self._delete(self.mem.expire_audio(cutoff))
        for f in (self.home / "audio").rglob("*"):
            if f.is_file() and f.stat().st_mtime * 1000 < cutoff:
                f.unlink()
        for d in (self.home / "audio").iterdir():
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()

    def waiting_chunks(self):
        return sorted((p for p in (self.home / "inbox").iterdir()
                       if p.suffix == ".aac" and not p.name.startswith(".")),
                      key=lambda p: parse_chunk_name(p) or (0, 0))

    def _reload_voiceprint(self):
        """A voice print learned by the command line (transcriber.py enrol) reaches the running service."""
        try:
            mtime = self.voiceprint_path.stat().st_mtime
        except OSError:
            return
        if self.voice and mtime != getattr(self, "_print_mtime", None):
            if getattr(self, "_print_mtime", None) is not None:
                self.voice.load(self.voiceprint_path)
                log("voice print reloaded")
            self._print_mtime = mtime

    def step(self):
        """One unit of work. Returns True if there was something to do."""
        self._reload_voiceprint()
        self._enrol_waiting()
        if self.voice is None or self.voice.me is None:
            if self.cfg["require_voiceprint"]:
                if not self._warned:
                    log("waiting for your voice print: tap 'Teach it my voice' in the app "
                        "(or run: transcriber.py enrol FILE). Audio waits in the inbox until then.")
                    self._warned = True
                return False
        self._warned = False
        self._memos_waiting()
        chunks = self.waiting_chunks()
        if not chunks:
            self.housekeeping()
            return False
        while cpu_temp_c() > self.cfg["max_temp_c"]:
            log(f"Pi at {cpu_temp_c():.0f} °C, pausing a minute")
            time.sleep(60)
        self.process_chunk(chunks[0])
        return True

    def run(self):
        try:
            os.nice(10)
        except OSError:
            pass
        log(f"transcriber watching {self.home / 'inbox'}")
        last_housekeeping = 0
        while True:
            busy = self.step()
            if time.time() - last_housekeeping > 600:
                self.housekeeping()
                self.engines.release_idle(float(self.cfg.get("release_models_after_s", 900)))
                last_housekeeping = time.time()
            if not busy:
                time.sleep(20)


def main(argv):
    if len(argv) >= 2 and argv[0] == "enrol":
        Transcriber().enrol(*argv[1:])
    elif argv and argv[0] == "retranscribe":
        done, before, after = Transcriber().retranscribe(tuple(argv[1:]))
        print(f"{done} chunks transcribed again: {before} lines before, {after} now")
    elif argv and argv[0] == "relabel":
        print(f"{Transcriber().relabel(every_line='--all' in argv)} lines re-marked")
    elif len(argv) >= 2 and argv[0] == "try":
        t = Transcriber()
        audio = decode(argv[1])
        regions = t._regions(audio)
        scored = t.voice.label_windows(audio, regions) if t.voice and t.voice.me is not None else []
        lines = t.lines(audio, regions, scored) if regions else []     # exactly what would be stored
        langs = sorted({l for _, _, _, l, _ in lines})
        print(f"{sum(e - s for s, e in regions):.0f} s of speech, languages {'+'.join(langs) or '-'}; pieces: "
              f"{', '.join(getattr(t.engines, 'routes', []))}; {getattr(t.engines, 'dropped', 0)} unclear lines dropped")
        for s, e, text, lang, who in lines:
            print(f"[{s:6.1f}-{e:6.1f}] {who:5} {lang:2} {text}")
    elif argv and argv[0] == "calibrate":
        t = Transcriber()
        mine = argv[argv.index("--me") + 1:] if "--me" in argv else []
        n = int(argv[1]) if len(argv) > 1 and argv[1].isdigit() else 12
        if mine:   # recordings known to be only you: where your own windows score
            own = [sc for f in mine for a in [decode(f)] for _, _, sc in
                   t.voice.label_windows(a, speech_regions(a, threshold=0.5))]
            if own:
                q = np.percentile(own, [5, 25, 50])
                print(f"your {len(own)} windows from {len(mine)} recordings: 5% below {q[0]:.2f}, a quarter below "
                      f"{q[1]:.2f}, median {q[2]:.2f} (others scored < 0.25 on test audio)")
        rows = t.mem.db.execute("SELECT audio_path FROM chunks WHERE audio_path IS NOT NULL "
                                "ORDER BY start_ms DESC LIMIT ?", (n,)).fetchall()
        scores = []
        for r in rows:
            audio = decode(r["audio_path"])
            scores += [sc for _, _, sc in t.voice.label_windows(audio, speech_regions(audio, threshold=0.5))]
        hist, edges = np.histogram(scores, bins=20, range=(-0.2, 1.0))
        print(f"{len(scores)} windows from {len(rows)} chunks; threshold now {t.cfg['me_threshold']}")
        for h, lo in zip(hist, edges):
            print(f"{lo:5.2f} {'#' * int(60 * h / max(1, hist.max()))}")
        print("Two humps are you (right) and others (left): set me_threshold in the gap between them.")
    elif not argv:
        Transcriber().run()
    else:
        print(__doc__)
        sys.exit(2)


if __name__ == "__main__":
    main(sys.argv[1:])
