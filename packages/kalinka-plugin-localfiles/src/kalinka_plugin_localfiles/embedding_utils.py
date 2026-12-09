"""Shared vector utilities for embedder and searcher.

CLAP embeddings are unit L2-normalised vectors stored as symmetric int8
(4x smaller than float32, ~no recall loss): q = round(clip(v, -CAP, CAP) * 127/CAP).
The scale is fixed, not calibrated per corpus: a query is quantized on its own
and must land on the same integer grid as the stored vectors. sqlite-vec runs
KNN on int8 directly, so vectors are never dequantized for search.
"""

from __future__ import annotations

# Per-component clip bound, with headroom over the observed absmax (~0.223);
# components beyond CAP saturate at ±127. Changing CAP/dtype/dim changes the
# stored byte format — bump CLAP_EMBED_FORMAT_VERSION when it does.
CLAP_INT8_CAP = 0.25
CLAP_INT8_SCALE = 127.0 / CLAP_INT8_CAP

# CLAP model generation. Keys embedding_jobs.model_version, so bumping it
# reschedules every embed job. Independent of (and need not match)
# CLAP_EMBED_FORMAT_VERSION below, which governs the on-disk vector format;
# a stored-format change must bump both. v5 uses the distilled MN10 audio encoder.
CLAP_MODEL_VERSION = 5

# SHA-256 of the encoder weights a database embedded with before it recorded
# them in embedding_encoders: the MN10 prototype of generation 5 and the fp32
# text encoder of clap-onnx-v2. Older generations are rebuilt whatever these say.
CLAP_ENCODERS_BEFORE_RECORDING = {
    "clap_audio": "aa29e7b83e020e07682bb37b72a0e611eed662ff9c9e8d71ccc01fbe647419cc",
    "clap_text": "da42ffab77e0fa12e29ea4d06b7437e2891cfe650caef4f84597d2d76c2a979e",
}

# Stored CLAP vector format, recorded in PRAGMA user_version. On a mismatch the
# schema layer rebuilds the typed vec0 tables and clears embedding blobs so the
# embedder recomputes them. 0/unset = legacy float32; 2 = int8 symmetric.
CLAP_EMBED_FORMAT_VERSION = 2

# Mood (valence/arousal) head version. Drives the versioned artifact names
# (va_head_v{N}.onnx / mood_index_v{N}.npz) and a startup migration: on a change,
# init_db clears tracks.mood_valence/arousal so the embedder recomputes (V,A)
# with the new head. Bump when shipping a new head/index.
VA_HEAD_VERSION = 1


def encode_embedding(vector) -> bytes:
    """Quantize a (normalised) float embedding to int8 bytes for storage."""
    import numpy as np

    v = np.asarray(vector, dtype=np.float32)
    q = np.clip(np.round(v * CLAP_INT8_SCALE), -127.0, 127.0).astype(np.int8)
    return q.tobytes()


def decode_embedding(blob: bytes):
    """Dequantize stored int8 bytes to a float32 vector for mean-pooling
    track vectors into album/artist aggregates."""
    import numpy as np

    return np.frombuffer(blob, dtype=np.int8).astype(np.float32) / CLAP_INT8_SCALE


def normalise(v) -> "object":
    import numpy as np

    norm = np.linalg.norm(v)
    return v / norm if norm > 0 else v
