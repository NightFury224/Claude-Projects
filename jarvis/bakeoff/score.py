#!/usr/bin/env python3
"""Score transcripts the way jarvis/BAKEOFF.md does, so tests on the Pi compare with the bake-offs.

Both texts are put into Latin letters and reduced to consonants ("hai", "hain" and "है", or "poora" and "pura",
count the same), then compared two ways, as errors per 100:
  skeleton CER   character errors on those skeletons: the bake-off tables' number
  skeleton WER   word errors on the same skeletons
  WER            word errors in the reference's own scripts
  joined CER     skeleton CER with spaces removed, so "lab madhe" and "लॅबमध्ये" match (Marathi joins them)
Same normalising as the bake-offs, plus digits 0-10 read as English words ("4" = "four").

  pip install jiwer indic_transliteration      (once, in any venv)
  python3 score.py memos [N]     the last N voice memos in ~/jarvis/memos/done against sentences.txt, in order
  python3 score.py "REF" "HYP"   one pair
"""
import json
import re
import sys
import unicodedata
from pathlib import Path

import jiwer
from indic_transliteration import sanscript

FILLERS = {"uh", "um", "uhm", "er", "erm", "ah", "hmm", "mm"}
NUMBERS = {"0": "zero", "1": "one", "2": "two", "3": "three", "4": "four", "5": "five", "6": "six", "7": "seven",
           "8": "eight", "9": "nine", "10": "ten"}


def normalise(text):
    text = unicodedata.normalize("NFC", text.lower())
    text = "".join(ch if unicodedata.category(ch)[0] in "LMN" else " " for ch in text)
    return " ".join(NUMBERS.get(w, w) for w in text.split() if w not in FILLERS)


def skeleton(text):
    """Script- and spelling-independent form: Latin letters, consonants only (as in the bake-offs)."""
    text = sanscript.transliterate(normalise(text), sanscript.DEVANAGARI, sanscript.ITRANS)
    text = text.replace(".n", "n").replace("M", "n").replace("~N", "n").replace(".h", "")
    text = text.lower()
    for a, b in (("sh", "s"), ("ph", "f"), ("f", "p"), ("w", "v"), ("z", "j"), ("q", "k"), ("x", "ks"),
                 ("ck", "k"), ("c", "ch")):
        text = text.replace(a, b)
    words = []
    for w in re.sub(r"[^a-z ]", " ", text).split():
        w = w.replace("h", "") if len(w) > 1 else w
        core = w[0] + re.sub(r"[aeiouy]", "", w[1:]) if w else w
        words.append(re.sub(r"(.)\1+", r"\1", core))
    return " ".join(words)


def score(ref, hyp):
    r, h = normalise(ref) or "-", normalise(hyp) or "-"
    rs, hs = skeleton(ref) or "-", skeleton(hyp) or "-"
    return {"skeleton_cer": round(100 * jiwer.cer(rs, hs), 1), "skeleton_wer": round(100 * jiwer.wer(rs, hs), 1),
            "joined_cer": round(100 * jiwer.cer(rs.replace(" ", "") or "-", hs.replace(" ", "") or "-"), 1),
            "wer": round(100 * jiwer.wer(r, h), 1), "words": len(r.split())}


def main(argv):
    if argv and argv[0] == "memos":
        n = int(argv[1]) if len(argv) > 1 else 5
        refs = [l.strip() for l in (Path(__file__).parent / "sentences.txt").read_text(encoding="utf-8").splitlines() if l.strip()]
        done = sorted((Path.home() / "jarvis" / "memos" / "done").glob("*.json"), key=lambda p: p.stem)[-n:]
        total = {"skeleton_cer": 0.0, "words": 0}
        for ref, path in zip(refs, done):
            memo = json.loads(path.read_text(encoding="utf-8"))
            s = score(ref, memo.get("text", ""))
            total["skeleton_cer"] += s["skeleton_cer"] * s["words"]
            total["words"] += s["words"]
            print(f"{path.stem}: {s}  routed {memo.get('lang', '?')} {memo.get('pieces', '')}\n  ref: {ref}\n  got: {memo.get('text', '')}")
        if total["words"]:
            print(f"overall skeleton CER (word-weighted): {total['skeleton_cer'] / total['words']:.1f}")
    elif len(argv) == 2:
        print(score(argv[0], argv[1]))
    else:
        print(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
