#!/usr/bin/env python3
"""Desk voice: a USB speakerphone on the Pi. Say "Hey Jarvis" (or "OK Jarvis"), then your question, in
English, Hindi or Marathi.

  wake word   sherpa-onnx keyword spotter (a 3.3M-parameter zipformer; runs all the time, locally, and keeps
              nothing: audio before the wake word is never stored or sent anywhere)
  question    recorded until you stop talking (Silero VAD), transcribed by the same engines as everything else
  answer      timers, the time and "remember that ..." are handled on the Pi; anything else goes to your memory
              (ask.py: Claude with the moments it needs) and is read out by Piper, in Hindi for Devanagari text

  desk.py            run (what jarvis-desk.service does)
  desk.py say TEXT   test the speaker
  desk.py devices    list microphones and speakers (set "desk": {"mic": "plughw:2,0", ...} in config.json)

Enable it once the speakerphone is plugged in: systemctl --user enable --now jarvis-desk
"""
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
import wave
from datetime import datetime
from pathlib import Path

import numpy as np

from common import HOME, config, tz

SR = 16000
MODELS = HOME / "models" / "desk"
KWS_DIR = "sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01"
KEYWORDS = "▁HE Y ▁JA R VI S @HEY_JARVIS\n▁O K ▁JA R VI S @OK_JARVIS\n"
DEFAULTS = {"mic": "default", "speaker": "default", "voice_en": "voices/en_US-lessac-medium.onnx",
            "voice_hi": "voices/hi_IN-pratham-medium.onnx", "max_question_s": 15,
            "wait_s": 5, "threads": 2}
CITES = re.compile(r"\s*\[(?:#\d+|[A-Z]\d+|[A-Z])\]")
DEVANAGARI = re.compile(r"[\u0900-\u097F]")
NUMBERS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
           "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "forty-five": 45, "sixty": 60, "ek": 1, "do": 2,
           "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5, "das": 10, "pandrah": 15, "bees": 20, "tees": 30}


def settings(cfg=None):
    return {**DEFAULTS, **((cfg or config()).get("desk") or {})}


def resample(x, sr):
    if sr == SR:
        return x.astype(np.float32)
    n = int(len(x) * SR / sr)
    return np.interp(np.linspace(0, len(x), n, endpoint=False), np.arange(len(x)), x).astype(np.float32)


# ------------------------------------------------------------------ what to do with a question
def intent(text):
    """Things answered on the Pi without a model: timers, the time, remember. -> (kind, value) or None."""
    t = text.lower().strip(" .?!")
    m = re.search(r"(\d+|[a-z-]+)\s*(second|sec|minute|min|hour|ghant|minat|second)\w*", t)
    if m and re.search(r"timer|alarm|remind me in|baad\s+(?:bata|yaad)|ka timer", t):
        n = int(m.group(1)) if m.group(1).isdigit() else NUMBERS.get(m.group(1))
        if n:
            unit = m.group(2)
            secs = n * (3600 if unit.startswith(("hour", "ghant")) else 1 if unit.startswith("sec") else 60)
            return "timer", secs
    if re.search(r"what(?:'s| is) the time|what time is it|kitne baje|kitna baja|time kya hua|kiti vajle", t):
        return "time", None
    m = re.match(r"(?:remember|yaad rakh(?:na)?|note)(?: that| ki| karo)?\s+(.+)", text.strip(), re.I)
    if m:
        return "remember", m.group(1).strip(" .")
    return None


