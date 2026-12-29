"""A small embedding model (BGE-small) that runs inside Nova's own process. On AWS it stands in for EmbeddingGemma,
which needs an Ollama server: so there, nothing extra has to run, be called over the network or be paid for.

    python nova/bge.py      download the model once (134 MB). The Docker build does the same.
"""

import hashlib
import os
import urllib.request
from pathlib import Path

NAME = "bge-small-en-v1.5"      # https://huggingface.co/BAAI/bge-small-en-v1.5, MIT license
SOURCE = f"https://huggingface.co/BAAI/{NAME}/resolve/5c38ec7c405ec4b44b94cc5a9bb96e735b38267a/"
FILES = {   # with their SHA-256 checksums: exactly these files and no others
    "onnx/model.onnx": "828e1496d7fabb79cfa4dcd84fa38625c0d3d21da474a00f08db0f559940cf35",
    "tokenizer.json": "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66",
}
FOLDER = Path(__file__).resolve().parents[1] / "data" / "models" / NAME


def download(folder=FOLDER):
    folder.mkdir(parents=True, exist_ok=True)
    for name, checksum in FILES.items():
        path = folder / name.rpartition("/")[2]
        if not path.exists():
            with urllib.request.urlopen(SOURCE + name, timeout=60) as answer:
                data = answer.read()
            if hashlib.sha256(data).hexdigest() != checksum:
                raise SystemExit(f"{SOURCE + name} is not the expected file, so it was not saved.")
            path.write_bytes(data)


class BgeEmbeddings:
    def __init__(self, folder=FOLDER):
        os.environ["ORT_DISABLE_TELEMETRY"] = "1"       # otherwise it reports to Microsoft; has to be set before the import
        import onnxruntime
        from tokenizers import Tokenizer, Truncation
        tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        tokenizer.truncation = Truncation(max_length=512)       # the model cannot read more at once
        self.tokenizer = tokenizer.compile()
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 1        # Lambda gives about one processor; more threads would only wait for it
        self.model = onnxruntime.InferenceSession(str(folder / "model.onnx"), options,
                                                  providers=["CPUExecutionProvider"])

    def _embed(self, text):
        import numpy as np
        t = self.tokenizer.encode(text)
        tokens, = self.model.run(["last_hidden_state"], {
            "input_ids": np.array([t.ids], dtype=np.int64),
            "attention_mask": np.array([t.attention_mask], dtype=np.int64),
            "token_type_ids": np.array([t.type_ids], dtype=np.int64)})
        return tokens[0, 0].tolist()                # the first token's vector stands for the whole text

    def documents(self, passages):
        return [self._embed(f"{p.heading}\n{p.text}") for p in passages]

    def query(self, text):
        return self._embed(f"Represent this sentence for searching relevant passages: {text}")    # as in its training


if __name__ == "__main__":
    download()
