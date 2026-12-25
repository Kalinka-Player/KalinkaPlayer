"""A scan of many files looks up only the files the library already has
rows for: the keys it holds are loaded once, as the scan begins."""

import os
import sqlite3
from contextlib import closing

import numpy as np
import pytest
import pytest_asyncio
import soundfile as sf
from mutagen.flac import FLAC

from kalinka_plugin_localfiles.config_model import LocalFilesConfig
from kalinka_plugin_localfiles.db_schema import init_db
from kalinka_plugin_localfiles.indexer import indexer as indexer_module
from kalinka_plugin_localfiles.indexer.indexer import FileIndexer
from kalinka_plugin_localfiles.indexer.indexer_db import AsyncIndexerDb


@pytest_asyncio.fixture
async def library(tmp_path, monkeypatch):
    monkeypatch.setattr(indexer_module, "_FILES_WORTH_LOADING_KEYS", 0)
    music = tmp_path / "music"
    music.mkdir()
    config = LocalFilesConfig(
        music_folders=[str(music)],
        db_path=str(tmp_path / "localfiles.db"),
        artwork_path=str(tmp_path / "artwork"),
        quiescence_seconds=0,
    )
    await init_db(config.db_path)
    return FileIndexer(config, AsyncIndexerDb(config)), music, config


def _flac(path, **tags):
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.zeros(2205, dtype="float32"), 44100, format="FLAC")
    audio = FLAC(str(path))
    for key, value in tags.items():
        audio[key] = value
    audio.save()
    return str(path)


def _track_ids(config):
    with closing(sqlite3.connect(config.db_path)) as conn:
        return dict(conn.execute("SELECT file_path, id FROM tracks"))


def _spy(monkeypatch, db, names):
    calls = []
    for name in names:
        real = getattr(db, name)

        async def recorded(*args, real=real, name=name, **kwargs):
            calls.append((name, args[0] if args else None))
            return await real(*args, **kwargs)

        monkeypatch.setattr(db, name, recorded)
    return calls


@pytest.mark.asyncio
async def test_files_the_library_has_no_rows_for_are_not_looked_up(library, monkeypatch):
    fi, music, config = library
    paths = [_flac(music / "A" / f"{n}.flac", title=f"T{n}") for n in range(3)]
    calls = _spy(
        monkeypatch,
        fi.db_manager,
        (
            "get_track_by_path", "get_library_file_by_inode", "file_id_at_path",
            "get_failure", "clear_failure",
        ),
    )

    await fi.run_scan()

    assert set(_track_ids(config)) == set(paths)
    looked_up = [
        call for call in calls
        if call[1] in paths or call[0] == "get_library_file_by_inode"
    ]
    assert looked_up == []


@pytest.mark.asyncio
async def test_a_file_moved_between_scans_keeps_its_row(library):
    fi, music, config = library
    old = _flac(music / "A" / "1.flac", title="T")
    await fi.run_scan()
    (track_id,) = _track_ids(config).values()

    new = str(music / "B" / "1.flac")
    os.makedirs(os.path.dirname(new))
    os.rename(old, new)
    await fi.run_scan()

    assert _track_ids(config) == {new: track_id}


@pytest.mark.asyncio
async def test_a_renamed_file_whose_track_was_removed_is_indexed_again(library):
    fi, music, config = library
    old = _flac(music / "A" / "1.flac", title="T")
    await fi.run_scan()
    (track_id,) = _track_ids(config).values()
    new = str(music / "A" / "renamed.flac")
    os.rename(old, new)
    await fi.run_scan()
    await fi.db_manager.delete_track(track_id)

    await fi.run_scan()

    assert _track_ids(config) == {new: track_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("with_cue", [False, True])
async def test_a_removed_file_that_returns_renamed_keeps_its_identity(library, with_cue):
    fi, music, config = library

    def cue_beside(audio):
        if with_cue:
            audio.with_suffix(".cue").write_text(
                f'FILE "{audio.name}" WAVE\n'
                '  TRACK 01 AUDIO\n    TITLE "One"\n    INDEX 01 00:00:00\n'
                '  TRACK 02 AUDIO\n    TITLE "Two"\n    INDEX 01 00:00:02\n'
            )

    old = music / "A" / "1.flac"
    _flac(old, title="T")
    cue_beside(old)
    await fi.run_scan()
    ids = await fi.db_manager.track_ids_at_path(str(old))
    assert len(ids) == (2 if with_cue else 1)
    for track_id in ids:
        await fi.db_manager.delete_track(track_id)

    new = music / "A" / "2.flac"
    os.rename(old, new)
    old.with_suffix(".cue").unlink(missing_ok=True)
    cue_beside(new)
    await fi.run_scan()

    assert await fi.db_manager.track_ids_at_path(str(new)) == ids


@pytest.mark.asyncio
async def test_a_file_that_failed_is_not_read_again_unchanged(library, monkeypatch):
    fi, music, config = library
    broken = music / "A" / "broken.flac"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"fLaC not really")
    await fi.run_scan()
    reads = []
    extract = fi._extract_metadata

    def counted(storage, path):
        reads.append(path)
        return extract(storage, path)

    monkeypatch.setattr(fi, "_extract_metadata", counted)
    await fi.run_scan()

    assert reads == []


@pytest.mark.asyncio
async def test_a_changed_file_is_read_again(library):
    fi, music, config = library
    path = _flac(music / "A" / "1.flac", title="Before")
    await fi.run_scan()
    audio = FLAC(path)
    audio["title"] = "After, and longer"
    audio.save()
    os.utime(path, (1, 1))

    await fi.run_scan()

    with closing(sqlite3.connect(config.db_path)) as conn:
        assert conn.execute("SELECT title FROM tracks").fetchall() == [("After, and longer",)]
