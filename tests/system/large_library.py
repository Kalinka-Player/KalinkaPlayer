"""A library the size a long-time user has, without their music.

Thousands of short tagged FLAC files laid out as albums, which the real
indexer then indexes, and a way to mark the result as a settled library:
enriched and CLAP-embedded, as one is after its first days. Enriching and
embedding that many tracks for real would take a day and tens of thousands
of MusicBrainz requests.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import numpy as np
import soundfile
import sqlite_vec
from kalinka_plugin_localfiles.embedder.clap_onnx import ClapOnnxModel
from kalinka_plugin_localfiles.embedding_utils import CLAP_MODEL_VERSION, encode_embedding

from library_files import tag_as_settled

TRACKS_PER_ALBUM = 12
ALBUMS_PER_ARTIST = 3

_SAMPLE_RATE = 44100
_SECONDS = 2
_CLAP_DIMS = 512


def _template(directory: Path) -> Path:
    """Two seconds of silence, which FLAC stores in a few hundred bytes:
    nothing listens to these tracks, and there are thousands of them."""
    path = directory / "synthetic-template.flac"
    if not path.exists():
        silence = np.zeros((_SAMPLE_RATE * _SECONDS, 2), dtype="float32")
        soundfile.write(str(path), silence, _SAMPLE_RATE, format="FLAC")
    return path


def plant_synthetic_library(root: Path, tracks: int, scratch: Path) -> None:
    """Fill ``root`` with ``tracks`` tagged files, twelve to an album and
    three albums to an artist.
    """
    template = _template(scratch)
    planted = 0
    album = 0
    while planted < tracks:
        artist_name = f"Synthetic Artist {album // ALBUMS_PER_ARTIST:04d}"
        album_name = f"Synthetic Album {album:04d}"
        folder = root / artist_name / album_name
        folder.mkdir(parents=True, exist_ok=True)
        for number in range(1, min(TRACKS_PER_ALBUM, tracks - planted) + 1):
            title = f"Song {album:04d}-{number:02d}"
            path = folder / f"{number:02d} {title}.flac"
            shutil.copyfile(template, path)
            tag_as_settled(path, artist=artist_name, album=album_name, title=title, number=number)
            planted += 1
        album += 1


def mark_settled(db_path: Path, models_dir: Path) -> None:
    """Mark every indexed artist, album and track enriched, and every track
    embedded by both CLAP stages. The server must be stopped.

    @param db_path The library's database.
    @param models_dir The server's model directory, whose encoders the
        embeddings are recorded as made by.
    """
    conn = sqlite3.connect(db_path)
    try:
        conn.enable_load_extension(True)
        conn.load_extension(sqlite_vec.loadable_path())
        conn.enable_load_extension(False)
        for table in ("artists", "albums", "tracks"):
            conn.execute(f"UPDATE {table} SET enriched = 1")
        # A done job whose track holds no embedding is queued again at startup.
        ids = [row[0] for row in conn.execute("SELECT id FROM tracks")]
        vectors = np.random.default_rng(0).standard_normal((len(ids), 2, _CLAP_DIMS))
        vectors /= np.linalg.norm(vectors, axis=-1, keepdims=True)
        blobs = [(encode_embedding(audio), encode_embedding(text)) for audio, text in vectors]
        conn.executemany(
            "UPDATE tracks SET embedding_clap_audio = ?, embedding_clap_text = ?,"
            " embedding_version = ?, embedded_at = CURRENT_TIMESTAMP,"
            " mood_valence = 0.0, mood_arousal = 0.0 WHERE id = ?",
            [(audio, text, CLAP_MODEL_VERSION, track_id) for track_id, (audio, text) in zip(ids, blobs)],
        )
        for stage, vec_table in enumerate(("vec_tracks_clap", "vec_tracks_clap_text")):
            conn.execute(f"DELETE FROM {vec_table}")
            conn.executemany(
                f"INSERT INTO {vec_table} (track_id, embedding) VALUES (?, vec_int8(?))",
                [(track_id, pair[stage]) for track_id, pair in zip(ids, blobs)],
            )
        conn.execute(
            """
            INSERT OR IGNORE INTO embedding_jobs
                (entity_type, entity_id, stage, status, model_version)
            SELECT 'track', t.id, s.stage, 'done', ?
            FROM tracks t,
                 (SELECT 'clap_audio' AS stage UNION ALL SELECT 'clap_text') s
            """,
            (CLAP_MODEL_VERSION,),
        )
        # A stage whose recorded encoder is not the one loaded is embedded again.
        encoders = ClapOnnxModel(str(models_dir))
        conn.executemany(
            "INSERT INTO embedding_encoders (stage, sha256) VALUES (?, ?)"
            " ON CONFLICT(stage) DO UPDATE SET sha256 = excluded.sha256",
            [
                (stage, encoders.encoder_digest(f"{stage}_encoder"))
                for stage in ("clap_audio", "clap_text")
            ],
        )
        conn.commit()
    finally:
        conn.close()
