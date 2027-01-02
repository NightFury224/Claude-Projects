#!/usr/bin/env python3
"""Search by meaning: multilingual-e5-small (int8 ONNX) turns text into 384-number vectors, so a
question finds lines with the same meaning in any script: "kal lab mein kya hua" also finds
"yesterday in the lab" and "कल लैब में".

Runs on onnxruntime and tokenizers (both already installed with faster-whisper). ~120 MB on disk.
  embed.py backfill      embed everything stored so far (run once after installing)
"""
import sys
from pathlib import Path

from common import HOME, config

DIM = 384


class Embedder:
    def __init__(self, folder):
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer
        folder = Path(folder)
        self.np = np
        self.tok = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tok.enable_truncation(256)
        self.tok.enable_padding()
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        self.sess = ort.InferenceSession(str(folder / "model_quantized.onnx"), opts,
                                         providers=["CPUExecutionProvider"])
        self.inputs = [i.name for i in self.sess.get_inputs()]

    def _run(self, texts):
        np = self.np
        out_all = []
        for i in range(0, len(texts), 16):
            enc = self.tok.encode_batch(texts[i:i + 16])
            ids = np.array([e.ids for e in enc], dtype=np.int64)
            mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
            feed = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self.inputs:
                feed["token_type_ids"] = np.zeros_like(ids)
            hidden = self.sess.run(None, feed)[0]
            v = (hidden * mask[..., None]).sum(1) / mask.sum(1, keepdims=True)
            out_all.append(v / np.linalg.norm(v, axis=1, keepdims=True))
        return np.concatenate(out_all).astype(np.float32) if out_all else np.zeros((0, DIM), np.float32)

    def passages(self, texts):
        return self._run([f"passage: {t}" for t in texts])

    def query(self, text):
        return self._run([f"query: {text}"])[0]


_cache = {}


def get(cfg=None, home=HOME):
    """The embedder if its model is installed, else None (search then uses words only)."""
    cfg = cfg or config()
    folder = Path(home) / cfg.get("embed_model", "models/e5-small")
    if not (folder / "model_quantized.onnx").exists():
        return None
    key = str(folder)
    if key not in _cache:
        try:
            _cache[key] = Embedder(folder)
        except Exception as e:  # noqa: BLE001 - missing packages: words-only search still works
            print(f"search by meaning unavailable: {e}", file=sys.stderr)
            _cache[key] = None
    return _cache[key]


def backfill():
    import brain
    from memory import Memory
    emb = get()
    if emb is None:
        raise SystemExit("embedding model not installed (run install.sh)")
    mem = Memory(HOME / "memory.db")
    n = brain.index_missing(mem, emb)
    print(f"indexed {n} items")


if __name__ == "__main__":
    if sys.argv[1:] == ["backfill"]:
        backfill()
    else:
        print(__doc__)
