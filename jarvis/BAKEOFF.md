# Which speech model transcribes Hindi and Hinglish on the Pi?

Run on 1–2 January 2027. **Decision: Whisper `small` for English, Whisper-Hindi2Hinglish-Apex for
Hindi and mixed speech.** Tara is the most accurate on Hindi but about six times slower; it is the
candidate for a later "better pass" on the laptop or Tara's hosted service, not for the Pi.

## Method

- **Audio**: three ~2-minute clips from a public dataset (`auraCodes/indian-english-hindi-tts-60min` on
  Hugging Face): an NPTEL thermodynamics lecture (Indian English), a Hindi YouTube talk, and a
  clip that alternates Hindi and English every few seconds. Converted to exactly what the phone sends:
  AAC, 16 kHz mono, 32 kbps.
- **Two scores**, both errors per 100 (lower is better):
  - *Spelling-independent*: both texts put into Latin letters and reduced to consonants, so "hai",
    "hain" and "है", or "poora" and "pura", count as the same word. This is the fair one across models
    that write Hindi in Devanagari and Apex, which writes it in Latin.
  - *Word error rate* in the reference's own scripts (Devanagari + Latin).
- **Speed**: seconds of computing per second of audio, 4 threads on the cloud CPU. The Pi 5 is slower;
  a rough guess is two to four times.
- Models that lack fine timestamps (Srota, Tara) were fed speech in pieces of at most 12 s. At 28 s
  their transcripts were cut short, because these decoders stop at about 440 tokens and Hindi in
  Devanagari uses several tokens per word.

## Results

| Model | Hindi | Mixed | English | Speed (Hindi / mixed / English) | Runs on the Pi? |
|---|---|---|---|---|---|
| Whisper `small` | 43 (WER 78) | 50 (70) | **2.6** (6.5) | 2.4 / 1.0 / 0.11 | yes, English only |
| **Whisper-Hindi2Hinglish-Apex** | **3.6** | **4.6** | 5.2 (19) | **0.23 / 0.20 / 0.17** | **yes** |
| Tara (mixed-code mode) | **1.9** (6.8) | 5.9 (8.6) | 11.5 (23) | 1.3 / 0.93 / 0.61 | too slow |
| Srota (Qwen3-ASR 0.6B) | 24 (40) | 7.6 (18) | 20 (29) | ~1.0 / 0.54 / 0.27 | slow, needs PyTorch |
| Shunya zero-stt-hinglish | 41 (60) | 45 (60) | 43 (64) | 4.3 / 1.4 / 7.7 | no |
| Whisper `large-v3` | WER 21 (clean audio) | | WER 3.6 | ~17 on Hindi | no |

Apex writes Hindi in Latin letters ("Jo samaaj mein jaisi paristhitiyaan hoti hain"), so its word error
rate against Devanagari references is meaningless; the spelling-independent score is the fair one.
It keeps English sentences in English inside Hindi speech. With `language="hi"` it turns English into
garbage, so it runs with `language="en"`. It has no fine timestamps, so Jarvis runs it once per speech
turn; that also made its text slightly better.

## How it runs

- `common.py` → `engines`: English to `small`; everything else to `models/apex-ct2-int8`.
- The "Build Jarvis models" workflow converts Apex (Apache-2.0, revision pinned) to CTranslate2 int8 and
  publishes it in the `jarvis-models` release; `install.sh` downloads it and checks its SHA-256.
- The transcriber also supports Qwen3-ASR (`"kind": "qwen-asr"`) and Tara-style mixed-code Whisper
  (`"kind": "mixedcode"`) engines, for a laptop or a later, faster Pi.

## Limits

Two speakers (the mixed clip reuses them), about six minutes of audio, a cloud CPU. Real phone-in-pocket audio will be worse for
every model. The first day of real recordings on the Pi is the actual test.