def spoken(text):
    """An answer as it should be read out: no citation marks, no markdown, short."""
    text = CITES.sub("", text)
    text = re.sub(r"[*_`#>]+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    sentences = re.split(r"(?<=[.!?।])\s+", text)
    return " ".join(sentences[:4])


class Desk:
    def __init__(self, cfg=None, home=HOME, speak=None, answer=None, transcribe=None, chime=None):
        self.cfg, self.home = cfg or config(), Path(home)
        self.s = settings(self.cfg)
        self._speak, self._answer, self._transcribe = speak, answer, transcribe
        self.chime = chime or (lambda: self.play_tone(880, 0.12))
        self.timers = []

    # ---------------------------------------------------------------- models
    def load(self):
        import sherpa_onnx as so
        k = MODELS / KWS_DIR
        (MODELS / "keywords.txt").write_text(KEYWORDS, encoding="utf-8")
        self.kws = so.KeywordSpotter(tokens=str(k / "tokens.txt"),
                                     encoder=str(k / "encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
                                     decoder=str(k / "decoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
                                     joiner=str(k / "joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx"),
                                     keywords_file=str(MODELS / "keywords.txt"), num_threads=int(self.s["threads"]))
        vc = so.VadModelConfig()
        vc.silero_vad.model = str(MODELS / "silero_vad.onnx")
        vc.silero_vad.min_silence_duration = 0.9
        vc.sample_rate = SR
        self.vad_config = vc
        return self

    def voices(self):
        if not hasattr(self, "_voices"):
            try:
                from piper_tts import PiperVoice
            except ImportError:
                from piper import PiperVoice
            self._voices = {}
            for key in ("en", "hi"):
                path = MODELS / self.s[f"voice_{key}"]
                if path.exists():
                    self._voices[key] = PiperVoice.load(str(path))
        return self._voices

    # ---------------------------------------------------------------- sound out
    def play(self, wav_path):
        subprocess.run(["aplay", "-q", "-D", self.s["speaker"], str(wav_path)], check=False)

    def play_tone(self, hz, secs):
        t = np.arange(int(SR * secs)) / SR
        tone = (0.3 * np.sin(2 * np.pi * hz * t) * np.minimum(1, (secs - t) * 40)).astype(np.float32)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            with wave.open(f.name, "wb") as w:
                w.setnchannels(1), w.setsampwidth(2), w.setframerate(SR)
                w.writeframes((tone * 32767).astype(np.int16).tobytes())
        self.play(f.name)
        Path(f.name).unlink(missing_ok=True)

    def speak(self, text):
        if self._speak:
            return self._speak(text)
        text = spoken(text)
        voices = self.voices()
        voice = voices.get("hi") if DEVANAGARI.search(text) and "hi" in voices else voices.get("en")
        if not voice or not text:
            return
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            with wave.open(f.name, "wb") as w:
                voice.synthesize_wav(text, w)
        self.play(f.name)
        Path(f.name).unlink(missing_ok=True)

    # ---------------------------------------------------------------- one question
    def transcribe(self, audio):
        if self._transcribe:
            return self._transcribe(audio)
        import transcriber
        from voice import speech_regions
        if not hasattr(self, "engines"):
            self.engines = transcriber.Engines(self.cfg, self.home)
        regions = speech_regions(audio) or [(0.0, len(audio) / SR)]
        _, lines = self.engines.transcribe(audio, regions)
        return " ".join(t for _, _, t in lines).strip()

    def answer(self, question):
        if self._answer:
            return self._answer(question)
        import ask
        from memory import Memory
        mem = Memory(self.home / "memory.db")
        try:
            return ask.answer(mem, question, self.cfg)["answer"]
        finally:
            mem.close()

    def handle(self, audio):
        question = self.transcribe(audio)
        if not question:
            return self.speak("Sorry, I didn't catch that.")
        what = intent(question)
        if what and what[0] == "timer":
            secs = what[1]
            timer = threading.Timer(secs, self.ring, args=(secs,))
            timer.daemon = True
            timer.start()
            self.timers.append(timer)
            mins = secs // 60
            return self.speak(f"Timer set for {mins} minute{'s' if mins != 1 else ''}." if secs >= 60 else f"Timer set for {secs} seconds.")
        if what and what[0] == "time":
            return self.speak(datetime.now(tz(self.cfg)).strftime("It's %I:%M %p.").replace(" 0", " "))
        if what and what[0] == "remember":
            from memory import Memory
            mem = Memory(self.home / "memory.db")
            try:
                mem.add_note(what[1], int(time.time() * 1000), source="desk")
            finally:
                mem.close()
            return self.speak("Saved.")
        try:
            reply = self.answer(question)
        except Exception as e:  # noqa: BLE001 - say so rather than stay silent
            reply = f"I couldn't get an answer: {e}"
        return self.speak(reply)

    def ring(self, secs):
        for _ in range(3):
            self.play_tone(988, 0.25)
            time.sleep(0.15)
        self.speak("Your timer is done.")

    # ---------------------------------------------------------------- the loop
    def listen(self, frames):
        """frames: an iterator of float32 16 kHz chunks (the mic, or a test file). Returns questions handled."""
        import sherpa_onnx as so
        stream = self.kws.create_stream()
        handled = 0
        frames = iter(frames)
        for chunk in frames:
            stream.accept_waveform(SR, chunk)
            while self.kws.is_ready(stream):
                self.kws.decode_stream(stream)
                if self.kws.get_result(stream):
                    self.kws.reset_stream(stream)
                    self.chime()
                    audio = self.record(frames, so)
                    if audio is not None:
                        self.handle(audio)
                        handled += 1
                    else:
                        self.play_tone(440, 0.1)
                    stream = self.kws.create_stream()
        return handled

    def record(self, frames, so):
        """After the wake word: from the first speech until 0.9 s of silence (or max_question_s)."""
        vad = so.VoiceActivityDetector(self.vad_config, buffer_size_in_seconds=60)
        got, waited, buf = [], 0.0, np.zeros(0, np.float32)
        limit, wait = float(self.s["max_question_s"]), float(self.s["wait_s"])
        heard = False
        for chunk in frames:
            buf = np.concatenate([buf, chunk])
            while len(buf) >= 512:
                vad.accept_waveform(buf[:512])
                buf = buf[512:]
            waited += len(chunk) / SR
            heard = heard or vad.is_speech_detected()
            while not vad.empty():
                got.append(np.array(vad.front.samples, dtype=np.float32))
                vad.pop()
            if got and not vad.is_speech_detected():
                break
            if (not heard and waited > wait) or waited > limit:
                break
        vad.flush()
        while not vad.empty():
            got.append(np.array(vad.front.samples, dtype=np.float32))
            vad.pop()
        return np.concatenate(got) if got else None


def mic_frames(device, chunk_s=0.1):
    p = subprocess.Popen(["arecord", "-q", "-D", device, "-f", "S16_LE", "-r", str(SR), "-c", "1", "-t", "raw"],
                         stdout=subprocess.PIPE)
    size = int(SR * chunk_s) * 2
    try:
        while True:
            data = p.stdout.read(size)
            if not data:
                return
            yield np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768
    finally:
        p.kill()


def main(argv):
    cfg = config()
    desk = Desk(cfg)
    if argv and argv[0] == "say":
        return desk.speak(" ".join(argv[1:]) or "Hello, this is Jarvis.")
    if argv and argv[0] == "devices":
        subprocess.run(["arecord", "-l"])
        subprocess.run(["aplay", "-l"])
        return
    desk.load()
    print("listening for 'Hey Jarvis'", file=sys.stderr, flush=True)
    while True:
        desk.listen(mic_frames(desk.s["mic"]))
        time.sleep(2)          # the microphone went away (unplugged?): try again


if __name__ == "__main__":
    main(sys.argv[1:])
