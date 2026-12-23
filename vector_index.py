"""Offline multilingual MiniLM embeddings for patent retrieval.

Each passage is truncated at 128 model tokens. Persist a separate vector for
each chunk when indexing long claims. Repeated document IDs are max-pooled.
No model download or hosted inference fallback is used.
"""

from __future__ import annotations

from functools import lru_cache
import hashlib
from pathlib import Path
import threading

_PATH = Path(__file__).resolve().parent / "models"
_DIGESTS = {
    "tokenizer.json": "b60b6b43406a48bf3638526314f3d232d97058bc93472ff2de930d43686fa441",
    "model_quantized.onnx": "66fc00f5f29afcaff34092e1bdd20008ca3918265a82fb9695a551e510cc4ebc",
}
_LOCK = threading.Lock()
_DIM = 384
_BATCH = 1024


def assets_present() -> bool:
    """Check for both optional files without triggering a model load or download."""
    return all((_PATH / filename).is_file() for filename in _DIGESTS)


@lru_cache(maxsize=1)
def _backend():
    try:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        for name, expected in _DIGESTS.items():
            with (_PATH / name).open("rb") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != expected:
                    return None
        tokenizer = Tokenizer.from_file(str(_PATH / "tokenizer.json"))
        if hasattr(tokenizer, "compile"):
            tokenizer = tokenizer.compile()
        config = ort.SessionOptions()
        config.intra_op_num_threads = 2
        config.inter_op_num_threads = 1
        config.add_session_config_entry("session.intra_op.allow_spinning", "0")
        session = ort.InferenceSession(
            str(_PATH / "model_quantized.onnx"), sess_options=config, providers=["CPUExecutionProvider"]
        )
        return np, tokenizer, session
    except Exception:
        # Missing/corrupt assets or incompatible native runtime. Never try an
        # external embedding API or log private source text in the exception.
        return None


def embed(text: str) -> bytes:
    """Return a normalized little-endian float32 vector or b'' if unavailable."""
    if not text or not text.strip():
        return b""
    with _LOCK:
        backend = _backend()
        if backend is None:
            return b""
        np, tokenizer, session = backend
        try:
            tokens = tokenizer.encode(text[:16384])
            mask = np.asarray([tokens.attention_mask], dtype=np.int64)
            features = {
                "input_ids": np.asarray([tokens.ids], dtype=np.int64),
                "attention_mask": mask,
                "token_type_ids": np.asarray([tokens.type_ids], dtype=np.int64),
            }
            hidden = session.run(["last_hidden_state"], features)[0][0]
            # Mean pooling over non-padding tokens, then L2 normalization.
            pooled = hidden[mask[0].astype(bool)].mean(axis=0)
            length = np.linalg.norm(pooled)
            if pooled.shape != (_DIM,) or not np.isfinite(length) or length <= 0:
                return b""
            return (pooled / length).astype("<f4", copy=False).tobytes()
        except Exception:
            return b""


def rank(text: str, rows: list[tuple[int, bytes]]) -> list[tuple[int, float]]:
    """Order document IDs by best matching chunk. Scores are cosine similarities."""
    if not rows:
        return []
    encoded = embed(text)
    if not encoded:
        return []
    import numpy as np

    query = np.frombuffer(encoded, "<f4")
    best = {}
    for start in range(0, len(rows), _BATCH):
        valid = [
            (i, b)
            for i, b in rows[start : start + _BATCH]
            if isinstance(b, (bytes, bytearray, memoryview)) and len(b) == _DIM * 4
        ]
        if not valid:
            continue
        matrix = np.frombuffer(b"".join(b for _, b in valid), "<f4").reshape(-1, _DIM)
        with np.errstate(invalid="ignore", over="ignore", divide="ignore"):
            scores = np.einsum("ij,j->i", matrix, query) / np.linalg.norm(matrix, axis=1)
        for (doc_id, _), score in zip(valid, scores):
            if np.isfinite(score):
                best[doc_id] = max(best.get(doc_id, -1.0), min(1.0, float(score)))
    return sorted(best.items(), key=lambda x: x[1], reverse=True)
