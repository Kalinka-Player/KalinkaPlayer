#!/usr/bin/env python3
"""Build the ground-truth JSONL for the per-library AI-search benchmark.

One record per track, from metadata only: title, artist, album, the album's
genre tag, the release year and the curated artist labels of
``queries.json``. The model's own outputs (mood valence/arousal, the CLAP
vectors) are left out on purpose: they cannot judge the search they feed.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path

#: Most specific first: the original release, then the recording, then the
#: edition's own year.
YEAR_COLUMNS = ("al.original_year", "t.recording_year", "al.year")


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def track_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every track with its metadata. A year column an older database lacks
    is skipped rather than failing the build."""
    present = {"t": _columns(conn, "tracks"), "al": _columns(conn, "albums")}
    years = [c for c in YEAR_COLUMNS if c.split(".")[1] in present[c.split(".")[0]]]
    year = f"COALESCE({', '.join(years + ['NULL'])})"
    conn.row_factory = sqlite3.Row
    return conn.execute(
        f"""
        SELECT
          t.id                          AS track_id,
          t.title                       AS title,
          ar.name                       AS artist,
          al.title                      AS album,
          LOWER(COALESCE(al.genre, '')) AS album_genre,
          {year}                        AS year,
          t.embedding_clap_audio IS NOT NULL AS has_audio_emb,
          t.embedding_clap_text  IS NOT NULL AS has_text_emb
        FROM tracks t
        LEFT JOIN artists ar ON ar.id = t.artist_id
        LEFT JOIN albums  al ON al.id = t.album_id
        ORDER BY t.id
        """
    ).fetchall()


def truth_record(row: sqlite3.Row, artist_labels: dict[str, list[str]]) -> dict:
    artist = row["artist"] or ""
    return {
        "track_id": row["track_id"],
        "title": row["title"],
        "artist": artist,
        "album": row["album"],
        "album_genre": row["album_genre"],
        "year": row["year"] or None,
        "artist_labels": artist_labels.get(artist, []),
        "has_audio_embedding": bool(row["has_audio_emb"]),
        "has_text_embedding": bool(row["has_text_emb"]),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=os.environ.get(
        "KALINKA_DB", os.path.expanduser("~/kalinka/var/lib/kalinka/localfiles.db")))
    ap.add_argument("--queries", default=str(Path(__file__).resolve().parent.parent / "queries.json"))
    ap.add_argument("--out", default="tmp/ai_search_eval/ground_truth.jsonl")
    args = ap.parse_args()

    if not Path(args.db).is_file():
        sys.stderr.write(f"No database at {args.db}\n")
        return 1
    artist_labels = json.loads(Path(args.queries).read_text(encoding="utf-8")).get("artist_labels", {})
    conn = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    try:
        rows = track_rows(conn)
    finally:
        conn.close()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(truth_record(row, artist_labels), ensure_ascii=False) + "\n")
    sys.stderr.write(f"Wrote {len(rows)} records to {out_path}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
