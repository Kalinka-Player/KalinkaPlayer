"""Ground truth from a database made by the current schema."""

import asyncio
import json
import sqlite3
import sys

import pytest

import build_ground_truth

db_schema = pytest.importorskip("kalinka_plugin_localfiles.db_schema")


@pytest.fixture
def library(tmp_path):
    path = tmp_path / "localfiles.db"
    asyncio.run(db_schema.init_db(str(path)))
    conn = sqlite3.connect(path)
    with conn:
        conn.executemany("INSERT INTO artists (id, name) VALUES (?, ?)",
                         [("ar1", "Pink Floyd"), ("ar2", "Кино")])
        conn.executemany(
            "INSERT INTO albums (id, title, artist_id, year, original_year, genre) VALUES (?, ?, ?, ?, ?, ?)",
            [("al1", "The Wall", "ar1", 2011, 1979, "Progressive Rock"),
             ("al2", "Группа крови", "ar2", 1988, None, None)])
        conn.executemany(
            "INSERT INTO tracks (id, title, album_id, artist_id, file_path, format, "
            "recording_year, mood_valence, mood_arousal, embedding_clap_audio) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [("t1", "Hey You", "al1", "ar1", "/m/1.flac", "flac", None, 0.1, 0.2, b"\x00"),
             ("t2", "Кукушка", "al2", "ar2", "/m/2.flac", "flac", 1990, None, None, None),
             ("t3", "Loose", None, None, "/m/3.flac", "flac", None, None, None, None)])
    conn.close()
    return path


def _records(path, labels=None):
    conn = sqlite3.connect(path)
    try:
        return {row["track_id"]: build_ground_truth.truth_record(row, labels or {})
                for row in build_ground_truth.track_rows(conn)}
    finally:
        conn.close()


def test_a_fresh_database_gives_one_metadata_record_per_track(library):
    records = _records(library, {"Pink Floyd": ["prog rock"]})
    assert records["t1"] == {
        "track_id": "t1", "title": "Hey You", "artist": "Pink Floyd", "album": "The Wall",
        "album_genre": "progressive rock", "year": 1979, "artist_labels": ["prog rock"],
        "has_audio_embedding": True, "has_text_embedding": False,
    }
    assert (records["t2"]["album_genre"], records["t2"]["year"]) == ("", 1990)
    assert (records["t3"]["artist"], records["t3"]["album"], records["t3"]["year"]) == ("", None, None)


def test_no_model_output_reaches_the_ground_truth(library):
    fields = set(_records(library)["t1"])
    assert not {name for name in fields if "mood" in name or "pred" in name or "dance" in name}


def test_a_database_without_the_newer_year_columns_still_builds(tmp_path):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            "CREATE TABLE artists (id TEXT, name TEXT);"
            "CREATE TABLE albums (id TEXT, title TEXT, year INTEGER, genre TEXT);"
            "CREATE TABLE tracks (id TEXT, title TEXT, album_id TEXT, artist_id TEXT, "
            "embedding_clap_audio BLOB, embedding_clap_text BLOB);"
            "INSERT INTO albums VALUES ('al', 'A', 2001, 'Jazz');"
            "INSERT INTO tracks VALUES ('t', 'T', 'al', NULL, NULL, NULL);")
    assert _records(path)["t"]["year"] == 2001


def test_the_command_writes_jsonl_and_leaves_the_database_alone(library, tmp_path, monkeypatch):
    out = tmp_path / "truth.jsonl"
    before = library.read_bytes()
    monkeypatch.setattr(sys, "argv", ["build_ground_truth.py", "--db", str(library), "--out", str(out)])
    assert build_ground_truth.main() == 0
    lines = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
    assert [r["track_id"] for r in lines] == ["t1", "t2", "t3"]
    assert library.read_bytes() == before
