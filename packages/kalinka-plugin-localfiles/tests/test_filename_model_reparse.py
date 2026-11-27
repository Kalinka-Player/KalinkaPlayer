#!/usr/bin/env python3
"""New weights reach a library that is already indexed.

A scan skips a file whose size and mtime are unchanged, so nothing would
otherwise ask a path again after a retrain. This pass is what replaced the
enrichment fingerprint when path parsing moved out of the enricher, and it is
deliberately narrower than the thing it replaced: only values nothing but
their own path ever supplied are re-derived, from the path alone.
"""

import sqlite3
from contextlib import closing

import numpy as np
import pytest
import pytest_asyncio
import soundfile as sf
from mutagen.flac import FLAC

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.filename_model.assembler import PathMetadata
from kalinka_plugin_localfiles.indexer import indexer as indexer_module
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb

GUESSED = "Nick Cave/Murder Ballads/Stagger Lee.flac"
TAGGED = "Nick Cave/Murder Ballads/Song.flac"


def _write(path, tags=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.zeros(4410, dtype="float32"), 44100, format="FLAC")
    if tags:
        audio = FLAC(str(path))
        for k, v in tags.items():
            audio[k] = v
        audio.save()
    return path


@pytest_asyncio.fixture
async def indexed(tmp_path):
    music_dir = tmp_path / "music"
    config = LocalFilesConfig(
        music_folders=[str(music_dir)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    fi = FileIndexer(config, AsyncIndexerDb(config))
    await fi.process_file(str(_write(music_dir / GUESSED)))
    await fi.process_file(str(_write(
        music_dir / TAGGED,
        {"title": "Song", "artist": "Nick Cave", "album": "Murder Ballads",
         "tracknumber": "1", "date": "1996"},
    )))
    return fi, music_dir, config


def _spy(fi, seen):
    real = fi.process_file

    async def spy(path, force=False):
        seen.append(path)
        return await real(path, force=force)

    fi.process_file = spy


async def _run(fi, music_dir):
    seen = []
    _spy(fi, seen)
    count = await fi._reparse_paths_on_model_change(
        [str(music_dir)], {"artists": set(), "albums": set(), "tracks": set()}
    )
    return count, seen


def _filled_by_an_older_model(config):
    with closing(sqlite3.connect(config.db_path)) as conn:
        conn.execute(
            "UPDATE track_evidence SET path_parse = "
            "json_set(path_parse, '$.model', 'older') WHERE path_parse IS NOT NULL"
        )
        conn.commit()


def _new_model_says(monkeypatch, title):
    monkeypatch.setattr(
        indexer_module,
        "parse_music_path",
        lambda path, root: PathMetadata(title=title, artist="Nick Cave"),
    )


def _title(config, name):
    with closing(sqlite3.connect(config.db_path)) as conn:
        return conn.execute(
            "SELECT title FROM tracks WHERE file_path LIKE ?", (f"%/{name}",)
        ).fetchone()[0]


@pytest.mark.asyncio
async def test_only_what_the_path_supplied_is_re_derived(indexed, monkeypatch):
    fi, music_dir, config = indexed
    _filled_by_an_older_model(config)
    _new_model_says(monkeypatch, "Stagger Lee (new model)")

    count, seen = await _run(fi, music_dir)

    assert (count, seen) == (1, [])
    assert _title(config, "Stagger Lee.flac") == "Stagger Lee (new model)"
    assert _title(config, "Song.flac") == "Song"


@pytest.mark.asyncio
async def test_a_title_set_since_is_not_undone(indexed, monkeypatch):
    """By the enricher, say: it no longer holds what the path said."""
    fi, music_dir, config = indexed
    with closing(sqlite3.connect(config.db_path)) as conn:
        conn.execute(
            "UPDATE tracks SET title = 'Stagger Lee (corrected)' "
            "WHERE file_path LIKE '%/Stagger Lee.flac'"
        )
        conn.commit()
    _filled_by_an_older_model(config)
    _new_model_says(monkeypatch, "Stagger Lee (new model)")

    await _run(fi, music_dir)

    assert _title(config, "Stagger Lee.flac") == "Stagger Lee (corrected)"


@pytest.mark.asyncio
async def test_a_row_read_before_its_gaps_were_recorded_is_read_again_once(
    indexed, monkeypatch
):
    fi, music_dir, config = indexed
    with closing(sqlite3.connect(config.db_path)) as conn:
        conn.execute("UPDATE track_evidence SET tag_gaps = NULL, path_parse = NULL")
        conn.commit()

    count, seen = await _run(fi, music_dir)
    assert count == 1
    assert [p.split("/")[-1] for p in seen] == ["Stagger Lee.flac"]

    _filled_by_an_older_model(config)
    with closing(sqlite3.connect(config.db_path)) as conn:
        conn.execute("DELETE FROM indexer_state WHERE key = 'filename_model'")
        conn.commit()
    _new_model_says(monkeypatch, "Stagger Lee (new model)")
    count, seen = await _run(fi, music_dir)
    assert (count, seen) == (1, [])


@pytest.mark.asyncio
async def test_an_unchanged_model_re_reads_nothing(indexed):
    fi, music_dir, _ = indexed
    await _run(fi, music_dir)  # first pass records the current identity
    count, seen = await _run(fi, music_dir)
    assert (count, seen) == (0, [])


@pytest.mark.asyncio
async def test_the_identity_is_recorded_even_with_nothing_to_re_read(tmp_path):
    music_dir = tmp_path / "music"
    music_dir.mkdir()
    config = LocalFilesConfig(
        music_folders=[str(music_dir)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
    )
    await init_db(config.db_path)
    fi = FileIndexer(config, AsyncIndexerDb(config))
    assert await fi.db_manager.get_filename_model_identity() is None
    await fi._reparse_paths_on_model_change(
        [str(music_dir)], {"artists": set(), "albums": set(), "tracks": set()}
    )
    # Otherwise an empty library would re-run the query on every scan.
    assert await fi.db_manager.get_filename_model_identity() is not None


@pytest.mark.asyncio
async def test_a_first_scan_reads_each_file_once(tmp_path):
    """The scan parsed every file it read with the model it then records,
    so the pass has nothing left to re-read."""
    music_dir = tmp_path / "music"
    guessed = _write(music_dir / GUESSED)
    config = LocalFilesConfig(
        music_folders=[str(music_dir)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    fi = FileIndexer(config, AsyncIndexerDb(config))
    real = fi.process_file
    reads = []

    async def spy(path, force=False, **kwargs):
        reads.append(path)
        return await real(path, force=force, **kwargs)

    fi.process_file = spy
    await fi.run_scan()
    assert reads == [str(guessed)]
    assert await fi.db_manager.get_filename_model_identity() is not None


@pytest.mark.asyncio
async def test_a_file_under_an_unavailable_root_is_skipped(indexed):
    """A dead mount must not be walked, and must not be treated as an empty
    library either — the row keeps its old value and is retried later."""
    fi, _, config = indexed
    _filled_by_an_older_model(config)
    seen = []
    _spy(fi, seen)
    count = await fi._reparse_paths_on_model_change(
        [], {"artists": set(), "albums": set(), "tracks": set()}
    )
    assert (count, seen) == (0, [])
    # Recording it would close the door on those tracks for good.
    assert await fi.db_manager.get_filename_model_identity() is None
